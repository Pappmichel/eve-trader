"""Thin wrapper around EVE Online's ESI API.

Covers market structure/order-book stats and stats, character orders/wallet
transactions/assets, character search, adjusted prices, and system cost
indices - the ESI surface both the Trading and Production tools need.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Iterator, Optional

import requests

from . import storage
from .auth import RefreshTokenRejected, TokenManager
from .config import ESI_COMPATIBILITY_DATE, TRADING_CONFIG, TradingConfig

log = logging.getLogger(__name__)

_contact = os.getenv("EVE_CONTACT_EMAIL", "").strip()
USER_AGENT = (
    f"eve-trader-python (contact: {_contact})" if _contact
    else "eve-trader-python (contact: set EVE_CONTACT_EMAIL in .env)"
)

METALEVEL_ATTRIBUTE_ID = 633  # EVE SDE dogma attribute "metaLevel" (0=Tech I, 5=Tech II, ...)

# `Last-Modified` of authenticated reads while `collect_last_modified()` is
# active. ESI serves an owner endpoint from its cache (assets 60 min,
# orders 20 min, wallet 2 min, ...), so a fetch inside that window returns
# the same data again; the header says when ESI generated it. The
# orchestrator stores the oldest one per (owner, kind) as the data's age.
_last_modified_seen: ContextVar[Optional[list[datetime]]] = ContextVar(
    "esi_last_modified_seen", default=None,
)
storage.register_thread_local_contextvar(_last_modified_seen, None)

# `Expires` of authenticated reads while `collect_expires()` is active: the
# moment ESI's cache for that response ends. Collected exactly like the
# `Last-Modified` stamps (same call sites, same page handling); the
# orchestrator stores the latest one per (owner, kind) as the earliest time
# a refetch can return anything new.
_expires_seen: ContextVar[Optional[list[datetime]]] = ContextVar(
    "esi_expires_seen", default=None,
)
storage.register_thread_local_contextvar(_expires_seen, None)

# `Expires` of every page of an order-book read, public ones included
# (_collect_page_expires).
_page_expires_seen: ContextVar[Optional[list[datetime]]] = ContextVar(
    "esi_page_expires_seen", default=None,
)
storage.register_thread_local_contextvar(_page_expires_seen, None)


@contextmanager
def collect_last_modified() -> Iterator[list[datetime]]:
    """Collects the `Last-Modified` of every authenticated ESI read made
    in this context (and of every page `_get_all_pages` fetched for it)."""
    seen: list[datetime] = []
    token = _last_modified_seen.set(seen)
    try:
        yield seen
    finally:
        _last_modified_seen.reset(token)


@contextmanager
def collect_expires() -> Iterator[list[datetime]]:
    """Collects the `Expires` of every authenticated ESI read made in this
    context (and of every page `_get_all_pages` fetched for it)."""
    seen: list[datetime] = []
    token = _expires_seen.set(seen)
    try:
        yield seen
    finally:
        _expires_seen.reset(token)


@contextmanager
def _collect_page_expires() -> Iterator[list[datetime]]:
    """`Expires` of every page the accepted `_get_all_pages` pass read in
    this block, public reads included. Kept apart from collect_expires: that
    one feeds the sync freshness and must only see authenticated reads."""
    seen: list[datetime] = []
    token = _page_expires_seen.set(seen)
    try:
        yield seen
    finally:
        _page_expires_seen.reset(token)


@contextmanager
def ignore_last_modified() -> Iterator[None]:
    """Reads in this block do not count toward the collector's data age:
    for side reads such as the realized-profit archive's order history,
    whose own cache window says nothing about the snapshot being synced."""
    token = _last_modified_seen.set(None)
    token_exp = _expires_seen.set(None)
    try:
        yield
    finally:
        _expires_seen.reset(token_exp)
        _last_modified_seen.reset(token)


def _note_last_modified(resp: requests.Response) -> None:
    """Records the response's `Last-Modified` and `Expires` in whichever
    collectors are active (one call site for both)."""
    _note_http_date(resp, "Last-Modified", _last_modified_seen.get())
    _note_http_date(resp, "Expires", _expires_seen.get())


def _book_ttl_seconds(responses_expires: list[datetime]) -> float:
    """How long an order book just read stays good: until the earliest page
    `Expires` (ESI recomputes a book every five minutes, so asking sooner
    returns the same data), at least _ORDER_BOOK_CACHE_TTL and at most
    _ORDER_BOOK_CACHE_MAX_TTL. Without a readable header the minimum."""
    low, high = ESIClient._ORDER_BOOK_CACHE_TTL, ESIClient._ORDER_BOOK_CACHE_MAX_TTL
    if not responses_expires:
        return low
    left = min(responses_expires).timestamp() - time.time()
    return min(max(left, low), high)


def _note_http_date(resp: requests.Response, header: str,
                    seen: Optional[list[datetime]]) -> None:
    if seen is None:
        return
    raw = resp.headers.get(header)
    if not raw:
        return
    try:
        stamp = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return
    seen.append(stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc))


class ESIError(RuntimeError):
    pass


SLOW_ESI_SECONDS = 5.0
_ESI_LOG_INTERVAL_SECONDS = 60.0
_esi_log_lock = threading.Lock()
_esi_log_state: dict[tuple[str, str], tuple[float, int]] = {}


def _log_esi_trouble(kind: str, url: str, detail: str) -> None:
    """One WARNING per kind of trouble and route a minute, with the number
    of repeats left out since the last one: a rate limit hits hundreds of
    parallel reads at once. Ids are cut from the route, so the log names no
    character and every item of a market shares one entry."""
    route = re.sub(r"\d{3,}", "{id}", url.split("?")[0].split("evetech.net", 1)[-1])
    now = time.monotonic()
    with _esi_log_lock:
        last, skipped = _esi_log_state.get((kind, route), (None, 0))
        if last is not None and now - last < _ESI_LOG_INTERVAL_SECONDS:
            _esi_log_state[(kind, route)] = (last, skipped + 1)
            return
        _esi_log_state[(kind, route)] = (now, 0)
    log.warning("ESI %s: %s %s%s", kind, route, detail,
                f" ({skipped} more since the last message)" if skipped else "")


class ESIHTTPError(ESIError):
    """A definite HTTP refusal from a write call. `body` is ESI's response text
    - for the server side only (e.g. to parse a CSPA cost); it must never be
    shown to a user or logged, callers surface `status` alone."""

    def __init__(self, status: int, body: str, message: str):
        super().__init__(message)
        self.status = status
        self.body = body


class ESIStatusError(ESIError):
    """An HTTP status failure from a read/sync path. Carries `status` only —
    no response body attribute (unlike ESIHTTPError, which write callers
    catch and must not receive a body-bearing type from reads)."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


MAX_RETRY_AFTER_WAIT_SECONDS = 30


class ESIRateLimited(ESIError):
    """A route group's bucket is empty and ESI asks for a wait too long to sit out."""

    def __init__(self, retry_after: float, group: Optional[str]):
        self.retry_after = retry_after
        self.group = group
        super().__init__(f"ESI rate limit{f' on {group}' if group else ''}: "
                         f"try again in {int(retry_after)} s.")


class ESIBookSlow(ESIError):
    """The structure book was not there within the caller's `max_wait`. The
    download goes on in the background and fills the cache."""


class ESIDeliveryUnknown(ESIError):
    """A non-idempotent write (sending a mail) whose outcome is unknown: the
    request may or may not have been processed (a timeout, a connection reset,
    or a 5xx). It is never retried automatically - a retry could deliver the
    mail twice."""


def extract_meta_level(type_info: dict) -> Optional[int]:
    """Pulls the metaLevel dogma attribute out of a /universe/types/{id}/
    response, if present (unpublished/no-attribute types return None)."""
    for attr in type_info.get("dogma_attributes") or []:
        if attr.get("attribute_id") == METALEVEL_ATTRIBUTE_ID:
            try:
                return int(attr["value"])
            except (KeyError, TypeError, ValueError):
                return None
    return None


# SDE category_id constants for the packaged-volume quirk below - duplicated
# from production/constants.py's SHIP_CATEGORY_ID/MODULE_CATEGORY_ID rather
# than imported (this module is shared by all three tools, see the module
# docstring above - it shouldn't gain a dependency on any one tool's own
# constants module).
_SHIP_CATEGORY_ID = 6
_MODULE_CATEGORY_ID = 7


def resolve_effective_volume(type_id: int, sde_volume: Optional[float],
                              category_id: Optional[int] = None) -> Optional[float]:
    """The volume to actually use for freight/haul-cost math - the *packaged*
    volume for ships and capital-sized modules, which can be drastically
    smaller than the flight/assembled volume in sde_types.volume. Originally
    Production-only (production/engine.py's _haul_volume, GitHub issue #11);
    moved here so Trading's candidate_discovery can share the exact same
    lookup+cache logic instead of the two tools' own copies drifting apart
    (GitHub issue #73 - Trading's SDE-crawl path used the raw, un-packaged
    volume for capital modules, overstating import-cost/margin math the same
    way issue #11 found for Production's haul cost).

    There's no clean SDE-only signal for exactly which modules this applies
    to (confirmed live via ESI: Capital Shield Booster I lists volume=4000
    but packaged_volume=1000, while an ordinary Large Shield Booster I or a
    Capital Trimark Armor Pump rig comes back with packaged == flight) - so
    every Ship/Module-category type_id goes through the same ESI
    lookup+cache path, cached once in storage.type_packaged_volume (a
    shared, non-tenant-scoped table - see MULTI_TENANT_PLAN.md, so the cost
    is paid at most once per type_id across the whole deployment, not once
    per tenant) since it's effectively a static game constant. Every other
    category returns its plain SDE volume unchanged.

    `category_id` is optional - pass it when the caller already has it (e.g.
    candidate_discovery's SDE-backed path, which reads it straight out of
    its own sde_types tuple) to skip storage.get_type_category's extra
    lookup; omit it (as production/engine.py's _haul_volume does) to have it
    resolved here instead."""
    if sde_volume is None:
        return None
    if category_id is None:
        category_id = storage.get_type_category(type_id)
    if category_id not in (_SHIP_CATEGORY_ID, _MODULE_CATEGORY_ID):
        return sde_volume
    cached = storage.get_cached_packaged_volume(type_id)
    if cached is not None:
        return cached
    try:
        packaged = ESIClient().get_packaged_volume(type_id)
    except Exception:  # noqa: BLE001 - best-effort; a transient ESI hiccup shouldn't block callers
        packaged = None
    if packaged is not None:
        # Only cache a real ESI answer, never the sde_volume fallback below -
        # caching a transient-failure fallback as if it were the real
        # packaged volume would permanently poison it (same bug/fix as
        # production/engine.py's _haul_volume already documents).
        storage.set_cached_packaged_volume(type_id, packaged)
        return packaged
    return sde_volume


def resolve_effective_volume_bulk(items: list[tuple[int, Optional[float], Optional[int]]],
                                   max_workers: int = 10) -> dict[int, Optional[float]]:
    """Same as resolve_effective_volume, but for many (type_id, sde_volume,
    category_id) triples concurrently - candidate_discovery's SDE-backed
    candidate universe (_build_candidate_universe_from_sde) used to call
    resolve_effective_volume once per Ship/Module-category type inside its
    own for-loop, each cache miss triggering its own live, sequential ESI
    call. On a deploy where type_packaged_volume hasn't been fully
    backfilled yet, that's easily several hundred type_ids in one "Load
    Market Groups" request - confirmed real 2026-08-23: enough sequential
    ESI round-trips to blow past nginx's default 60s proxy_read_timeout,
    reported as "Load Market Groups gives a timeout". Same ThreadPoolExecutor
    + storage.with_current_tenant pattern as region_order_stats_bulk (see
    that method's own docstring for why with_current_tenant is required -
    worker threads don't inherit the submitting thread's ambient tenant)."""
    results: dict[int, Optional[float]] = {}
    sde_volume_by_id: dict[int, Optional[float]] = {}
    to_fetch: list[int] = []
    # Two bulk reads instead of one query per type: categories only for
    # triples that carry none, cached packaged volumes for every Ship/Module
    # type at once. A type without a cache row stays "never looked up" and
    # takes the ESI path below (missing is not 0).
    no_category = [t for t, v, c in items if v is not None and c is None]
    if no_category:
        storage.prefetch_type_categories(no_category)
    candidates: list[int] = []
    for type_id, sde_volume, category_id in items:
        sde_volume_by_id[type_id] = sde_volume
        if sde_volume is None:
            results[type_id] = None
            continue
        if category_id is None:
            category_id = storage.get_type_category(type_id)
        if category_id not in (_SHIP_CATEGORY_ID, _MODULE_CATEGORY_ID):
            results[type_id] = sde_volume
            continue
        candidates.append(type_id)
    cached_volumes = storage.get_cached_packaged_volumes_bulk(candidates)
    for type_id in dict.fromkeys(candidates):
        cached = cached_volumes.get(type_id)
        if cached is not None:
            results[type_id] = cached
        else:
            to_fetch.append(type_id)

    if not to_fetch:
        return results

    client = ESIClient()

    def _fetch(type_id: int) -> Optional[float]:
        try:
            return client.get_packaged_volume(type_id)
        except Exception:  # noqa: BLE001 - best-effort; a transient ESI hiccup shouldn't block the whole batch
            return None

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {pool.submit(storage.with_current_tenant(_fetch), tid): tid for tid in to_fetch}
        for future in as_completed(futures):
            tid = futures[future]
            packaged = future.result()
            if packaged is not None:
                storage.set_cached_packaged_volume(tid, packaged)
                results[tid] = packaged
            else:
                results[tid] = sde_volume_by_id[tid]
    return results


@dataclass
class OrderStats:
    """Summary stats for one side (buy/sell) of an order book - a robust
    price percentile plus total listed volume, see _summarize_orders."""
    sell_percentile: Optional[float]
    sell_volume: float
    buy_percentile: Optional[float]
    buy_volume: float


class _BookRefresh:
    """One running background read of a structure book. Callers with a
    `max_wait` wait on `done`; `error` is set instead of a cached book when
    the read failed."""

    def __init__(self) -> None:
        self.started = time.monotonic()
        self.done = threading.Event()
        self.orders: Optional[list[dict]] = None
        self.error: Optional[Exception] = None


class ESIClient:
    # Class-level (not per-instance): ESI's error limit is enforced per
    # calling IP by CCP, not per ESIClient object, and this app creates a
    # fresh ESIClient() at many call sites - an instance-level counter
    # wouldn't see requests made through a different instance. Confirmed real
    # gap: the old retry loop only *reacted* to a 420 after it already
    # happened (blind exponential backoff, never reading the budget ESI
    # actually tells you about) instead of proactively slowing down before
    # hitting zero - ESI's own best-practices doc says a well-behaved client
    # should watch X-Esi-Error-Limit-Remain and back off before it runs out,
    # since "once you reach the error limit, all your requests are
    # automatically discarded until the end of the time frame."
    _error_limit_lock = threading.Lock()
    _error_limit_remain: int = 100
    _error_limit_reset_at: float = 0.0  # unix timestamp the current window ends

    # Class-level (not per-instance), same reasoning as _error_limit_* above -
    # confirmed real gap (2026-08-16): these used to be set in __init__, but
    # production/engine.py's _PlanContext creates a *fresh* ESIClient() on
    # every plan_production/plan_asset_optimized call, so an instance-level
    # cache never actually survived past one call despite cache_seconds
    # implying it should - every "Compute Buy/Build List"/"Recompute" click
    # re-downloaded ESI's *entire* adjusted-prices catalog (every published
    # type) and *entire* system cost-indices catalog (every solar system)
    # from scratch, even seconds apart. Same fix goonmetrics_client.py's
    # current_prices got for the identical problem (a fresh GoonmetricsClient
    # per plan call), just via a class attribute (this codebase's own
    # existing pattern for cross-instance ESI state, see _error_limit_lock)
    # instead of a bare module-level dict, since ESIClient already has the
    # precedent.
    _prices_indices_lock = threading.Lock()
    _adjusted_prices_cache: Optional[dict[int, float]] = None
    _adjusted_prices_cache_at: float = 0.0
    _cost_indices_cache: Optional[dict[int, dict[str, float]]] = None
    _cost_indices_cache_at: float = 0.0
    # After a failed refresh that still returned a usable stale value, skip
    # another network attempt for this long so planners do not queue behind
    # _prices_indices_lock while ESI is down. Only applies when a stale
    # value can be served; with no cache the call still tries as before.
    _PRICE_FETCH_FAIL_BACKOFF_SECONDS = 300.0
    # Absolute ceiling for serving a stale adjusted-prices / cost-indices
    # cache after a failed refresh. These change slowly; a value older than
    # this is not trusted and the call raises like a cold miss.
    PRICE_DATA_MAX_STALE_SECONDS = 72 * 3600
    _adjusted_prices_fail_at: float = 0.0
    _cost_indices_fail_at: float = 0.0

    # Contract-items soft limit (below ESI's 20 / 10 s ConStopSpamming wall).
    # Class-wide and keyed by character id so every caller (Contract Market,
    # doctrine sync, fetchers, alerts) and every role prefix of the same
    # character share one budget. Slot reservation is under the lock; sleep
    # is outside so one character never blocks another.
    _CONTRACT_ITEMS_WINDOW_SECONDS = 10.0
    _CONTRACT_ITEMS_MAX_PER_WINDOW = 15
    _contract_items_lock = threading.Lock()
    _contract_items_times: dict[int, list[float]] = {}
    # Tests replace this to advance without real waits.
    _monotonic = staticmethod(time.monotonic)

    # Class-level, short-TTL caches for region_order_stats/structure_orders_raw
    # (GitHub issue #103) - same real order-book data for anyone querying the
    # same region_id/structure_id, so two near-simultaneous refreshes (two
    # tenants sharing Jita as jita_region_id - near-universal - or the same
    # structure_id; or even one tenant's own Refresh Shortlist followed
    # shortly by Undercut Check, which independently re-downloads the whole
    # structure book today) shouldn't each pay a full live ESI fetch for
    # identical data. Per-key lock (own dict, not one shared lock), same
    # "two callers racing on a cold cache should serialize on *that key*
    # only, not block every other key too" reasoning goonmetrics_client.py's
    # current_prices already uses - a single shared lock would make an
    # in-flight Jita region fetch block a concurrent, unrelated structure
    # fetch. 30s (not current_prices' 60s) - an order book moves faster than
    # a market-wide price snapshot; still comfortably eliminates the
    # back-to-back-refresh case this issue is about without serving stale
    # numbers into an actual buy/sell decision. Raw ESI response data only
    # (OrderStats/order dicts) - nothing tenant-specific (a config value, a
    # computed number) ever goes into these caches, so sharing them across
    # tenants can't reintroduce issue #54's cross-tenant leak class.
    #
    # 30s is only the minimum (used as is when a response has no Expires
    # header): a book is kept until ESI's own Expires, about five minutes,
    # because until then ESI answers with the same data (2026-12-21: the C-J
    # book is 54 pages and took 8-15 s whenever ESI had to rebuild them, and
    # every price list paid that again after 30 s). See _book_ttl_seconds.
    _ORDER_BOOK_CACHE_TTL = 30  # seconds
    _ORDER_BOOK_CACHE_MAX_TTL = 600  # seconds
    _region_order_stats_cache: dict[tuple[int, int], list[dict]] = {}
    _region_order_stats_expires_at: dict[tuple[int, int], float] = {}
    _region_books_next_sweep = 0.0
    _region_order_stats_locks: dict[tuple[int, int], threading.Lock] = {}
    # Keyed by (structure_id, auth_role) — auth_role is the ESI principal
    # (typically "seller:<char_id>"), not tenant_id. Two characters in the
    # same tenant can have different docking/ESI rights; caching by tenant
    # would reuse one principal's book (or 403) for the other (F-02).
    _structure_book_cache: dict[tuple[int, str], list[dict]] = {}
    _structure_book_expires_at: dict[tuple[int, str], float] = {}
    # An expired structure book is still served this long while one background
    # thread reads the new one, so a page load does not wait for the download.
    # Callers that compare own orders with the book pass allow_stale=False.
    _STRUCTURE_BOOK_STALE_SECONDS = 300
    _structure_book_refreshing: dict[tuple[int, str], _BookRefresh] = {}
    # A character without docking access gets a 403 on every try. Remembered
    # per principal, so the price readers that walk all candidates do not
    # spend a call (and ESI error budget) on it for every list.
    _STRUCTURE_BOOK_FORBIDDEN_TTL = 300  # seconds
    _structure_book_forbidden: dict[tuple[int, str], tuple[float, str]] = {}
    _STRUCTURE_BOOK_WORKERS = 12  # 54 pages; six at a time took twice as long
    _structure_book_locks: dict[tuple[int, str], threading.Lock] = {}
    _order_book_locks_guard = threading.Lock()  # protects creation of a new per-key lock only, never held during a fetch

    # Class-level, per-character-id-locked cache for character_public_info
    # (docs/ESI_ACCESS_PLAN.md Known gap 2's "access via" column) - same
    # per-key-lock shape as _region_order_stats_cache above (multiple
    # independent keys, see CLAUDE.md's Caching pattern section), reusing
    # _lock_for_key/_order_book_locks_guard rather than a second lock-
    # creation helper. A character's corporation_id is public data, so
    # sharing this cache across tenants (like the order-book caches) can't
    # reintroduce a cross-tenant leak. Longer TTL than the order-book
    # caches - this is rendered on every Characters page load, not
    # decision-critical order-book data, and a corp move is rare - 1 hour,
    # not 30s.
    _CHARACTER_PUBLIC_INFO_CACHE_TTL = 3600  # seconds
    _character_public_info_cache: dict[int, dict] = {}
    _character_public_info_cache_at: dict[int, float] = {}
    _character_public_info_locks: dict[int, threading.Lock] = {}

    # Same shape/TTL as character_public_info above, for corporation_public_
    # info - rendered on every Characters page load too (the Corporations
    # table's name column), and a corp's own name changes about as rarely
    # as a character's corp membership does.
    _CORPORATION_PUBLIC_INFO_CACHE_TTL = 3600  # seconds
    _corporation_public_info_cache: dict[int, dict] = {}
    _corporation_public_info_cache_at: dict[int, float] = {}
    _corporation_public_info_locks: dict[int, threading.Lock] = {}

    # Live, *authenticated* per-character reads (docs/CHARACTER_MANAGEMENT_PLAN.md
    # R9/R16: location, ship, online status). Unlike every cache above this
    # holds one principal's private data, so the key MUST include tenant_id:
    # two tenants can each hold a token for the same character, and a
    # character-id-only key would serve tenant A's fetch (and its sharing
    # decision) to tenant B. Short TTL - a position is stale within minutes
    # and nothing is ever written to the DB (decision 5: live only).
    _LIVE_CHARACTER_CACHE_TTL = 60  # seconds
    # Mail: ESI itself caches list/label reads for about 30 s; bodies never
    # change, 10 minutes just spares re-opening the same mail.
    _MAIL_LIST_CACHE_TTL = 30  # seconds
    _MAIL_BODY_CACHE_TTL = 600  # seconds
    _live_character_cache: dict[tuple, Any] = {}
    _live_character_cache_at: dict[tuple, float] = {}
    _live_character_locks: dict[tuple, threading.Lock] = {}

    # id -> display name, for mail sender/recipient names. Public data (the
    # same names any client sees), so - like character_public_info - it is
    # safe to share across tenants; nothing private is keyed here.
    _NAMES_CACHE_TTL = 3600  # seconds
    _names_cache: dict[int, tuple[float, str]] = {}

    # Public corporation history, same shape/TTL as character_public_info.
    _character_corp_history_cache: dict[int, list] = {}
    _character_corp_history_cache_at: dict[int, float] = {}
    _character_corp_history_locks: dict[int, threading.Lock] = {}

    def __init__(self, cfg: TradingConfig = TRADING_CONFIG, tokens: Optional[TokenManager] = None):
        self.cfg = cfg
        self.tokens = tokens or TokenManager()
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT})
        if ESI_COMPATIBILITY_DATE:
            self.session.headers["X-Compatibility-Date"] = ESI_COMPATIBILITY_DATE

    @classmethod
    def clear_price_caches(cls) -> None:
        """Forces the next get_adjusted_prices/get_system_cost_indices call
        (on *any* instance - these caches are class-wide) to re-fetch -
        exists for tests, same reason goonmetrics_client.clear_prices_cache
        does."""
        with cls._prices_indices_lock:
            cls._adjusted_prices_cache = None
            cls._adjusted_prices_cache_at = 0.0
            cls._cost_indices_cache = None
            cls._cost_indices_cache_at = 0.0
            cls._adjusted_prices_fail_at = 0.0
            cls._cost_indices_fail_at = 0.0

    @classmethod
    def adjusted_prices_stale_seconds(cls) -> Optional[float]:
        """Seconds since the adjusted-prices cache was last refreshed, or
        None when the cache is empty or still within its normal TTL window
        (planners treat None as 'fresh enough to not warn')."""
        with cls._prices_indices_lock:
            if cls._adjusted_prices_cache is None:
                return None
            age = time.time() - cls._adjusted_prices_cache_at
            if age <= 3600:
                return None
            return age

    @classmethod
    def cost_indices_stale_seconds(cls) -> Optional[float]:
        """Seconds since the cost-indices cache was last refreshed, or None
        when the cache is empty or still within its normal TTL window."""
        with cls._prices_indices_lock:
            if cls._cost_indices_cache is None:
                return None
            age = time.time() - cls._cost_indices_cache_at
            if age <= 21600:
                return None
            return age

    @classmethod
    def cost_indices_loaded(cls) -> bool:
        """True when a non-empty cost-indices catalog is in memory and not
        older than PRICE_DATA_MAX_STALE_SECONDS. False means no usable
        catalog (never fetched, empty, or past the hard stale ceiling), so
        a {} from system_cost_indices_for is an outage, not a missing
        system."""
        with cls._prices_indices_lock:
            if not cls._cost_indices_cache:
                return False
            age = time.time() - cls._cost_indices_cache_at
            return age <= cls.PRICE_DATA_MAX_STALE_SECONDS

    @classmethod
    def clear_order_book_caches(cls) -> None:
        """Forces the next region_order_stats/structure_orders_raw call (for
        every region_id/structure_id - these caches are class-wide) to
        re-fetch - exists for tests, same reason clear_price_caches does."""
        with cls._order_book_locks_guard:
            cls._region_order_stats_cache.clear()
            cls._region_order_stats_expires_at.clear()
            cls._region_books_next_sweep = 0.0
            cls._structure_book_cache.clear()
            cls._structure_book_expires_at.clear()
            cls._structure_book_refreshing.clear()
            cls._structure_book_forbidden.clear()

    @classmethod
    def clear_character_public_info_cache(cls) -> None:
        """Forces the next character_public_info call (for every
        character_id - class-wide) to re-fetch - exists for tests, same
        reason clear_price_caches/clear_order_book_caches do."""
        with cls._order_book_locks_guard:
            cls._character_public_info_cache.clear()
            cls._character_public_info_cache_at.clear()

    @classmethod
    def clear_live_character_caches(cls) -> None:
        """Forces the next live character read (location/ship/online, and the
        public corporation history) to re-fetch - exists for tests, same
        reason clear_character_public_info_cache does."""
        with cls._order_book_locks_guard:
            cls._live_character_cache.clear()
            cls._live_character_cache_at.clear()
            cls._character_corp_history_cache.clear()
            cls._character_corp_history_cache_at.clear()
            cls._names_cache.clear()

    @classmethod
    def clear_corporation_public_info_cache(cls) -> None:
        """Forces the next corporation_public_info call (for every
        corporation_id - class-wide) to re-fetch - exists for tests, same
        reason clear_character_public_info_cache does."""
        with cls._order_book_locks_guard:
            cls._corporation_public_info_cache.clear()
            cls._corporation_public_info_cache_at.clear()

    @classmethod
    def _lock_for_key(cls, locks: dict, key) -> threading.Lock:
        with cls._order_book_locks_guard:
            if key not in locks:
                locks[key] = threading.Lock()
            return locks[key]

    # ------------------------------------------------------------- low level
    @classmethod
    def _await_error_budget(cls) -> None:
        """Proactively sleeps if the last-observed error-limit window is
        nearly exhausted, instead of waiting to get 420'd first."""
        with cls._error_limit_lock:
            remaining_window = cls._error_limit_reset_at - time.time()
            if cls._error_limit_remain <= 2 and remaining_window > 0:
                wait = remaining_window
            else:
                wait = 0.0
        if wait > 0:
            time.sleep(wait)

    @classmethod
    def _record_error_budget(cls, resp: requests.Response) -> None:
        remain = resp.headers.get("X-Esi-Error-Limit-Remain")
        reset = resp.headers.get("X-Esi-Error-Limit-Reset")
        if remain is None or reset is None:
            return
        with cls._error_limit_lock:
            cls._error_limit_remain = int(remain)
            cls._error_limit_reset_at = time.time() + int(reset)

    def _get_response(self, path_or_url: str, params: Optional[dict] = None,
                       auth_role: Optional[str] = None, retries: int = 3) -> requests.Response:
        """Shared retry/backoff core for both _get and _get_all_pages - returns
        the raw Response (status 200 guaranteed) so callers needing headers
        (X-Pages, for pagination) aren't stuck re-implementing retry logic
        themselves. Confirmed real bug: _get_all_pages used to do a bare
        self.session.get() with no retry at all, so a single transient
        502/503 or ESI error-limit (420) hit on any page - not just the
        first - aborted the *entire* paginated fetch (e.g. one character's
        whole asset sync) instead of retrying like a single-page _get call
        would."""
        url = path_or_url if path_or_url.startswith("http") else f"{self.cfg.esi_base}{path_or_url}"
        headers = {}
        if auth_role:
            try:
                headers.update(self.tokens.auth_header(auth_role))
            except RefreshTokenRejected as e:
                # Dead refresh token: surfaces as the same 400 status error a
                # live rejection always did, so the sync orchestrator treats
                # the owner as dead and clears stale data.
                raise ESIStatusError(
                    400,
                    f"Token refresh failed for role '{auth_role}': refresh token rejected. "
                    f"Re-authorize this character.",
                ) from e
            except requests.RequestException as e:
                # Confirmed real bug: TokenManager._refresh calls
                # resp.raise_for_status(), so a revoked/expired refresh token
                # raised requests.HTTPError (not this codebase's ESIError).
                # auth_header sat outside the retry try block below, so the
                # exception escaped every except ESIError handler —
                # orchestrator character/corp loops never stamped
                # esi_freshness.last_error (Characters page showed nothing),
                # and a dead token on the first corp member aborted the
                # whole corporation before a later member with a valid
                # Director token was tried. A dead refresh token is not
                # transient — fail fast as ESIError so the user can
                # re-authorize that character; do not retry it like a 502.
                #
                # RequestException, not just HTTPError: _refresh's
                # requests.post can equally raise Timeout/ConnectionError
                # (siblings of HTTPError, not subclasses), which leaked the
                # exact same way - verified live 2026-09-21 against the
                # HTTPError-only version of this handler. Both still fail
                # fast here rather than retrying; a transient refresh
                # outage resolves on the next scheduled sync, and the
                # freshness row now records why this one did not run.
                #
                # SSO 400/401 (revoked refresh) is a dead owner; SSO 5xx /
                # timeout is not — ESIStatusError carries the status so the
                # orchestrator's stale clear can tell them apart.
                message = (
                    f"Token refresh failed for role '{auth_role}': {e}. "
                    f"Re-authorize this character."
                )
                status = getattr(getattr(e, "response", None), "status_code", None)
                if isinstance(e, requests.HTTPError) and status in (400, 401):
                    raise ESIStatusError(int(status), message) from e
                raise ESIError(message) from e
        for attempt in range(1, retries + 1):
            self._await_error_budget()
            started = time.monotonic()
            try:
                resp = self.session.get(url, params=params, headers=headers, timeout=30)
            except requests.RequestException as e:
                # Transport failures (timeout, DNS, connection reset) used to
                # leak as requests.RequestException past every do_* that only
                # catches ESIError, becoming a raw 500 at _wrap. Same bug
                # class as _post_response raising HTTPError before it was
                # converted. Retry like a 502; convert to ESIError so callers
                # already wrapping ESIError keep covering the outage path.
                _log_esi_trouble("read failed", url, f"attempt {attempt}/{retries}, {type(e).__name__} "
                                                     f"after {time.monotonic() - started:.1f} s")
                if attempt < retries:
                    time.sleep(attempt * 1.5)
                    continue
                raise ESIError(f"Request failed for {url}: {e}") from e
            took = time.monotonic() - started
            self._record_error_budget(resp)
            if resp.status_code in (420, 429, 500, 502, 503, 504):
                _log_esi_trouble(f"HTTP {resp.status_code}", url,
                                 f"attempt {attempt}/{retries} after {took:.1f} s")
            elif took >= SLOW_ESI_SECONDS:
                _log_esi_trouble("slow read", url, f"{took:.1f} s")
            if resp.status_code == 200:
                if auth_role:
                    _note_last_modified(resp)
                return resp
            if resp.status_code in (420, 429):  # ESI error-limited (420) or plain HTTP rate-limited (429)
                self._wait_for_retry(resp, attempt)
                continue
            if resp.status_code == 520 and "ConStopSpamming" in (resp.text or ""):
                wait = self._con_stop_spamming_wait(resp)
                if wait is None:
                    raise ESIStatusError(
                        resp.status_code,
                        f"HTTP {resp.status_code} for {url}: {resp.text[:300]}",
                    )
                # Small buffer past remainingTime; still sit it out only when
                # short enough not to hold a job slot / expire the bearer.
                wait = wait + 0.25
                if wait <= MAX_RETRY_AFTER_WAIT_SECONDS and attempt < retries:
                    time.sleep(wait)
                    continue
                raise ESIRateLimited(wait, "contract-items")
            if resp.status_code in (500, 502, 503, 504) and attempt < retries:
                time.sleep(attempt * 1.5)
                continue
            raise ESIStatusError(
                resp.status_code,
                f"HTTP {resp.status_code} for {url}: {resp.text[:300]}",
            )
        raise ESIError(f"Exhausted retries for {url}")

    @staticmethod
    def _con_stop_spamming_wait(resp: requests.Response) -> Optional[float]:
        """remainingTime from a 520 ConStopSpamming body, in seconds.
        CCP counts in 100-ns ticks (1e7 per second). Unreadable -> None.
        Live body shape: {"error":"ConStopSpamming, details: {\"remainingTime\": N}"}."""
        text = resp.text or ""
        try:
            body = resp.json()
        except (ValueError, TypeError):
            body = {}
        err = str((body or {}).get("error") or text)
        if "ConStopSpamming" not in err and "ConStopSpamming" not in text:
            return None
        m = re.search(r'remainingTime["\\\s:]+(\d+)', err) or re.search(
            r'remainingTime["\\\s:]+(\d+)', text)
        if m:
            return max(int(m.group(1)) / 1e7, 0.0)
        if "details:" in err:
            try:
                nested = json.loads(err.split("details:", 1)[-1].strip())
                return max(int(nested["remainingTime"]) / 1e7, 0.0)
            except (ValueError, TypeError, KeyError, AttributeError):
                return None
        return None

    @classmethod
    def clear_contract_items_limiter(cls) -> None:
        """Drop the per-character contract-items pace tracker (tests)."""
        with cls._contract_items_lock:
            cls._contract_items_times.clear()

    @classmethod
    def _character_id_from_role(cls, auth_role: Optional[str]) -> Optional[int]:
        if not auth_role or ":" not in auth_role:
            return None
        try:
            return int(auth_role.rsplit(":", 1)[-1])
        except ValueError:
            return None

    @classmethod
    def _await_contract_items_slot(cls, character_id: int) -> None:
        """At most _CONTRACT_ITEMS_MAX_PER_WINDOW calls per character per
        _CONTRACT_ITEMS_WINDOW_SECONDS. Reserves under the lock, sleeps outside."""
        while True:
            with cls._contract_items_lock:
                now = cls._monotonic()
                window = cls._CONTRACT_ITEMS_WINDOW_SECONDS
                times = [t for t in cls._contract_items_times.get(character_id, [])
                         if now - t < window]
                if len(times) < cls._CONTRACT_ITEMS_MAX_PER_WINDOW:
                    times.append(now)
                    cls._contract_items_times[character_id] = times
                    return
                wait = window - (now - times[0])
            if wait > 0:
                time.sleep(wait)

    @classmethod
    def _wait_for_retry(cls, resp: requests.Response, attempt: int) -> None:
        """Sleeps a short backoff, or raises ESIRateLimited for a long one.
        ESI's route groups can ask for many minutes when a bucket is empty (seen
        2026-11-06 on corp-contract, 600 per 15 min). Sleeping that out holds a
        job slot and a thread, and the request's bearer token has expired by the
        time it wakes, which then fails as a confusing 401."""
        wait = cls._retry_after_seconds(resp, attempt)
        if wait > MAX_RETRY_AFTER_WAIT_SECONDS:
            raise ESIRateLimited(wait, resp.headers.get("X-Ratelimit-Group"))
        time.sleep(wait)

    @staticmethod
    def _retry_after_seconds(resp: requests.Response, attempt: int) -> float:
        """How long to back off before retrying a 420/429 - prefers the
        response's own Retry-After header (present on real 429s, confirmed
        live 2026-08-22: a burst-rate limit distinct from ESI's own 420
        error-limit mechanism, seen on the market-order endpoint group under
        region_order_stats_bulk's concurrent load - X-Ratelimit-Limit:
        12000/15m was nowhere near exhausted, so this is a separate,
        shorter-window burst limiter) over the same blind exponential
        backoff used when it's absent (420 responses don't reliably send
        one)."""
        retry_after = resp.headers.get("Retry-After")
        if retry_after is not None:
            try:
                return float(retry_after)
            except ValueError:
                pass
        return min(2 ** attempt, 20)

    def _get(self, path_or_url: str, params: Optional[dict] = None,
             auth_role: Optional[str] = None, retries: int = 3) -> Any:
        return self._get_response(path_or_url, params, auth_role, retries).json()

    def _post_response(self, path: str, json_body: Any, params: Optional[dict] = None,
                       retries: int = 3, timeout: float = 30) -> requests.Response:
        """POST counterpart to _get_response - same retry/backoff behavior
        (420/429 rate-limited, 500/502/503/504) and same ESIError on exhaustion.
        Confirmed real bug: _post_universe_ids/resolve_names used to do a bare
        self.session.post() with no retry at all and raised requests.HTTPError
        (not this codebase's ESIError) on failure - a transient error hit
        while resolving a solar system name (do_set_system) or a batch of
        industry-job installer ids (production/esi_sync.py) produced either an
        unhandled 500 (do_set_system, since api routers only catch
        ActionError) or a silently-dropped chunk (resolve_names used to
        `continue` past any non-200 with no retry and no error at all)."""
        url = f"{self.cfg.esi_base}{path}"
        for attempt in range(1, retries + 1):
            self._await_error_budget()
            try:
                resp = self.session.post(url, json=json_body, params=params, timeout=timeout)
            except requests.RequestException as e:
                # Same transport-to-ESIError conversion as _get_response -
                # a timeout here used to surface as HTTPError/ConnectionError
                # past do_set_system's ActionError wrapping.
                if attempt < retries:
                    time.sleep(attempt * 1.5)
                    continue
                raise ESIError(f"Request failed for {url}: {e}") from e
            self._record_error_budget(resp)
            if resp.status_code == 200:
                return resp
            if resp.status_code in (420, 429):
                self._wait_for_retry(resp, attempt)
                continue
            if resp.status_code in (500, 502, 503, 504) and attempt < retries:
                time.sleep(attempt * 1.5)
                continue
            raise ESIError(f"HTTP {resp.status_code} for {url}: {resp.text[:300]}")
        raise ESIError(f"Exhausted retries for {url}")

    def _get_all_pages(self, path: str, params: Optional[dict] = None, auth_role: Optional[str] = None,
                        max_workers: int = 6) -> list:
        """Confirmed real gap (2026-08-16): pages used to be fetched one at a
        time, strictly sequentially - purely network-latency-bound (each
        page is an independent request, nothing about page N depends on page
        N-1's *content*, only on knowing page 1's X-Pages header to know how
        many more exist). A corp with 9k+ assets (confirmed real account
        data) pages at ESI's standard 1000-items/page into ~10 sequential
        round-trips for that one call alone - during a full ESI sync this
        happens for assets/industry-jobs/blueprints, per character *and* per
        corp. Page 1 still has to be fetched alone first (it's the only way
        to learn X-Pages) - pages 2..N are then fetched concurrently, same
        ThreadPoolExecutor shape goonmetrics_client.py's price_history_
        chunked already uses for the equivalent "many independent chunks,
        latency-bound" situation. Results are reassembled in page order
        before returning, matching the old sequential call's ordering."""
        collector = _last_modified_seen.get()
        expires_collector = _expires_seen.get()
        problem = ""
        for attempt in (1, 2):
            # The collector is bypassed while the pages are read: a rejected
            # pass must not leave its (older cache state) stamps behind. The
            # accepted pass reports its own stamps below.
            token = _last_modified_seen.set(None)
            token_exp = _expires_seen.set(None)
            try:
                started = time.monotonic()
                out, responses, problem = self._get_all_pages_once(
                    path, params, auth_role, max_workers)
                took = time.monotonic() - started
                if took >= SLOW_ESI_SECONDS:
                    _log_esi_trouble("slow paged read", path, f"{took:.1f} s for {len(responses)} pages")
            finally:
                _expires_seen.reset(token_exp)
                _last_modified_seen.reset(token)
            if not problem:
                for page_resp in responses:
                    _note_http_date(page_resp, "Expires", _page_expires_seen.get())
                if auth_role and (collector is not None or expires_collector is not None):
                    for page_resp in responses:
                        token = _last_modified_seen.set(collector)
                        token_exp = _expires_seen.set(expires_collector)
                        try:
                            _note_last_modified(page_resp)
                        finally:
                            _expires_seen.reset(token_exp)
                            _last_modified_seen.reset(token)
                return out
            if attempt == 1:
                log.warning("Inconsistent ESI pages for %s (%s); reloading once", path, problem)
        raise ESIError(f"Inconsistent ESI pages for {path} after retry: {problem}")

    # A last page as long as page 1 on a list this big may mean X-Pages was
    # too small; one probe tells (a 404 counts against ESI's error budget,
    # so a short last page is never probed).
    _FULL_PAGE_PROBE_MIN = 1000

    def _get_all_pages_once(self, path: str, params: Optional[dict], auth_role: Optional[str],
                             max_workers: int) -> tuple[list, list, str]:
        """One pass over every page. Returns (rows, responses, problem);
        `problem` names the failed consistency check, empty when the pages
        belong together."""
        base_params = dict(params or {})
        first_params = dict(base_params, page=1)
        resp = self._get_response(path, first_params, auth_role)
        first_chunk = resp.json()
        if not first_chunk:
            return [], [resp], ""
        total_pages = int(resp.headers.get("X-Pages", "1"))

        def _fetch_page(page: int) -> requests.Response:
            page_params = dict(base_params, page=page)
            return self._get_response(path, page_params, auth_role)

        pages: dict[int, list] = {1: first_chunk}
        responses: dict[int, requests.Response] = {1: resp}
        if total_pages > 1:
            # storage.with_current_tenant: ThreadPoolExecutor workers don't
            # inherit contextvars from the submitting thread - if auth_role's
            # token happens to be expired right now, _fetch_page's auth_header()
            # call would otherwise refresh it from inside a worker thread with no
            # ambient tenant set, 500ing with "no current tenant set".
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                futures = {pool.submit(storage.with_current_tenant(_fetch_page), page): page
                           for page in range(2, total_pages + 1)}
                for future in as_completed(futures):
                    page_resp = future.result()
                    responses[futures[future]] = page_resp
                    pages[futures[future]] = page_resp.json()

        out: list = []
        for page in range(1, total_pages + 1):
            chunk = pages[page]
            # An empty follow-up page inside X-Pages used to silently shorten
            # the list (and replace a good snapshot). Retry once; still empty
            # -> fail closed. An empty first page still means [] above.
            if page > 1 and not chunk:
                page_resp = _fetch_page(page)
                responses[page] = page_resp
                chunk = page_resp.json()
                if not chunk:
                    raise ESIError(
                        f"Empty ESI page {page}/{total_pages} for {path} after retry"
                    )
            out.extend(chunk)

        ordered = [responses[p] for p in range(1, total_pages + 1)]
        problem = self._page_header_problem(ordered, resp.headers.get("X-Pages", "1"))
        if problem:
            return out, ordered, problem
        if (len(first_chunk) >= self._FULL_PAGE_PROBE_MIN
                and len(pages[total_pages]) == len(first_chunk)):
            try:
                extra = _fetch_page(total_pages + 1).json()
            except ESIStatusError as e:
                if e.status not in (400, 404):
                    raise
                extra = []
            if extra:
                return out, ordered, f"data beyond the last page ({total_pages})"
        return out, ordered, ""

    @staticmethod
    def _page_header_problem(responses: list, first_x_pages: str) -> str:
        for number, page_resp in enumerate(responses, start=1):
            if page_resp.headers.get("X-Pages", "1") != first_x_pages:
                return f"X-Pages differs on page {number}"
        stamps = [page_resp.headers.get("Last-Modified") for page_resp in responses]
        if all(stamps) and len(set(stamps)) > 1:
            return "Last-Modified differs between pages"
        return ""

    # -------------------------------------------------- market groups / types
    def list_market_group_ids(self) -> list[int]:
        return self._get("/markets/groups/", params={"datasource": "tranquility"})

    def get_market_group(self, group_id: int) -> dict:
        return self._get(f"/markets/groups/{group_id}/",
                          params={"datasource": "tranquility", "language": "en"})

    def get_type_info(self, type_id: int) -> dict:
        return self._get(f"/universe/types/{type_id}/",
                          params={"datasource": "tranquility", "language": "en"})

    def get_meta_level(self, type_id: int) -> Optional[int]:
        """Fetches just the metaLevel for a type (extra request - prefer
        extract_meta_level() on a get_type_info() response you already have,
        e.g. while walking market groups in candidate_discovery)."""
        return extract_meta_level(self.get_type_info(type_id))

    def get_packaged_volume(self, type_id: int) -> Optional[float]:
        """Packaged (repackaged/cargo) volume for `type_id`, mainly relevant
        for ships - not in Fuzzwork's SDE CSVs, only ESI exposes it per type,
        and only for types where it differs from the flight volume (absent
        otherwise, callers should fall back to the SDE `volume` field)."""
        info = self.get_type_info(type_id)
        value = info.get("packaged_volume")
        return float(value) if value is not None else None

    def corporation_structures(self, corporation_id: int, auth_role: str) -> list[dict]:
        """Lists every Upwell structure the corp owns (name included directly
        in the response) - requires esi-corporations.read_structures.v1 and
        the Station_Manager role in that corporation, but crucially does NOT
        need the querying character to have personally docked at/visited any
        of them, unlike get_structure_name below. Prefer this as the primary
        structure-name-resolution path (see production/actions.py
        do_resolve_structure_name) since it resolves every corp-owned
        structure in one call instead of depending on one character's docking
        history per structure."""
        return self._get_all_pages(f"/corporations/{corporation_id}/structures/",
                                    params={"datasource": "tranquility"}, auth_role=auth_role)

    def get_structure_name(self, structure_id: int, auth_role: str) -> dict:
        """Resolves a player-owned Upwell structure's info (never in the SDE,
        unlike NPC stations) - requires esi-universe.read_structures.v1 and a
        character that can actually "see" the structure (has docking rights/
        has been there), so a 403 from a character without access isn't
        necessarily fatal - caller should retry with a different producer
        character before giving up (see production/actions.py
        do_resolve_structure_name, same fallback pattern esi_sync.py uses for
        corp-level calls). Returns the raw ESI dict (at least `name`, usually
        also `solar_system_id` - GitHub issue #12 needs the latter too, not
        just the name this used to return alone) rather than unpacking it
        here, so a caller needing more of the response later doesn't need
        another round trip."""
        return self._get(f"/universe/structures/{structure_id}/",
                          params={"datasource": "tranquility"}, auth_role=auth_role)

    # -------------------------------------------------------------- markets
    @classmethod
    def _drop_expired_region_books(cls) -> None:
        """Expired books are never read again, only replaced; without this the
        cache kept every type ever priced until the next restart. At most once
        a minute."""
        now = time.time()
        with cls._order_book_locks_guard:
            if now < cls._region_books_next_sweep:
                return
            cls._region_books_next_sweep = now + 60
            for key in [k for k, expires in list(cls._region_order_stats_expires_at.items()) if expires <= now]:
                cls._region_order_stats_expires_at.pop(key, None)
                cls._region_order_stats_cache.pop(key, None)

    def region_orders_raw(self, region_id: int, type_id: int) -> list[dict]:
        """The region's full, unsummarized order book for one type_id - every
        order (both is_buy_order true/false), with location_id so a caller
        can further scope down to one specific station (see
        station_trading/undercut.py, which needs to know *which* competing
        order beat a given own order, not just the best price - the same
        reason structure_orders_raw exists alongside structure_order_stats).

        Uses _get_all_pages defensively: /markets/{region_id}/orders/ is a
        genuinely paginated endpoint per the ESI spec even with a type_id
        filter applied - a single type_id in a normal region is very unlikely
        to exceed one page in practice, but nothing in the spec guarantees
        that, and every other pagination-capable endpoint in this file
        already gets the same treatment.

        Cached class-wide until ESI's Expires (_book_ttl_seconds), keyed by
        (region_id, type_id) - see that constant's own comment (GitHub issue
        #103)."""
        key = (region_id, type_id)
        with self._lock_for_key(self._region_order_stats_locks, key):
            cached = self._region_order_stats_cache.get(key)  # one read: the sweep may drop it
            if cached is not None and time.time() < self._region_order_stats_expires_at.get(key, 0.0):
                return cached

            with _collect_page_expires() as expires:
                orders = self._get_all_pages(
                    f"/markets/{region_id}/orders/",
                    params={"datasource": "tranquility", "type_id": type_id, "order_type": "all"})
            self._drop_expired_region_books()
            self._region_order_stats_cache[key] = orders
            self._region_order_stats_expires_at[key] = time.time() + _book_ttl_seconds(expires)
            return orders

    def region_order_stats(self, region_id: int, type_id: int) -> OrderStats:
        """Regional order-book stats for one type_id - summarizes
        region_orders_raw (see that method's own docstring for the
        pagination/caching details, shared by both)."""
        return _summarize_orders(self.region_orders_raw(region_id, type_id))

    def region_order_stats_bulk(self, region_id: int, type_ids: list[int], max_workers: int = 10) -> dict[int, OrderStats]:
        """Same as region_order_stats, but for many type_ids concurrently. ESI
        has no multi-type_id batch endpoint for regional orders (each type_id
        needs its own call), but the calls are independent and each already
        server-side filtered (small payload) - running them on a small thread
        pool cuts wall-clock time roughly by max_workers vs. one-by-one, since
        the cost here is almost entirely network round-trip latency, not
        local computation. A failed lookup for one type_id doesn't affect the
        others (falls back to an empty OrderStats).

        GitHub issue #58 (found in a full-codebase audit 2026-08-21): wraps
        the submitted call in storage.with_current_tenant - ThreadPoolExecutor
        worker threads don't inherit contextvars from the submitting thread
        (see that function's own docstring), so without this, anything on
        this path that transitively touches storage.py (e.g. TokenManager
        refreshing an expired token if auth_role is ever added here) would
        run with no ambient tenant set on the worker thread - dormant today
        since region_order_stats never sets auth_role (public endpoint), but
        the same bug class this codebase has already fixed twice elsewhere
        (esi_client._get_all_pages's own internal use, production/esi_sync.py's
        sync_esi)."""
        results: dict[int, OrderStats] = {}
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = {pool.submit(storage.with_current_tenant(self.region_order_stats), region_id, tid): tid
                       for tid in type_ids}
            for future in as_completed(futures):
                tid = futures[future]
                try:
                    results[tid] = future.result()
                except ESIError:
                    results[tid] = OrderStats(None, 0.0, None, 0.0)
        return results

    def region_orders_raw_bulk(self, region_id: int, type_ids: list[int],
                                max_workers: int = 10) -> dict[int, list[dict]]:
        """Same ThreadPoolExecutor + with_current_tenant shape as
        region_order_stats_bulk, but returns the raw order list per type_id
        instead of aggregated OrderStats percentiles.

        Station Trading's undercut check (station_trading/undercut.py) needs
        individual orders: is_buy_order, location_id vs cfg.station_id, and
        order_id so the trader's own listings can be excluded before taking
        min (sell) / max (buy) competitor price. region_order_stats_bulk's
        OrderStats cannot answer that - swapping it in would silently compare
        against a region-wide percentile that mixes stations and own orders.
        A failed lookup for one type_id falls back to [] (no competitor
        visible) rather than aborting the rest of the book."""
        results: dict[int, list[dict]] = {}
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = {pool.submit(storage.with_current_tenant(self.region_orders_raw), region_id, tid): tid
                       for tid in type_ids}
            for future in as_completed(futures):
                tid = futures[future]
                try:
                    results[tid] = future.result()
                except ESIError:
                    results[tid] = []
        return results

    def structure_order_stats(self, structure_id: int, type_id: int, auth_role: str) -> OrderStats:
        """Player-structure order-book stats for one type_id.
        Requires a token with esi-markets.structure_markets.v1 for a character
        docked at / with access to that structure. Prefer
        structure_order_stats_bulk() when you need this for many type_ids -
        ESI's structure-orders endpoint has no type_id filter, so this method
        downloads the *entire* structure order book on every call; calling it
        once per shortlist item repeatedly re-downloads the same book from
        scratch (this was the single biggest cause of a slow shortlist
        refresh - see structure_order_stats_bulk)."""
        orders = self._get_all_pages(f"/markets/structures/{structure_id}/",
                                      params={"datasource": "tranquility"}, auth_role=auth_role)
        orders = [o for o in orders if o.get("type_id") == type_id]
        return _summarize_orders(orders)

    def structure_orders_raw(self, structure_id: int, auth_role: str,
                             allow_stale: bool = True,
                             max_wait: Optional[float] = None) -> list[dict]:
        """The structure's full, unsummarized order book (every order, every
        type_id) - shared raw fetch behind structure_order_stats_bulk and
        own_orders.check_undercut_pooled, both of which need the whole book anyway
        (ESI's /markets/structures/{id}/ endpoint has no type_id filter) and
        would otherwise each re-download it separately.

        Cached class-wide until ESI's Expires (_book_ttl_seconds), keyed by
        (structure_id, auth_role). The book is the same market, but the
        ESI response depends on which character's token fetched it
        (docking/ACL). auth_role is that principal; tenant_id is not.

        For _STRUCTURE_BOOK_STALE_SECONDS after that, `allow_stale` callers
        get the expired book at once and a background thread reads the new
        one. `allow_stale=False` waits for it. A 403 is remembered per
        principal for _STRUCTURE_BOOK_FORBIDDEN_TTL seconds.

        With `max_wait` a missing book is read in a background thread and
        ESIBookSlow is raised when it takes longer than that many seconds,
        counted from the start of the read: a second caller during the same
        slow read does not wait the full time again.
        """
        key = (structure_id, auth_role)
        if allow_stale:
            # Before the key lock: a refresh in flight holds it.
            book = self._stale_structure_book(key)
            if book is not None:
                return book
        if max_wait is not None:
            return self._structure_book_within(key, max_wait)
        with self._lock_for_key(self._structure_book_locks, key):
            if (key in self._structure_book_cache
                    and time.time() < self._structure_book_expires_at.get(key, 0.0)):
                return list(self._structure_book_cache[key])
            forbidden = self._structure_book_forbidden.get(key)
            if forbidden is not None:
                if time.time() - forbidden[0] < self._STRUCTURE_BOOK_FORBIDDEN_TTL:
                    raise ESIStatusError(403, forbidden[1])
                self._structure_book_forbidden.pop(key, None)

            try:
                with _collect_page_expires() as expires:
                    orders = self._get_all_pages(
                        f"/markets/structures/{structure_id}/",
                        params={"datasource": "tranquility"}, auth_role=auth_role,
                        max_workers=self._STRUCTURE_BOOK_WORKERS)
            except ESIStatusError as e:
                if e.status == 403:
                    self._structure_book_forbidden[key] = (time.time(), str(e))
                    # Access is gone: the old book must not be served either.
                    self._structure_book_cache.pop(key, None)
                    self._structure_book_expires_at.pop(key, None)
                raise
            self._structure_book_cache[key] = orders
            self._structure_book_expires_at[key] = time.time() + _book_ttl_seconds(expires)
            return list(orders)

    def _stale_structure_book(self, key: tuple[int, str]) -> Optional[list[dict]]:
        """The expired-but-recent book for `key`, after making sure one
        background refresh is running; None when the caller has to go the
        normal way (fresh book, no book, or too old)."""
        now = time.time()
        with self._order_book_locks_guard:
            book = self._structure_book_cache.get(key)
            expired_for = now - self._structure_book_expires_at.get(key, 0.0)
            if book is None or not 0 <= expired_for < self._STRUCTURE_BOOK_STALE_SECONDS:
                return None
        self._start_book_refresh(key)
        return list(book)

    def _structure_book_within(self, key: tuple[int, str], max_wait: float) -> list[dict]:
        with self._order_book_locks_guard:
            if (key in self._structure_book_cache
                    and time.time() < self._structure_book_expires_at.get(key, 0.0)):
                return list(self._structure_book_cache[key])
            forbidden = self._structure_book_forbidden.get(key)
        if forbidden is not None and time.time() - forbidden[0] < self._STRUCTURE_BOOK_FORBIDDEN_TTL:
            raise ESIStatusError(403, forbidden[1])
        refresh = self._start_book_refresh(key)
        if refresh is None:  # no thread to be had: read it here
            return self.structure_orders_raw(key[0], key[1], allow_stale=False)
        if not refresh.done.wait(max(0.0, max_wait - (time.monotonic() - refresh.started))):
            raise ESIBookSlow(f"The order book of structure {key[0]} took longer than {max_wait:g} s.")
        if refresh.error is not None:
            raise refresh.error
        return list(refresh.orders or [])

    def _start_book_refresh(self, key: tuple[int, str]) -> Optional[_BookRefresh]:
        """The running background read of `key`, started if there is none.
        None when no thread could be started."""
        with self._order_book_locks_guard:
            refresh = self._structure_book_refreshing.get(key)
            start = refresh is None
            if start:
                refresh = self._structure_book_refreshing[key] = _BookRefresh()
        if start:
            # A client of its own: requests.Session and TokenManager belong to
            # the request that is about to finish. with_current_tenant: a
            # token refresh in the thread writes under this tenant.
            try:
                worker = type(self)(self.cfg, TokenManager(self.tokens.cfg))
                threading.Thread(
                    target=storage.with_current_tenant(lambda: worker._refresh_structure_book(key, refresh)),
                    daemon=True, name=f"structure-book-{key[0]}",
                ).start()
            except Exception as e:  # noqa: BLE001 - the next caller tries again
                log.warning("Could not start a structure book refresh", exc_info=True)
                with self._order_book_locks_guard:
                    self._structure_book_refreshing.pop(key, None)
                refresh.error = e
                refresh.done.set()
                return None
        return refresh

    def _refresh_structure_book(self, key: tuple[int, str], refresh: _BookRefresh) -> None:
        try:
            refresh.orders = self.structure_orders_raw(key[0], key[1], allow_stale=False)
        except Exception as e:  # noqa: BLE001 - handed to whoever waits for this read
            refresh.error = e
            log.warning("Background refresh of structure book %s failed: %s", key[0], e)
        finally:
            with self._order_book_locks_guard:
                self._structure_book_refreshing.pop(key, None)
            refresh.done.set()

    def structure_order_stats_bulk(self, structure_id: int, type_ids: list[int],
                                    auth_role: str,
                                    max_wait: Optional[float] = None) -> dict[int, OrderStats]:
        """Downloads the structure's full order book exactly once (ESI's
        /markets/structures/{id}/ endpoint has no type_id filter, unlike
        regional orders), then groups locally per type_id - replaces what used
        to be one full-book re-download *per shortlist item*. `max_wait`: see
        structure_orders_raw."""
        orders = self.structure_orders_raw(structure_id, auth_role, max_wait=max_wait)
        by_type: dict[int, list[dict]] = {}
        for o in orders:
            by_type.setdefault(o.get("type_id"), []).append(o)
        return {tid: _summarize_orders(by_type.get(tid, [])) for tid in type_ids}

    def structure_order_stats_bulk_or_goonmetrics(
        self, structure_id: int, type_ids: list[int], auth_roles: list[str],
        goonmetrics_market_slug: Optional[str],
    ) -> tuple[dict[int, OrderStats], bool]:
        """Failsafe wrapper around structure_order_stats_bulk (confirmed with
        the user 2026-08-24): tries the real structure order book first,
        falling back to a Goonmetrics current-price snapshot (GoonmetricsClient.
        current_prices(goonmetrics_market_slug)) whenever that's unavailable
        - no character logged in at all, or the ESI call itself fails (lost
        docking access, ESI outage). Returns (stats_by_id, used_fallback) so
        callers can surface the degraded-precision warning to the user.

        `auth_roles` is every candidate character's auth_role, tried in order
        (actions.structure_book_auth_roles) - confirmed real bug 2026-09-25:
        esi-markets.structure_markets.v1 needs real in-game docking access to
        *that* structure, an unrelated fact from having the "Structure market
        book" capability ticked or a token that carries the scope. A buyer
        character that only ever operates at Jita can have both and still get
        a live 403 "Market access denied" for the C-J structure. Trying only
        one arbitrary candidate meant the whole feature broke the moment such
        a character happened to sort/list before a character that actually
        has access - so every candidate is tried, and only exhausting all of
        them (not just the first ESIError) falls through to Goonmetrics.

        The synthesized OrderStats only ever has sell_percentile/
        buy_percentile populated, from Goonmetrics' best-ask/best-bid
        snapshot - not a real percentile over actual orders, and
        sell_volume/buy_volume are always 0.0 since Goonmetrics' current-
        price endpoint carries no order-book depth at all. Good enough for
        "roughly what's this worth" (Shortlist/Ore Shortlist/Reprocessing
        Quote); deliberately NOT used by own_orders.check_undercut_pooled, whose
        entire purpose is comparing against real competing orders - a
        fallback there could silently report "not undercut" when a real
        order says otherwise, worse than a hard failure.

        Raises ESIError (same type the real call raises, so callers' own
        ActionError wrapping needs no change) only when BOTH every candidate
        in `auth_roles` AND the Goonmetrics fallback are unavailable."""
        last_error: Optional[Exception] = None
        for auth_role in auth_roles:
            try:
                return self.structure_order_stats_bulk(structure_id, type_ids, auth_role=auth_role), False
            except ESIError as e:
                last_error = e
        if goonmetrics_market_slug:
            from .goonmetrics_client import GoonmetricsClient  # local import: avoids a hard esi_client<->goonmetrics_client coupling for callers that never hit this fallback
            try:
                prices = GoonmetricsClient(self.cfg).current_prices(goonmetrics_market_slug)
            except requests.RequestException as e:
                last_error = last_error or e
            else:
                wanted = set(type_ids)
                return {
                    p.type_id: OrderStats(sell_percentile=p.sell or None, sell_volume=0.0,
                                           buy_percentile=p.buy or None, buy_volume=0.0)
                    for p in prices if p.type_id in wanted
                }, True
        if not auth_roles:
            raise ESIError("No character shares the structure market book, and no Goonmetrics "
                            "fallback market configured (structure_market_slug). Enable "
                            "\"Structure market book\" for a character on the Characters page.")
        raise ESIError(f"{last_error} (No Goonmetrics fallback market configured either.)")

    def region_market_history(self, region_id: int, type_id: int) -> list[dict]:
        """Official ESI daily history (used as a fallback / cross-check to Goonmetrics)."""
        return self._get(f"/markets/{region_id}/history/",
                          params={"datasource": "tranquility", "type_id": type_id})

    # ------------------------------------------------------------ industry
    def get_adjusted_prices(self, type_ids: Optional[list[int]] = None,
                             cache_seconds: float = 3600) -> dict[int, float]:
        """ESI has no per-type lookup, it returns every published type's
        adjusted price in one call - so fetch the full list (cached
        class-wide for `cache_seconds`, see _adjusted_prices_cache's own
        comment) and filter locally.

        On fetch failure, a cache younger than PRICE_DATA_MAX_STALE_SECONDS
        is returned with a warning (better than zeros). A subsequent failure
        within _PRICE_FETCH_FAIL_BACKOFF_SECONDS reuses that value without
        another HTTP attempt, so planners do not queue behind the lock.
        """
        with ESIClient._prices_indices_lock:
            now = time.time()
            cache = ESIClient._adjusted_prices_cache
            age = (now - ESIClient._adjusted_prices_cache_at) if cache is not None else None
            needs_fetch = cache is None or (age is not None and age > cache_seconds)
            if needs_fetch:
                in_fail_backoff = (
                    cache is not None
                    and ESIClient._adjusted_prices_fail_at > 0
                    and (now - ESIClient._adjusted_prices_fail_at)
                    < ESIClient._PRICE_FETCH_FAIL_BACKOFF_SECONDS
                    and age is not None
                    and age <= ESIClient.PRICE_DATA_MAX_STALE_SECONDS
                )
                if in_fail_backoff:
                    pass  # keep cache; skip HTTP for the backoff window
                else:
                    try:
                        rows = self._get("/markets/prices/", params={"datasource": "tranquility"})
                        # Confirmed real (2026-09-16): a genuine response always
                        # covers thousands of published types - a 200 response that
                        # happens to carry zero rows is an ESI-side anomaly, not a
                        # documented/expected shape. Treat it the same as a real
                        # fetch failure (raise, don't cache) rather than caching a
                        # known-bad empty result for the full cache_seconds window -
                        # that used to silently zero every BuildJobEntry.job_cost
                        # for up to an hour with no error anywhere (production/
                        # engine.py's _PlanContext already logs+falls back on this
                        # exception, see its own comment).
                        if not rows:
                            raise ESIError(
                                "ESI /markets/prices/ returned zero rows - treating as a failed fetch."
                            )
                        ESIClient._adjusted_prices_cache = {
                            row["type_id"]: row["adjusted_price"]
                            for row in rows if "adjusted_price" in row
                        }
                        ESIClient._adjusted_prices_cache_at = now
                        ESIClient._adjusted_prices_fail_at = 0.0
                        cache = ESIClient._adjusted_prices_cache
                    except Exception as e:
                        if (cache is not None
                                and age is not None
                                and age <= ESIClient.PRICE_DATA_MAX_STALE_SECONDS):
                            ESIClient._adjusted_prices_fail_at = now
                            log.warning(
                                "ESI get_adjusted_prices failed (%s); serving cache %.0fs old",
                                e, age,
                            )
                        else:
                            raise
            if cache is None:
                raise ESIError("ESI adjusted prices unavailable.")
        if type_ids is None:
            return dict(cache)
        return {t: cache.get(t, 0) for t in type_ids}

    def get_system_cost_indices(self, system_id: int,
                                 activities: tuple = ("manufacturing", "reaction", "invention"),
                                 cache_seconds: float = 21600) -> dict[str, float]:
        """ESI returns every solar system's cost indices in one call - fetch
        once (cached class-wide for `cache_seconds`, see
        _adjusted_prices_cache's own comment), then look up `system_id` and
        filter to `activities`. Missing activities are omitted.

        On fetch failure, a cache younger than PRICE_DATA_MAX_STALE_SECONDS
        is returned with a warning. An empty 200 is treated as failure so it
        cannot overwrite a good cache. Fail-backoff matches get_adjusted_prices.
        """
        with ESIClient._prices_indices_lock:
            now = time.time()
            cache = ESIClient._cost_indices_cache
            age = (now - ESIClient._cost_indices_cache_at) if cache is not None else None
            needs_fetch = cache is None or (age is not None and age > cache_seconds)
            if needs_fetch:
                in_fail_backoff = (
                    cache is not None
                    and ESIClient._cost_indices_fail_at > 0
                    and (now - ESIClient._cost_indices_fail_at)
                    < ESIClient._PRICE_FETCH_FAIL_BACKOFF_SECONDS
                    and age is not None
                    and age <= ESIClient.PRICE_DATA_MAX_STALE_SECONDS
                )
                if in_fail_backoff:
                    pass
                else:
                    try:
                        rows = self._get("/industry/systems/", params={"datasource": "tranquility"})
                        if not rows:
                            raise ESIError(
                                "ESI /industry/systems/ returned zero rows - treating as a failed fetch."
                            )
                        ESIClient._cost_indices_cache = {
                            row["solar_system_id"]: {
                                idx["activity"]: idx["cost_index"]
                                for idx in row.get("cost_indices", [])
                            }
                            for row in rows
                        }
                        ESIClient._cost_indices_cache_at = now
                        ESIClient._cost_indices_fail_at = 0.0
                        cache = ESIClient._cost_indices_cache
                    except Exception as e:
                        if (cache is not None
                                and age is not None
                                and age <= ESIClient.PRICE_DATA_MAX_STALE_SECONDS):
                            ESIClient._cost_indices_fail_at = now
                            log.warning(
                                "ESI get_system_cost_indices failed (%s); serving cache %.0fs old",
                                e, age,
                            )
                        else:
                            raise
            if cache is None:
                raise ESIError("ESI cost indices unavailable.")
            system_indices = cache.get(system_id)
        if system_indices is None:
            raise ESIError(f"No cost indices found for solar system {system_id}.")
        return {a: system_indices[a] for a in activities if a in system_indices}

    # ------------------------------------------------------------ characters
    def character_search(self, name: str) -> Optional[int]:
        """Resolves a character name to its ID via a strict (exact, case-
        insensitive) match against /universe/ids/."""
        result = self._post_universe_ids([name])
        chars = result.get("characters") or []
        for c in chars:
            if c["name"].lower() == name.lower():
                return c["id"]
        return chars[0]["id"] if chars else None

    def resolve_system_id(self, name: str) -> Optional[int]:
        """Resolves a solar system name (e.g. "Jita", "Amarr") to its ID via
        the same /universe/ids/ endpoint character_search uses. Solar system
        names are unique and never change, so callers are expected to resolve
        once (e.g. when a Settings form is saved) and store the ID, not
        re-resolve on every calculation."""
        result = self._post_universe_ids([name])
        systems = result.get("systems") or []
        for s in systems:
            if s["name"].lower() == name.strip().lower():
                return s["id"]
        return None

    def _write(
        self, method: str, path: str, *, auth_role: str, json_body: Any = None,
        params: Optional[dict] = None, idempotent: bool = False,
        expect: tuple[int, ...] = (200, 201, 204), timeout: float = 30,
    ) -> requests.Response:
        """Authenticated write (POST/PUT/DELETE) with a retry policy that
        depends on whether repeating the request is safe.

        `_post_response`/`_get_response` retry on transport errors and 5xx and
        accept only HTTP 200. For a write that is wrong twice over: ESI answers
        201/204 for the calls here (so every success would be read as a
        failure), and a retry after a timeout can repeat a non-idempotent action
        - a mail sent twice (docs/CHARACTER_MANAGEMENT_PLAN.md R3).

        - 420/429: ESI rejected the request before processing it, so waiting
          and repeating is always safe (any method).
        - transport errors and 5xx: retried only when `idempotent` (PUT/DELETE
          that set a state); otherwise `ESIDeliveryUnknown`.
        - any other unexpected status: `ESIHTTPError` (no retry).
        """
        url = f"{self.cfg.esi_base}{path}"
        try:
            headers = dict(self.tokens.auth_header(auth_role))
        except RefreshTokenRejected as e:
            raise ESIStatusError(
                400,
                f"Token refresh failed for role '{auth_role}': refresh token rejected. "
                f"Re-authorize this character.",
            ) from e
        except requests.RequestException as e:
            raise ESIError(
                f"Token refresh failed for role '{auth_role}': {e}. Re-authorize this character."
            ) from e
        request_params = {"datasource": "tranquility", **(params or {})}
        attempts = 3
        for attempt in range(1, attempts + 1):
            self._await_error_budget()
            try:
                resp = self.session.request(
                    method, url, json=json_body, params=request_params, headers=headers, timeout=timeout,
                )
            except requests.RequestException as e:
                if idempotent and attempt < attempts:
                    time.sleep(attempt * 1.5)
                    continue
                error_cls = ESIError if idempotent else ESIDeliveryUnknown
                raise error_cls(f"Request failed for {url}: {e}") from e
            self._record_error_budget(resp)
            if resp.status_code in expect:
                return resp
            if resp.status_code in (420, 429) and attempt < attempts:
                self._wait_for_retry(resp, attempt)
                continue
            if resp.status_code in (500, 502, 503, 504):
                if idempotent and attempt < attempts:
                    time.sleep(attempt * 1.5)
                    continue
                if not idempotent:
                    raise ESIDeliveryUnknown(f"HTTP {resp.status_code} for {url}")
            raise ESIHTTPError(
                resp.status_code, resp.text[:300], f"HTTP {resp.status_code} for {url}",
            )
        raise ESIError(f"Exhausted retries for {url}")  # pragma: no cover - loop always returns/raises

    def _post_universe_ids(self, names: list[str]) -> dict:
        return self._post_response("/universe/ids/", names, params={"datasource": "tranquility"}).json()

    def character_orders(self, character_id: int, auth_role: str) -> list[dict]:
        """This character's open market orders (buy and sell)."""
        return self._get(f"/characters/{character_id}/orders/",
                          params={"datasource": "tranquility"}, auth_role=auth_role)

    def character_orders_history(self, character_id: int, auth_role: str) -> list[dict]:
        """Cancelled/expired/fulfilled personal orders (last 90 days). Same
        scope as `character_orders`. Used by the Production ledger archive
        for broker-fee attribution (docs/PRODUCTION_REALIZED_PROFIT_PLAN.md)."""
        return self._get_all_pages(
            f"/characters/{character_id}/orders/history/",
            params={"datasource": "tranquility"}, auth_role=auth_role,
        )

    def corporation_orders(self, corporation_id: int, auth_role: str) -> list[dict]:
        """Requires esi-markets.read_corporation_orders.v1 + the character
        holding the Accountant or Trader role in that corporation. Stock
        sitting in a corp hangar (see corporation_assets) is often listed for
        sale via a *corp* order funded by the corp wallet, not a personal one
        - without this, do_unlisted_stock/sync_esi would only ever see
        personal orders and wrongly flag corp-hangar stock as unlisted even
        when it's actually for sale (confirmed bug: a real corp sell order
        for stock physically in the corp hangar was invisible to both)."""
        return self._get_all_pages(f"/corporations/{corporation_id}/orders/",
                                    params={"datasource": "tranquility"}, auth_role=auth_role)

    def corporation_orders_history(self, corporation_id: int, auth_role: str) -> list[dict]:
        """Corp order history (last 90 days). Same scope/roles as
        `corporation_orders`. Production ledger archive only."""
        return self._get_all_pages(
            f"/corporations/{corporation_id}/orders/history/",
            params={"datasource": "tranquility"}, auth_role=auth_role,
        )

    def character_affiliation(self, character_ids: list[int], *, timeout: float = 30,
                              retries: int = 3) -> dict[int, tuple[int, Optional[int]]]:
        """POST /characters/affiliation/. Public, no auth, up to 1000 ids per
        call. Not cached: a corp change has to show up on the next access-gate
        check, and character_public_info's cache can stay stale across one.
        Returns {character_id: (corporation_id, alliance_id)}. Ids ESI omits
        are absent from the dict."""
        out: dict[int, tuple[int, Optional[int]]] = {}
        unique_ids = list(dict.fromkeys(int(i) for i in character_ids))
        for i in range(0, len(unique_ids), 1000):
            chunk = unique_ids[i:i + 1000]
            resp = self._post_response(
                "/characters/affiliation/", chunk,
                params={"datasource": "tranquility"},
                retries=retries, timeout=timeout,
            )
            for row in resp.json():
                alliance = row.get("alliance_id")
                out[int(row["character_id"])] = (
                    int(row["corporation_id"]),
                    int(alliance) if alliance else None,
                )
        return out

    def search_corporations_alliances(self, name: str) -> list[dict]:
        """Exact, case-insensitive corporation and alliance matches via
        /universe/ids/ (same endpoint as character_search). Each hit is
        {"type": "corporation"|"alliance", "id", "name"}."""
        want = name.strip().lower()
        result = self._post_universe_ids([name])
        hits: list[dict] = []
        for entry in result.get("corporations") or []:
            if entry["name"].lower() == want:
                hits.append({"type": "corporation", "id": entry["id"], "name": entry["name"]})
        for entry in result.get("alliances") or []:
            if entry["name"].lower() == want:
                hits.append({"type": "alliance", "id": entry["id"], "name": entry["name"]})
        return hits

    def character_public_info(self, character_id: int) -> dict:
        """Public endpoint, no auth - used to resolve corporation_id for
        corp-level calls (and, docs/ESI_ACCESS_PLAN.md Known gap 2, the
        Characters page's "access via" column).

        Cached class-wide for _CHARACTER_PUBLIC_INFO_CACHE_TTL seconds,
        keyed by character_id - see that constant's own comment. Every
        existing caller (esi_data/backfill.py, the orchestrator) benefits from this too, not just the new
        column - both can call this once per character multiple times in
        the same run."""
        key = character_id
        with self._lock_for_key(self._character_public_info_locks, key):
            cached_at = self._character_public_info_cache_at.get(key, 0.0)
            if (key in self._character_public_info_cache
                    and (time.time() - cached_at) < self._CHARACTER_PUBLIC_INFO_CACHE_TTL):
                return self._character_public_info_cache[key]
            info = self._get(f"/characters/{character_id}/", params={"datasource": "tranquility"})
            self._character_public_info_cache[key] = info
            self._character_public_info_cache_at[key] = time.time()
            return info

    def corporation_public_info(self, corporation_id: int) -> dict:
        """Public endpoint, no auth - used to resolve a corp's name for
        display (the Characters page's Corporations table used to show the
        raw corporation_id instead - confirmed real gap 2026-09-21).

        Cached class-wide for _CORPORATION_PUBLIC_INFO_CACHE_TTL seconds,
        keyed by corporation_id - same shape as character_public_info
        above, for the same reason (rendered on every Characters page load;
        also already used by orchestrator.py's corp-membership pass and
        do_resolve_structure_name's corp-name lookup, both of which now
        benefit too)."""
        key = corporation_id
        with self._lock_for_key(self._corporation_public_info_locks, key):
            cached_at = self._corporation_public_info_cache_at.get(key, 0.0)
            if (key in self._corporation_public_info_cache
                    and (time.time() - cached_at) < self._CORPORATION_PUBLIC_INFO_CACHE_TTL):
                return self._corporation_public_info_cache[key]
            info = self._get(f"/corporations/{corporation_id}/", params={"datasource": "tranquility"})
            self._corporation_public_info_cache[key] = info
            self._corporation_public_info_cache_at[key] = time.time()
            return info

    def character_roles(self, character_id: int, auth_role: str) -> dict:
        """Requires esi-characters.read_corporation_roles.v1 (the
        "corporation_roles" Access capability, docs/ESI_ACCESS_PLAN.md
        Known gap 2 - the Corporations table's role warning). Returns the
        raw ESI shape: {"roles": [...], "roles_at_base": [...],
        "roles_at_hq": [...], "roles_at_other": [...]} - callers use the
        base "roles" list (HQ-independent, e.g. "Director"/"Accountant"),
        matching the corp_roles tuples the registry already uses elsewhere
        (production/esi_data/registry.py's OwnedDataKind.corp_roles). Not
        cached - a stale role warning defeats its own purpose (same
        reasoning the plan document gives for why this stayed a live check
        rather than an opportunistic sync-time fill)."""
        return self._get(f"/characters/{character_id}/roles/",
                          params={"datasource": "tranquility"}, auth_role=auth_role)

    # ------------------------------------------------- assets / industry / BPs
    def character_assets(self, character_id: int, auth_role: str) -> list[dict]:
        """Requires esi-assets.read_assets.v1."""
        return self._get_all_pages(f"/characters/{character_id}/assets/",
                                    params={"datasource": "tranquility"}, auth_role=auth_role)

    def corporation_assets(self, corporation_id: int, auth_role: str) -> list[dict]:
        """Requires esi-assets.read_corporation_assets.v1 + the character holding
        the Director role in that corporation."""
        return self._get_all_pages(f"/corporations/{corporation_id}/assets/",
                                    params={"datasource": "tranquility"}, auth_role=auth_role)

    _ASSET_NAMES_CHUNK = 1000  # ESI accepts at most 1000 ids per names call

    def _asset_names(self, path: str, item_ids: list[int], auth_role: str) -> list[dict]:
        """POST /assets/names in chunks. Read-only despite the verb, so a
        transport error or 5xx is safely retried (`idempotent`). ESI only names
        singletons and answers 404 for a chunk it cannot resolve at all; that
        is reported as an empty chunk, not an error, because a name is a
        nicety and must never fail the asset sync (docs/ASSET_MANAGER_PLAN.md
        P-05)."""
        out: list[dict] = []
        for i in range(0, len(item_ids), self._ASSET_NAMES_CHUNK):
            chunk = [int(x) for x in item_ids[i:i + self._ASSET_NAMES_CHUNK]]
            try:
                resp = self._write("POST", path, auth_role=auth_role, json_body=chunk,
                                   idempotent=True, expect=(200,))
            except ESIHTTPError as e:
                if e.status == 404:
                    continue
                raise
            out.extend(resp.json() or [])
        return out

    def character_asset_names(self, character_id: int, item_ids: list[int],
                              auth_role: str) -> list[dict]:
        """`[{"item_id", "name"}]`. Requires esi-assets.read_assets.v1."""
        return self._asset_names(f"/characters/{character_id}/assets/names/", item_ids, auth_role)

    def corporation_asset_names(self, corporation_id: int, item_ids: list[int],
                                auth_role: str) -> list[dict]:
        """Requires esi-assets.read_corporation_assets.v1 + Director."""
        return self._asset_names(f"/corporations/{corporation_id}/assets/names/", item_ids, auth_role)

    def corporation_divisions(self, corporation_id: int, auth_role: str) -> dict:
        """`{"hangar": [{"division", "name"}], "wallet": [...]}`. Requires
        esi-corporations.read_divisions.v1 + the Director role."""
        return self._get(f"/corporations/{corporation_id}/divisions/",
                         params={"datasource": "tranquility"}, auth_role=auth_role)

    def character_industry_jobs(self, character_id: int, auth_role: str,
                                *, include_completed: bool = False) -> list[dict]:
        """Requires esi-industry.read_character_jobs.v1. Confirmed against the
        ESI spec: unlike the corporation variant below, this endpoint has no
        `page` param / X-Pages header at all - plain _get (not _get_all_pages,
        which would still work by accident since it defaults to one page, but
        implies pagination capability this endpoint doesn't have).

        `include_completed=False` is the snapshot default (planner/jobs.py).
        The Production ledger archive fetches a second pass with
        `include_completed=True` (docs/PRODUCTION_REALIZED_PROFIT_PLAN.md).
        """
        return self._get(
            f"/characters/{character_id}/industry/jobs/",
            params={
                "datasource": "tranquility",
                "include_completed": "true" if include_completed else "false",
            },
            auth_role=auth_role,
        )

    def corporation_industry_jobs(self, corporation_id: int, auth_role: str,
                                  *, include_completed: bool = False) -> list[dict]:
        """Requires esi-industry.read_corporation_jobs.v1 + Director role.

        Same `include_completed` split as `character_industry_jobs`: snapshot
        stays active-only; the ledger archive uses completed=true.
        """
        return self._get_all_pages(
            f"/corporations/{corporation_id}/industry/jobs/",
            params={
                "datasource": "tranquility",
                "include_completed": "true" if include_completed else "false",
            },
            auth_role=auth_role,
        )

    def character_blueprints(self, character_id: int, auth_role: str) -> list[dict]:
        """Requires esi-characters.read_blueprints.v1."""
        return self._get_all_pages(f"/characters/{character_id}/blueprints/",
                                    params={"datasource": "tranquility"}, auth_role=auth_role)

    def corporation_blueprints(self, corporation_id: int, auth_role: str) -> list[dict]:
        """Requires esi-corporations.read_blueprints.v1 + Director role."""
        return self._get_all_pages(f"/corporations/{corporation_id}/blueprints/",
                                    params={"datasource": "tranquility"}, auth_role=auth_role)

    # ------------------------------------------------------------- contracts
    def character_contracts(self, character_id: int, auth_role: str) -> list[dict]:
        """Requires esi-contracts.read_character_contracts.v1. Every contract
        the character is issuer, acceptor, or assignee of, only up to 30
        days old or still `in_progress`/`outstanding` (ESI's own retention
        rule, not filtered here) - doctrine/esi_sync.py narrows this further
        to item_exchange + outstanding + this app's own structure before
        ever fetching a single contract's items."""
        return self._get_all_pages(f"/characters/{character_id}/contracts/",
                                    params={"datasource": "tranquility"}, auth_role=auth_role)

    def corporation_contracts(self, corporation_id: int, auth_role: str) -> list[dict]:
        """Requires esi-contracts.read_corporation_contracts.v1. Same
        retention/shape as character_contracts, corp-wide."""
        return self._get_all_pages(f"/corporations/{corporation_id}/contracts/",
                                    params={"datasource": "tranquility"}, auth_role=auth_role)

    def character_contract_items(self, character_id: int, contract_id: int, auth_role: str) -> list[dict]:
        """Requires esi-contracts.read_character_contracts.v1 (same scope as
        character_contracts, not a separate one). A contract's item list
        never changes after creation (ESI guarantee) - doctrine/esi_sync.py
        relies on this to only re-fetch items for contracts it hasn't
        already stored. Paced per character against ESI's ConStopSpamming
        wall (see _await_contract_items_slot)."""
        self._await_contract_items_slot(int(character_id))
        return self._get(f"/characters/{character_id}/contracts/{contract_id}/items/",
                          params={"datasource": "tranquility"}, auth_role=auth_role)

    def corporation_contract_items(self, corporation_id: int, contract_id: int, auth_role: str) -> list[dict]:
        """Requires esi-contracts.read_corporation_contracts.v1. Paced per
        character (from auth_role) against ESI's ConStopSpamming wall."""
        character_id = self._character_id_from_role(auth_role)
        if character_id is not None:
            self._await_contract_items_slot(character_id)
        return self._get(f"/corporations/{corporation_id}/contracts/{contract_id}/items/",
                          params={"datasource": "tranquility"}, auth_role=auth_role)

    def public_contracts(self, region_id: int) -> list[dict]:
        """Unauthenticated GET /contracts/public/{region_id}/ - every public
        contract currently open in that region (paginated). Doctrine's Contract
        Market (GitHub issue #428) filters further to item_exchange in one
        solar system. Not cached: one tenant-level job reads it, and a region
        list held in memory would stay until the process restarts."""
        return self._get_all_pages(
            f"/contracts/public/{int(region_id)}/",
            params={"datasource": "tranquility"},
        )

    def public_contract_items(self, contract_id: int) -> list[dict]:
        """Unauthenticated GET /contracts/public/items/{contract_id}/. A
        contract's item list never changes, so Contract Market stores it per
        contract and only calls this for new ones. Raises ESIError when the
        contract is gone."""
        return self._get(
            f"/contracts/public/items/{int(contract_id)}/",
            params={"datasource": "tranquility"},
        )

    def character_wallet_transactions(self, character_id: int, auth_role: str,
                                       from_id: Optional[int] = None) -> list[dict]:
        """This character's wallet transaction history.
        Returns up to 2500 transactions (ESI's fixed per-call cap for this
        endpoint), most recent first. This endpoint uses cursor pagination via
        `from_id` (pass the oldest transaction_id from a previous call to page
        further back in time) rather than the page/X-Pages scheme
        _get_all_pages handles, so it can't use that helper -
        trade_reconciliation.fetch_recent_transactions loops this until it's covered the requested
        lookback window."""
        params = {"datasource": "tranquility"}
        if from_id is not None:
            params["from_id"] = from_id
        return self._get(f"/characters/{character_id}/wallet/transactions/",
                          params=params, auth_role=auth_role)

    def character_wallet_balance(self, character_id: int, auth_role: str) -> float:
        """This character's current ISK wallet balance (a bare float, not a
        list/object - ESI's own response shape for this endpoint). Same
        esi-wallet.read_character_wallet.v1 scope character_wallet_
        transactions already needs, no new grant required."""
        return self._get(f"/characters/{character_id}/wallet/",
                          params={"datasource": "tranquility"}, auth_role=auth_role)

    def corporation_wallet_balances(self, corporation_id: int, auth_role: str) -> list[dict]:
        """GET /corporations/{corporation_id}/wallets/ - every division's
        current balance in one call ({"division": int, "balance": float}
        per division), not a per-division call like the transactions/
        journal endpoints above. Requires esi-wallet.read_corporation_
        wallets.v1 plus Accountant or Junior_Accountant, same as
        corporation_wallet_transactions - a Junior Accountant may still
        only see a subset of divisions in the response, same "union across
        candidate roles" reasoning fetch_corporation_wallet already applies
        to transactions/journal."""
        return self._get(f"/corporations/{corporation_id}/wallets/",
                          params={"datasource": "tranquility"}, auth_role=auth_role)

    def character_wallet_journal(self, character_id: int, auth_role: str) -> list[dict]:
        """This character's wallet journal (every ISK-moving event, not just
        market trades - contract payments, bounties, taxes, ...). Standard
        page/X-Pages pagination (_get_all_pages), unlike character_wallet_
        transactions' from_id cursor scheme above - confirmed against ESI's
        own OpenAPI spec (2026-08-29), not assumed. A `market_transaction`
        entry's `amount` is the GROSS ISK value of that fill (confirmed with
        the user, 2026-09-25); a structure sale's tax is a separate
        `transaction_tax` entry. Read by esi_data/fetchers.py for the
        wallet-journal snapshot. Requires esi-wallet.read_character_wallet.v1 -
        the same scope character_wallet_transactions already needs, no new
        grant required."""
        return self._get_all_pages(f"/characters/{character_id}/wallet/journal/",
                                    params={"datasource": "tranquility"}, auth_role=auth_role)

    def corporation_wallet_transactions(self, corporation_id: int, division: int, auth_role: str,
                                         from_id: Optional[int] = None) -> list[dict]:
        """GET /corporations/{corporation_id}/wallets/{division}/transactions/

        One of the seven corporation wallet divisions (ESI path param
        `division` minimum=1 maximum=7, swagger maxItems=7 on the wallets
        list; confirmed against esi-swagger-specs latest, 2026-09-20).
        Returns up to 2500 transactions (same maxItems as the character
        endpoint), most recent first. Cursor pagination via `from_id` — NOT
        page/X-Pages — so this cannot use _get_all_pages; esi_data/fetchers.py
        pages it the same way it pages character_wallet_transactions.

        Requires esi-wallet.read_corporation_wallets.v1 plus the in-game
        Accountant or Junior_Accountant role (NOT Director, which
        corporation_assets/jobs/blueprints use, and NOT Station_Manager,
        which corporation_structures uses). That scope is on
        OAuthConfig.scopes (buyer/seller login); a character added before
        it existed needs to be re-added before corp-wallet fetches succeed
        for it — until then ESI 403s for that corp. Not on PRODUCTION_SCOPES (Production has no
        wallet consumer).
        """
        params = {"datasource": "tranquility"}
        if from_id is not None:
            params["from_id"] = from_id
        return self._get(
            f"/corporations/{corporation_id}/wallets/{division}/transactions/",
            params=params, auth_role=auth_role,
        )

    def corporation_wallet_journal(self, corporation_id: int, division: int, auth_role: str) -> list[dict]:
        """GET /corporations/{corporation_id}/wallets/{division}/journal/

        Standard page/X-Pages pagination (_get_all_pages), unlike
        corporation_wallet_transactions' from_id cursor scheme — the two
        corp-wallet endpoints differ the same way the two character-wallet
        endpoints already do (confirmed against esi-swagger-specs latest,
        2026-09-20: journal has `page` + X-Pages, transactions have
        `from_id` and no X-Pages). `division` is 1-7. Same scope and
        Accountant / Junior_Accountant role as
        corporation_wallet_transactions (scope is on OAuthConfig.scopes;
        see that method for the re-auth note).

        Its `market_transaction` entries carry the GROSS ISK value of a fill,
        not net of sales tax, same as character_wallet_journal.
        """
        return self._get_all_pages(
            f"/corporations/{corporation_id}/wallets/{division}/journal/",
            params={"datasource": "tranquility"}, auth_role=auth_role,
        )

    def character_skills(self, character_id: int, auth_role: str) -> dict:
        """Requires esi-skills.read_skills.v1. Returns {"skills": [{"skill_id",
        "active_skill_level", ...}], "total_sp", ...} - used to derive industry
        job-slot counts (see production/constants.py job_slots_from_skills)."""
        return self._get(f"/characters/{character_id}/skills/",
                          params={"datasource": "tranquility"}, auth_role=auth_role)

    # ---- Character Management (docs/CHARACTER_MANAGEMENT_PLAN.md phase 1)
    def _live_character_read(
        self, what: str, character_id: int, auth_role: str, path: str,
        params: Optional[dict] = None, ttl: Optional[float] = None, extra: tuple = (),
        cache: bool = True, paged: bool = False,
    ):
        """TTL-cached authenticated GET keyed by (tenant_id, what, character_id,
        *extra).

        Fail-closed on a missing tenant (same spirit as storage.connect()):
        an unscoped key would be exactly the cross-tenant leak R16 exists to
        prevent. The per-key lock serializes two racers on a cold key only.
        `cache=False` (archive backfill: thousands of one-off pages) goes
        straight to ESI and never stores anything in process memory.
        """
        tenant_id = storage.get_current_tenant()
        if not tenant_id:
            raise RuntimeError("live character read requires a tenant in scope")
        request_params = {"datasource": "tranquility", **(params or {})}
        fetch = self._get_all_pages if paged else self._get
        if not cache:
            return fetch(path, params=request_params, auth_role=auth_role)
        key = (str(tenant_id), what, int(character_id), *extra)
        ttl = self._LIVE_CHARACTER_CACHE_TTL if ttl is None else ttl
        with self._lock_for_key(self._live_character_locks, key):
            cached_at = self._live_character_cache_at.get(key, 0.0)
            if key in self._live_character_cache and (time.time() - cached_at) < ttl:
                return self._live_character_cache[key]
            value = fetch(path, params=request_params, auth_role=auth_role)
            self._live_character_cache[key] = value
            self._live_character_cache_at[key] = time.time()
        self._prune_live_character_cache(ttl)
        return value

    @classmethod
    def _prune_live_character_cache(cls, ttl: float) -> None:
        """Expired entries are otherwise only ever *replaced*, never removed:
        paging through a big mailbox would grow this dict without bound. Cheap
        no-op below a small size; above it, drop everything older than the
        longest TTL in use (bodies, 10 minutes)."""
        if len(cls._live_character_cache) <= 256:
            return
        horizon = time.time() - max(ttl, cls._MAIL_BODY_CACHE_TTL)
        with cls._order_book_locks_guard:
            for key in [k for k, at in cls._live_character_cache_at.items() if at < horizon]:
                cls._live_character_cache.pop(key, None)
                cls._live_character_cache_at.pop(key, None)

    @classmethod
    def invalidate_live_character_caches(cls, tenant_id: str, character_id: int, prefix: str = "") -> None:
        """Drops one character's live entries (e.g. every `mail_*` read after a
        send/organize action, so the next list shows the change instantly)."""
        cid, tid = int(character_id), str(tenant_id)
        with cls._order_book_locks_guard:
            for key in [k for k in cls._live_character_cache
                        if k[0] == tid and k[2] == cid and k[1].startswith(prefix)]:
                cls._live_character_cache.pop(key, None)
                cls._live_character_cache_at.pop(key, None)

    def character_location(self, character_id: int, auth_role: str) -> dict:
        """Requires esi-location.read_location.v1. {"solar_system_id",
        "station_id"?, "structure_id"?}. Live, 60s cache, never stored."""
        return self._live_character_read(
            "location", character_id, auth_role, f"/characters/{character_id}/location/")

    def character_ship(self, character_id: int, auth_role: str) -> dict:
        """Requires esi-location.read_ship_type.v1. {"ship_type_id",
        "ship_item_id", "ship_name"}. Live, 60s cache, never stored."""
        return self._live_character_read(
            "ship", character_id, auth_role, f"/characters/{character_id}/ship/")

    def character_online(self, character_id: int, auth_role: str) -> dict:
        """Requires esi-location.read_online.v1. {"online", "last_login",
        "last_logout", "logins"}. Live, 60s cache, never stored."""
        return self._live_character_read(
            "online", character_id, auth_role, f"/characters/{character_id}/online/")

    def character_fatigue(self, character_id: int, auth_role: str) -> dict:
        """Requires esi-characters.read_fatigue.v1. {"jump_fatigue_expire_date"?,
        "last_jump_date"?, "last_update_date"?} (all optional: a character
        without fatigue may return an empty object). Live, 60s cache, never
        stored."""
        return self._live_character_read(
            "fatigue", character_id, auth_role, f"/characters/{character_id}/fatigue/")

    def character_wallet_journal_live(self, character_id: int, auth_role: str) -> list[dict]:
        """Requires esi-wallet.read_character_wallet.v1. The same journal
        `character_wallet_journal` fetches for Trading, but read live for
        Character Info: 2 min cache, never stored. ESI holds 30 days."""
        return self._live_character_read(
            "wallet_journal", character_id, auth_role, f"/characters/{character_id}/wallet/journal/",
            ttl=120.0, paged=True)

    def character_contacts(self, character_id: int, auth_role: str) -> list[dict]:
        """Requires esi-characters.read_contacts.v1. [{"contact_id",
        "contact_type", "standing", "is_blocked"?, "is_watched"?,
        "label_ids"?}]. Live, 2 min cache, never stored."""
        return self._live_character_read(
            "contacts", character_id, auth_role, f"/characters/{character_id}/contacts/", ttl=120.0, paged=True)

    def character_contact_labels(self, character_id: int, auth_role: str) -> list[dict]:
        """Requires esi-characters.read_contacts.v1. [{"label_id",
        "label_name"}]. Live, 2 min cache, never stored."""
        return self._live_character_read(
            "contact_labels", character_id, auth_role, f"/characters/{character_id}/contacts/labels/", ttl=120.0)

    def character_calendar(self, character_id: int, auth_role: str) -> list[dict]:
        """Requires esi-calendar.read_calendar_events.v1. Up to 50 upcoming
        events: [{"event_id", "event_date", "title", "importance",
        "event_response"}]. Live, 2 min cache, never stored."""
        return self._live_character_read(
            "calendar", character_id, auth_role, f"/characters/{character_id}/calendar/", ttl=120.0)

    def character_calendar_event(self, character_id: int, auth_role: str, event_id: int) -> dict:
        """Requires esi-calendar.read_calendar_events.v1. {"event_id", "date",
        "duration", "importance", "owner_id", "owner_name", "owner_type",
        "response", "text", "title"}. One call per event, fetched only when
        the user opens it; live, 10 min cache, never stored."""
        return self._live_character_read(
            "calendar_event", character_id, auth_role, f"/characters/{character_id}/calendar/{int(event_id)}/",
            ttl=600.0, extra=(int(event_id),))

    def character_standings(self, character_id: int, auth_role: str) -> list[dict]:
        """Requires esi-characters.read_standings.v1. [{"from_id",
        "from_type" (agent|npc_corp|faction), "standing"}]. Snapshot-synced
        by the standings fetcher, not cached here."""
        return self._get(f"/characters/{character_id}/standings/",
                         params={"datasource": "tranquility"}, auth_role=auth_role)

    def character_notifications(self, character_id: int, auth_role: str) -> list[dict]:
        """Requires esi-characters.read_notifications.v1. [{"notification_id",
        "type", "sender_id", "sender_type", "timestamp", "is_read"?, "text"?}].
        Snapshot-synced; `text` is YAML."""
        return self._get(f"/characters/{character_id}/notifications/",
                         params={"datasource": "tranquility"}, auth_role=auth_role)

    def character_clones(self, character_id: int, auth_role: str) -> dict:
        """Requires esi-clones.read_clones.v1. {"home_location": {"location_id",
        "location_type"}, "jump_clones": [{"jump_clone_id", "location_id",
        "location_type", "implants": [type_id], "name"?}],
        "last_clone_jump_date", "last_station_change_date"}. Snapshot-synced."""
        return self._get(f"/characters/{character_id}/clones/",
                         params={"datasource": "tranquility"}, auth_role=auth_role)

    def character_implants(self, character_id: int, auth_role: str) -> list[int]:
        """Requires esi-clones.read_implants.v1. [type_id] of the active
        implants. Snapshot-synced."""
        return self._get(f"/characters/{character_id}/implants/",
                         params={"datasource": "tranquility"}, auth_role=auth_role)

    def character_loyalty_points(self, character_id: int, auth_role: str) -> list[dict]:
        """Requires esi-characters.read_loyalty.v1. [{"corporation_id",
        "loyalty_points"}]. Snapshot-synced by the loyalty fetcher."""
        return self._get(f"/characters/{character_id}/loyalty/points/",
                         params={"datasource": "tranquility"}, auth_role=auth_role)

    def character_corporation_history(self, character_id: int) -> list[dict]:
        """Public endpoint, no auth. [{"corporation_id", "start_date",
        "record_id", "is_deleted"?}], cached like character_public_info
        (public data, so sharing the cache across tenants is safe)."""
        key = int(character_id)
        with self._lock_for_key(self._character_corp_history_locks, key):
            cached_at = self._character_corp_history_cache_at.get(key, 0.0)
            if key in self._character_corp_history_cache and (
                time.time() - cached_at
            ) < self._CHARACTER_PUBLIC_INFO_CACHE_TTL:
                return self._character_corp_history_cache[key]
            history = self._get(f"/characters/{character_id}/corporationhistory/",
                                params={"datasource": "tranquility"})
            self._character_corp_history_cache[key] = history
            self._character_corp_history_cache_at[key] = time.time()
            return history

    # ---- Mail (docs/CHARACTER_MANAGEMENT_PLAN.md phase 3): live reads only.
    # ESIError text can embed the start of a response body - the mail actions
    # never pass it on (see character_management/mail_actions._esi_failure).
    def character_mail_headers(
        self, character_id: int, auth_role: str, labels: Optional[list[int]] = None,
        last_mail_id: Optional[int] = None, cache: bool = True,
    ) -> list[dict]:
        """Requires esi-mail.read_mail.v1. Up to 50 headers, newest first:
        [{"mail_id", "from", "subject", "timestamp", "is_read", "labels",
        "recipients": [{"recipient_id", "recipient_type"}]}]. `last_mail_id`
        is the paging cursor (the smallest id of the previous page)."""
        params: dict = {}
        if labels:
            params["labels"] = ",".join(str(int(x)) for x in labels)
        if last_mail_id:
            params["last_mail_id"] = int(last_mail_id)
        return self._live_character_read(
            "mail_headers", character_id, auth_role, f"/characters/{character_id}/mail/",
            params=params, ttl=self._MAIL_LIST_CACHE_TTL,
            extra=(tuple(sorted(int(x) for x in labels or ())), int(last_mail_id or 0)), cache=cache,
        )

    def character_mail_labels(self, character_id: int, auth_role: str) -> dict:
        """{"total_unread_count", "labels": [{"label_id", "name", "color", "unread_count"}]}"""
        return self._live_character_read(
            "mail_labels", character_id, auth_role, f"/characters/{character_id}/mail/labels/",
            ttl=self._MAIL_LIST_CACHE_TTL,
        )

    def character_mail_lists(self, character_id: int, auth_role: str) -> list[dict]:
        """[{"mailing_list_id", "name"}] - the lists this character subscribes to."""
        return self._live_character_read(
            "mail_lists", character_id, auth_role, f"/characters/{character_id}/mail/lists/",
            ttl=self._MAIL_LIST_CACHE_TTL,
        )

    def character_mail_body(
        self, character_id: int, auth_role: str, mail_id: int, cache: bool = True,
    ) -> dict:
        """{"body", "from", "subject", "timestamp", "labels", "read",
        "recipients"} for one mail."""
        return self._live_character_read(
            "mail_body", character_id, auth_role, f"/characters/{character_id}/mail/{int(mail_id)}/",
            ttl=self._MAIL_BODY_CACHE_TTL, extra=(int(mail_id),), cache=cache,
        )

    # ---- Mail writes (phase 4). Each needs the matching *capability* ticked
    # (mail_send / mail_organize) and a token holding its scope.
    def send_mail(self, character_id: int, auth_role: str, payload: dict) -> int:
        """Requires esi-mail.send_mail.v1. Sends one mail and returns its
        mail_id. NEVER retried (see _write): a transport error or 5xx raises
        ESIDeliveryUnknown, and the caller must tell the user to check the
        Sent folder before sending again. `payload`: {"approved_cost", "body",
        "recipients": [{"recipient_id", "recipient_type"}], "subject"}."""
        resp = self._write(
            "POST", f"/characters/{character_id}/mail/", auth_role=auth_role, json_body=payload,
            idempotent=False, expect=(200, 201),
        )
        return int(resp.json())

    def update_mail(self, character_id: int, auth_role: str, mail_id: int, changes: dict) -> None:
        """Requires esi-mail.organize_mail.v1. `changes`: {"read": bool} and/or
        {"labels": [label_id, ...]}. Idempotent (sets state), so retried."""
        self._write(
            "PUT", f"/characters/{character_id}/mail/{int(mail_id)}/", auth_role=auth_role,
            json_body=changes, idempotent=True, expect=(200, 204),
        )

    def delete_mail(self, character_id: int, auth_role: str, mail_id: int) -> None:
        """Requires esi-mail.organize_mail.v1. Deletes one mail in the game."""
        self._write(
            "DELETE", f"/characters/{character_id}/mail/{int(mail_id)}/", auth_role=auth_role,
            idempotent=True, expect=(200, 204),
        )

    def create_mail_label(self, character_id: int, auth_role: str, name: str, color: str) -> int:
        """Requires esi-mail.organize_mail.v1. Returns the new label_id. Not
        idempotent (a repeat would create a second label): no retry on 5xx."""
        resp = self._write(
            "POST", f"/characters/{character_id}/mail/labels/", auth_role=auth_role,
            json_body={"name": name, "color": color}, idempotent=False, expect=(200, 201),
        )
        return int(resp.json())

    def delete_mail_label(self, character_id: int, auth_role: str, label_id: int) -> None:
        """Requires esi-mail.organize_mail.v1."""
        self._write(
            "DELETE", f"/characters/{character_id}/mail/labels/{int(label_id)}/", auth_role=auth_role,
            idempotent=True, expect=(200, 204),
        )

    def resolve_recipient_names(self, names: list[str]) -> dict[str, list[dict]]:
        """Exact-name lookup for mail recipients via POST /universe/ids/ (no
        auth). {"character": [{"id","name"}], "corporation": [...],
        "alliance": [...]}; a name ESI does not know is simply absent."""
        result = self._post_universe_ids(list(dict.fromkeys(n for n in names if n)))
        return {
            "character": list(result.get("characters") or []),
            "corporation": list(result.get("corporations") or []),
            "alliance": list(result.get("alliances") or []),
        }

    def search_entities(self, query: str, limit: int = 8) -> list[dict]:
        """Characters, corporations and alliances named exactly `query`, for the
        compose recipient autocomplete, as [{"type", "id", "name"}]. Exact only:
        CCP removed the public GET /search/ route, and the search that remains
        needs a login with a scope this app does not request."""
        found = self.resolve_recipient_names([query])
        return [
            {"type": kind, "id": int(hit["id"]), "name": hit["name"]}
            for kind in ("character", "corporation", "alliance")
            for hit in (found.get(kind) or [])[:limit]
        ]

    def resolve_names_cached(self, ids: list[int]) -> dict[int, str]:
        """resolve_names with a shared 1 h in-memory cache (public data).
        Mailing-list ids are NOT resolvable via /universe/names/ (one invalid
        id would 404 the whole batch) - callers take those from the mail
        lists endpoint instead."""
        now = time.time()
        out: dict[int, str] = {}
        missing: list[int] = []
        for i in dict.fromkeys(int(x) for x in ids if x):
            hit = self._names_cache.get(i)
            if hit and now - hit[0] < self._NAMES_CACHE_TTL:
                out[i] = hit[1]
            else:
                missing.append(i)
        if missing:
            for i, name in self.resolve_names(missing).items():
                self._names_cache[i] = (now, name)
                out[i] = name
        return out

    def character_attributes(self, character_id: int, auth_role: str) -> dict:
        """Requires esi-skills.read_skills.v1 (same scope as character_skills).
        {"charisma", "intelligence", "memory", "perception", "willpower",
        "bonus_remaps"?, "last_remap_date"?, "accrued_remap_cooldown_date"?}."""
        return self._get(f"/characters/{character_id}/attributes/",
                         params={"datasource": "tranquility"}, auth_role=auth_role)

    def character_skillqueue(self, character_id: int, auth_role: str) -> list[dict]:
        """Requires esi-skills.read_skillqueue.v1. [{"queue_position",
        "skill_id", "finished_level", "start_date"?, "finish_date"?,
        "training_start_sp"?, "level_start_sp"?, "level_end_sp"?}] - the
        dates are absent for a paused queue."""
        return self._get(f"/characters/{character_id}/skillqueue/",
                         params={"datasource": "tranquility"}, auth_role=auth_role)

    def character_planets(self, character_id: int, auth_role: str) -> list[dict]:
        """Requires esi-planets.manage_planets.v1. One entry per colony:
        {"planet_id", "planet_type", "solar_system_id", "upgrade_level",
        "num_pins", "last_update", "owner_id"}."""
        return self._get(f"/characters/{character_id}/planets/",
                         params={"datasource": "tranquility"}, auth_role=auth_role)

    def character_planet(self, character_id: int, planet_id: int, auth_role: str) -> dict:
        """Requires esi-planets.manage_planets.v1. The colony's pins, links
        and routes as of its `last_update` (not a live simulation)."""
        return self._get(f"/characters/{character_id}/planets/{int(planet_id)}/",
                         params={"datasource": "tranquility"}, auth_role=auth_role)

    def resolve_names(self, ids: list[int]) -> dict[int, str]:
        """Batch id->name resolution via POST /universe/names/ (public, no
        auth, up to 1000 ids/call) - used to resolve industry job installer_id
        to a display name. Unknown/invalid ids are silently omitted (ESI
        itself omits them from the response body, not this method's doing).
        A transient error retries (via _post_response) instead of the old
        bare "any non-200 -> silently drop this whole chunk of up to 1000
        names, no retry, no error" behavior - a real error-limit hit while
        resolving a large batch of industry-job installer ids used to
        silently produce permanent str(installer_id) fallbacks with no
        indication it was ever fixable."""
        if not ids:
            return {}
        out: dict[int, str] = {}
        unique_ids = list(dict.fromkeys(ids))
        for i in range(0, len(unique_ids), 1000):
            chunk = unique_ids[i:i + 1000]
            resp = self._post_response("/universe/names/", chunk, params={"datasource": "tranquility"})
            for entry in resp.json():
                out[entry["id"]] = entry["name"]
        return out


# Module-level switch for the one comparison script that wants the old
# count-based rule. Not a setting and not read from config.
PERCENTILE_BY_VOLUME = True


def _summarize_orders(orders: list[dict], by_volume: Optional[bool] = None) -> OrderStats:
    """percentile = 5th percentile sell price / 95th percentile buy price (a
    robust proxy for "realistic" best price, ignoring outlier orders), volume
    = sum of volume_remain across all orders on that side.

    The percentile is weighted by volume_remain: the price of the first order
    (best price first) at which the cumulative listed volume reaches 5% of the
    side's volume, so one tiny order cannot set the price of a deep book.
    `by_volume=False` (or PERCENTILE_BY_VOLUME = False) gives the old rule
    that counts orders instead, kept for before/after comparisons.
    """
    if by_volume is None:
        by_volume = PERCENTILE_BY_VOLUME
    sell_orders = [o for o in orders if not o["is_buy_order"]]
    buy_orders = [o for o in orders if o["is_buy_order"]]
    sell_vol = sum(o["volume_remain"] for o in sell_orders)
    buy_vol = sum(o["volume_remain"] for o in buy_orders)
    if by_volume:
        sell_p = _volume_percentile(sell_orders, 0.05, descending=False)
        buy_p = _volume_percentile(buy_orders, 0.05, descending=True)
    else:
        sell_p = _percentile(sorted(o["price"] for o in sell_orders), 0.05)
        buy_p = _percentile(sorted((o["price"] for o in buy_orders), reverse=True), 0.05)
    return OrderStats(
        sell_percentile=sell_p,
        sell_volume=sell_vol,
        buy_percentile=buy_p,
        buy_volume=buy_vol,
    )


def _summarize_orders_by_count(orders: list[dict]) -> OrderStats:
    """The previous, order-count based rule under its own name (comparison
    scripts and tests)."""
    return _summarize_orders(orders, by_volume=False)


def _volume_percentile(side_orders: list[dict], pct: float, descending: bool) -> Optional[float]:
    """Price of the first order, walking from the best price (lowest for
    sells, highest for buys), where the cumulative volume_remain reaches `pct`
    of the side's total volume. Empty side -> None. A side whose orders all
    report zero volume falls back to the count-based rule."""
    if not side_orders:
        return None
    ordered = sorted(side_orders, key=lambda o: o["price"], reverse=descending)
    total = sum(o["volume_remain"] for o in ordered)
    if total <= 0:
        return _percentile([o["price"] for o in ordered], pct)
    threshold = total * pct
    cumulative = 0.0
    for o in ordered:
        cumulative += o["volume_remain"]
        if cumulative >= threshold:
            return o["price"]
    return ordered[-1]["price"]


def _percentile(sorted_values: list[float], pct: float) -> Optional[float]:
    """Count-based percentile (the previous rule; `_summarize_orders(by_volume=
    False)`). `sorted_values` must already be in best-first order (both call sites in
    _summarize_orders sort before calling) - not re-sorted here since both
    callers already have the sort order they need for their own side (sells
    ascending for a low percentile, buys descending so the same `pct` picks
    from the top). Nearest-rank, not interpolated: index = pct fraction into
    the list, clamped to the last element."""
    if not sorted_values:
        return None
    idx = min(int(len(sorted_values) * pct), len(sorted_values) - 1)
    return sorted_values[idx]
