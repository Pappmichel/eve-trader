"""Cross-cutting Trading + Production portfolio/risk overview.

The two tools stay fully independent everywhere else (separate config,
separate ESI scopes, separate UI sections/layouts) - this is the one place
that looks at both together, and it's deliberately additive: a combined
summary alongside each tool's own dedicated views, never a replacement for
either (confirmed with the user).
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from . import storage, timeutil, wealth_cache
from .actions import ActionError
from .config import TRADING_CONFIG, TradingConfig
from .portfolio_wealth import assemble, top_types

log = logging.getLogger(__name__)

# Same window vocabulary as the tool pages (production/realized/period.ts).
# "since_t0" leaves `start` unset so each tool's summary applies the ledger T0.
_PERIOD_DAYS = {"7": 7, "30": 30, "90": 90}
_CARD_LINKS = {
    "production": "/production/realized",
    "trading": "/trading/trades",
    "doctrine": "/doctrine/realized",
    "station_trading": "/station-trading/realized",
}
_CARD_ORDER = ("production", "trading", "doctrine", "station_trading")
_TOOL_LABELS = {
    "production": "Production",
    "trading": "Trading",
    "doctrine": "Doctrine",
    "station_trading": "Station Trading",
}

# Negative cache for `_quotes_available`: a failed Goonmetrics probe can
# hold the market lock for up to 3×60 s; remember the miss per market for
# 15 minutes so a failing snapshot does not re-probe on every tick.
_QUOTES_UNAVAILABLE_TTL = 15 * 60
_quotes_unavailable_until: dict[str, float] = {}
_quotes_unavailable_lock = threading.Lock()


class MarketQuotesUnavailable(RuntimeError):
    """Goonmetrics quotes are unreachable; refuse to write a wealth snapshot."""


def clear_quotes_unavailable_cache() -> None:
    with _quotes_unavailable_lock:
        _quotes_unavailable_until.clear()


def _quotes_available() -> bool:
    """True when Jita current-price quotes can be fetched.

    Home market is probed when set, but an HTTP 4xx there means a wrong slug
    (not an outage): log a warning and continue — valuation already falls
    back to Jita. Jita itself treats every failure (4xx/5xx/timeout/empty)
    as unavailable. A successful probe costs nothing afterward: current_prices
    caches the payload.
    """
    import requests

    from .goonmetrics_client import GoonmetricsClient
    from .production.config import PRODUCTION_CONFIG
    from .production.pricing import JITA_MARKET

    markets = [JITA_MARKET]
    home = getattr(PRODUCTION_CONFIG, "home_market", None)
    if home and home != JITA_MARKET:
        markets.append(home)

    now = time.time()
    with _quotes_unavailable_lock:
        # A remembered outage of any market blocks without another slow probe.
        # A home-market 4xx is a slug problem and is never remembered.
        if any(_quotes_unavailable_until.get(m, 0.0) > now for m in markets):
            return False

    client = GoonmetricsClient()
    for market in markets:
        try:
            prices = client.current_prices(market)
        except requests.HTTPError as e:
            status = getattr(getattr(e, "response", None), "status_code", None)
            if market != JITA_MARKET and status is not None and 400 <= status < 500:
                log.warning(
                    "home market %r quotes returned HTTP %s (likely a bad slug); "
                    "continuing with Jita fallback",
                    market, status,
                )
                continue
            with _quotes_unavailable_lock:
                _quotes_unavailable_until[market] = time.time() + _QUOTES_UNAVAILABLE_TTL
            return False
        except (requests.RequestException, ValueError):
            with _quotes_unavailable_lock:
                _quotes_unavailable_until[market] = time.time() + _QUOTES_UNAVAILABLE_TTL
            return False
        if not prices:
            with _quotes_unavailable_lock:
                _quotes_unavailable_until[market] = time.time() + _QUOTES_UNAVAILABLE_TTL
            return False
    return True


def _realized_window(period: str) -> dict:
    key = str(period or "30").strip()
    now = datetime.now(timezone.utc)
    if key == "since_t0":
        return {"start": None, "end": now, "since_t0": True, "days": None}
    if key not in _PERIOD_DAYS:
        raise ActionError("period must be 7, 30, 90, or since_t0.")
    days = _PERIOD_DAYS[key]
    return {"start": now - timedelta(days=days), "end": now, "since_t0": False, "days": days}


def _card_readers(tool_keys):
    keys = {str(key) for key in (tool_keys or ())}
    readers = []
    if "production" in keys:
        from .production.realized.report import summary as production_summary
        readers.append(("production", production_summary))
    if "trading" in keys:
        from .trade_realized.report import summary as trading_summary
        readers.append(("trading", trading_summary))
    if "doctrine" in keys:
        from .doctrine.realized import summary as doctrine_summary
        readers.append(("doctrine", doctrine_summary))
    if "station_trading" in keys:
        from .station_trading.realized import summary as station_summary
        readers.append(("station_trading", station_summary))
    return readers


def _card_scopes(tool_keys) -> list[tuple]:
    """(channel, wallet_owners, contract_owners) of each granted tool's own
    report scope, the same owner filters its `summary` reads by."""
    keys = {str(key) for key in (tool_keys or ())}
    scopes = []
    if "production" in keys:
        from .production.realized.report import production_scope
        scopes.append(production_scope())
    if "trading" in keys:
        from .trade_realized import report as trading_report
        scopes.append(trading_report._scope())
    if "doctrine" in keys:
        from .doctrine import realized as doctrine_realized
        scopes.append(doctrine_realized._scope())
    if "station_trading" in keys:
        from .station_trading import realized as station_realized
        scopes.append(station_realized._scope())
    return [(s["channel"], s["wallet_owners"], s["contract_owners"]) for s in scopes]


def _unreported_sales(tool_keys, window: dict) -> tuple[int, float, float]:
    """Sales in the period that belong to a granted channel but sit outside
    that channel's own report scope (for example a Trading sale of a wallet
    that is only shared with Production), so no card shows them."""
    from .realized import db as realized_db

    return realized_db.unreported_results(
        _card_scopes(tool_keys), window["start"], window["end"],
    )


def _sales_count(data: dict):
    if "sale_count" in data:
        return data["sale_count"]
    if "contracts" in data:
        return data["contracts"]
    return None


def _freight_of(data: dict) -> tuple[float, float]:
    """Courier and configured-rate freight from one tool's summary.

    Production and Trading put the split on `cost_structure`. Doctrine and
    Station Trading put it on `freight_from_couriers` / `freight_configured`.
    """
    rows = data.get("cost_structure")
    if isinstance(rows, list):
        amounts = {
            row.get("key"): row.get("amount")
            for row in rows if isinstance(row, dict)
        }
        if "freight_courier" in amounts or "freight_configured" in amounts:
            return (
                float(amounts.get("freight_courier") or 0.0),
                float(amounts.get("freight_configured") or 0.0),
            )
    courier = data.get("freight_from_couriers")
    if courier is None:
        courier = data.get("freight_courier")
    return float(courier or 0.0), float(data.get("freight_configured") or 0.0)


def realized_cards(tool_keys, period: str = "30") -> dict:
    """Realized profit for each granted tool over `period`, plus a total.

    `period` is 7, 30, 90, or since_t0. since_t0 is passed through to each
    tool's summary, which applies that ledger's T0. The total is the sum of
    every tool that has a figure, including when only one does (P2). A tool
    that still needs a recompute contributes no number, so a zero from an
    empty archive is not added in as a result. The page shows these numbers
    as returned.
    """
    window = _realized_window(period)
    rows = []
    courier = 0.0
    configured = 0.0
    saw_figure = False
    needs_rebuild = False
    for tool, reader in _card_readers(tool_keys):
        data = reader(**window)
        needs_rebuild = needs_rebuild or bool(data["status"]["needs_rebuild"])
        empty = bool(data["status"]["empty"] or data["status"]["needs_rebuild"])
        if not empty:
            saw_figure = True
            part_courier, part_configured = _freight_of(data)
            courier += part_courier
            configured += part_configured
        rows.append({
            "tool": tool,
            "profit": None if empty else data["realized_profit"],
            "revenue": None if empty else data.get("revenue"),
            "margin": None if empty else data.get("margin"),
            "coverage": None if empty else data.get("coverage"),
            "estimated": False if empty else bool(data.get("estimated")),
            "empty": empty,
            "sales_count": None if empty else _sales_count(data),
            # Sales before their wallet's journal: no tax or fee on record.
            "fees_missing_sales": 0 if empty else int(data.get("fees_missing_sales") or 0),
            "fees_missing_revenue": 0.0 if empty else float(data.get("fees_missing_revenue") or 0.0),
            "link": _CARD_LINKS[tool],
        })
    rows.sort(key=lambda row: _CARD_ORDER.index(row["tool"]))
    ready = [row["profit"] for row in rows if row["profit"] is not None]
    unreported = None
    if saw_figure and not needs_rebuild:
        unreported = _unreported_sales(tool_keys, window)
    return {
        "rows": rows,
        "unreported_sales": None if unreported is None else unreported[0],
        "unreported_revenue": None if unreported is None else unreported[1],
        "unreported_profit": None if unreported is None else unreported[2],
        "total": sum(ready) if ready else None,
        "fees_missing_sales": sum(row["fees_missing_sales"] for row in rows),
        "fees_missing_revenue": sum(row["fees_missing_revenue"] for row in rows),
        "period": str(period or "30"),
        "freight": None if not saw_figure else {"courier": courier, "configured": configured},
    }


def _day(value) -> date:
    return date.fromisoformat(str(value)[:10])


def _week_start(day: date) -> date:
    """Monday, matching the tool pages' weekly bars."""
    return day - timedelta(days=day.weekday())


def _history_bucket(period: str, bucket: Optional[str], summaries: list[dict]) -> str:
    if bucket in ("day", "week"):
        return bucket
    if bucket not in (None, ""):
        raise ActionError("bucket must be day or week.")
    key = str(period or "30").strip()
    if key in _PERIOD_DAYS:
        return "week" if _PERIOD_DAYS[key] > 90 else "day"
    starts = []
    for data in summaries:
        start = (data.get("period") or {}).get("start")
        if start:
            starts.append(_day(start))
    if not starts:
        return "day"
    return "week" if (timeutil.utc_today() - min(starts)).days > 90 else "day"


def realized_history(tool_keys, period: str = "30", bucket: Optional[str] = None) -> dict:
    """Per-bucket realized profit for the channels this session holds.

    Built from each tool's summary()['by_day']. Days with no sale in any
    held channel are omitted. A held channel with no sale in a bucket is 0.
    Week buckets start on Monday. The running total is `cumulative`.
    """
    window = _realized_window(period)
    channels = []
    days_by_tool: dict[str, dict[date, float]] = {}
    summaries = []
    for tool, reader in _card_readers(tool_keys):
        data = reader(**window)
        channels.append(tool)
        summaries.append(data)
        empty = bool(data["status"]["empty"] or data["status"]["needs_rebuild"])
        grouped: dict[date, float] = {}
        if not empty:
            for row in data.get("by_day") or []:
                day = _day(row["date"])
                grouped[day] = grouped.get(day, 0.0) + float(row["profit"])
        days_by_tool[tool] = grouped
    chosen = _history_bucket(period, bucket, summaries)
    buckets: dict[date, dict[str, float]] = {}
    for tool, grouped in days_by_tool.items():
        for day, profit in grouped.items():
            key = _week_start(day) if chosen == "week" else day
            slot = buckets.setdefault(key, {})
            slot[tool] = slot.get(tool, 0.0) + profit
    rows = []
    running = 0.0
    for key in sorted(buckets):
        slot = buckets[key]
        total = sum(slot.get(tool, 0.0) for tool in channels)
        running += total
        row = {"date": key.isoformat(), "total": total, "cumulative": running}
        for tool in channels:
            row[tool] = slot.get(tool, 0.0)
        rows.append(row)
    return {
        "bucket": chosen,
        "channels": channels,
        "period": str(period or "30"),
        "rows": rows,
    }


def _parse_time(value) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _portfolio_data_kinds():
    from .esi_data.registry import OWNED_DATA_KINDS
    return [
        kind for kind in OWNED_DATA_KINDS
        if "portfolio" in kind.consuming_tools and not kind.live_only
    ]


def _tier_hours(cfg: TradingConfig, tier: str) -> float:
    return {
        "frequent": cfg.esi_frequent_interval_hours,
        "normal": cfg.esi_normal_interval_hours,
        "rare": cfg.esi_rare_interval_hours,
    }.get(tier, cfg.esi_normal_interval_hours)


def _stale_portfolio_labels(cfg: TradingConfig, now: datetime) -> list[str]:
    """Labels of Portfolio kinds whose shared owners are past the tier interval."""
    shares = storage.list_esi_sharing("portfolio")
    freshness = {
        (row[0], int(row[1]), row[2]): row[3]
        for row in storage.list_esi_freshness()
    }
    labels = []
    for kind in _portfolio_data_kinds():
        owners = [
            (owner_type, int(owner_id))
            for owner_type, owner_id, data_kind, _tool in shares
            if data_kind == kind.key
        ]
        if not owners:
            continue
        limit = now - timedelta(hours=_tier_hours(cfg, kind.freshness_tier))
        stale = False
        for owner in owners:
            synced = _parse_time(freshness.get((*owner, kind.key)))
            if synced is None or synced <= limit:
                stale = True
                break
        if stale:
            labels.append(kind.label)
    return labels


def attention(tool_keys, cfg: TradingConfig = TRADING_CONFIG, now: Optional[datetime] = None) -> dict:
    """What the Portfolio page should ask the viewer to do.

    Each item is `{key, text, link}`. A realized tool is listed only when
    its summary says `needs_rebuild`. An empty archive that already has a
    run is not a recompute. Stale ESI is one line naming the Portfolio
    kinds that are past their tier interval for an owner shared with
    Portfolio. Stock targets are listed only when this session holds
    Production and none are saved.
    """
    now = now or datetime.now(timezone.utc)
    items = []
    wealth = total_wealth(cfg)
    missing = wealth.get("characters_missing_wallet_scope") or []
    if missing:
        shown = [row["character_name"] for row in missing[:_WALLET_SCOPE_NAMES_SHOWN]]
        if len(missing) > len(shown):
            shown.append(f"... and {len(missing) - len(shown)} more")
        names = ", ".join(shown)
        verb = "has" if len(missing) == 1 else "have"
        items.append({
            "key": "wallet_scope",
            "text": (
                f"{names} {verb} no wallet scope, so their balance is left "
                "out of Total Wealth."
            ),
            "link": "/character-management/characters",
        })
    copies = wealth.get("blueprint_copies_without_runs") or []
    if copies:
        from .realized.names import owner_names
        names = owner_names(row["owner_id"] for row in copies)
        shown = [names.get(row["owner_id"], str(row["owner_id"])) for row in copies[:_WALLET_SCOPE_NAMES_SHOWN]]
        if len(copies) > len(shown):
            shown.append(f"... and {len(copies) - len(shown)} more")
        total = sum(row["copies"] for row in copies)
        noun, verb, pronoun = (
            ("blueprint copy", "is", "it") if total == 1 else ("blueprint copies", "are", "them")
        )
        items.append({
            "key": "copies_without_runs",
            "text": (
                f"{total:,} {noun} of {', '.join(shown)} {verb} known only from assets and left "
                f"out of Total Wealth. Share Blueprints with Portfolio to value {pronoun} by runs."
            ),
            "link": "/character-management/characters",
        })
    for tool, reader in _card_readers(tool_keys):
        data = reader(**_realized_window("30"))
        status = data.get("status") or {}
        if status.get("needs_rebuild"):
            items.append({
                "key": f"recompute_{tool}",
                "text": f"{_TOOL_LABELS[tool]} realized profit needs a recompute.",
                "link": _CARD_LINKS[tool],
            })
    unpriced = int(wealth.get("wealth_unpriced_items") or 0)
    if unpriced:
        noun = "item is" if unpriced == 1 else "items are"
        items.append({
            "key": "unpriced",
            "text": f"{unpriced} unpriced {noun} excluded from Total Wealth.",
            "link": "#unpriced",
        })
    stale = _stale_portfolio_labels(cfg, now)
    if stale:
        items.append({
            "key": "stale_esi",
            "text": "ESI data shared with Portfolio is stale: " + ", ".join(stale) + ".",
            "link": "/character-management/characters",
        })
    if "production" in {str(key) for key in (tool_keys or ())} and not storage.load_stock_targets():
        items.append({
            "key": "stock_targets",
            "text": "Production has no stock targets configured.",
            "link": "/production/stock-targets",
        })
    return {"items": items}


def wealth_change(today: Optional[date] = None) -> dict:
    """ISK and percent change of total_wealth versus the snapshot 1, 7 and
    30 days earlier. A missing row, or a row whose total_wealth is still
    NULL, is None for that horizon. Percent is None when the earlier
    wealth is 0. The page shows these numbers as returned.
    """
    today = today or timeutil.utc_today()
    rows = storage.load_portfolio_snapshots(since=today - timedelta(days=30))
    columns = ("snapshot_date",) + storage.PORTFOLIO_SNAPSHOT_COLUMNS
    by_date = {row[0]: dict(zip(columns, row)) for row in rows}
    current = by_date.get(today, {}).get("total_wealth")

    def point(days: int):
        past = by_date.get(today - timedelta(days=days))
        if current is None or past is None or past.get("total_wealth") is None:
            return None
        earlier = past["total_wealth"]
        isk = current - earlier
        return {"isk": isk, "pct": None if earlier == 0 else isk / earlier}

    return {
        "d1": point(1), "d7": point(7), "d30": point(30),
        "price_jumps": _price_jumps(by_date.get(today), by_date.get(today - timedelta(days=1))),
    }


PRICE_JUMP_RATIO = 2.0
PRICE_JUMP_MIN_SHARE = 0.01


def _price_jumps(current: Optional[dict], previous: Optional[dict]) -> list[dict]:
    """Types in both days' top lists whose unit price doubled or halved and
    whose value moved by at least 1 % of today's total. A change of quantity
    alone is not a jump. Empty when either snapshot has no top list (rows from
    before it was stored) or today has no total."""
    if not current or not previous:
        return []
    now_rows, before_rows = current.get("top_positions"), previous.get("top_positions")
    total = current.get("total_wealth")
    if not isinstance(now_rows, list) or not isinstance(before_rows, list) or not total:
        return []
    before = {int(row["type_id"]): row for row in before_rows}
    jumps = []
    for row in now_rows:
        old = before.get(int(row["type_id"]))
        if old is None or not old.get("unit_price") or row.get("unit_price") is None:
            continue
        ratio = float(row["unit_price"]) / float(old["unit_price"])
        if not (ratio >= PRICE_JUMP_RATIO or ratio <= 1.0 / PRICE_JUMP_RATIO):
            continue
        change = float(row["value"]) - float(old["value"])
        if abs(change) < PRICE_JUMP_MIN_SHARE * abs(float(total)):
            continue
        jumps.append({
            "type_id": int(row["type_id"]),
            "previous_price": float(old["unit_price"]),
            "price": float(row["unit_price"]),
            "value_change": change,
        })
    if jumps:
        names = storage.sde_type_names([jump["type_id"] for jump in jumps])
        for jump in jumps:
            jump["type_name"] = names.get(jump["type_id"])
    jumps.sort(key=lambda jump: (-abs(jump["value_change"]), jump["type_id"]))
    return jumps


def portfolio_overview(cfg: TradingConfig = TRADING_CONFIG) -> dict:
    """Combines Trading's realized P&L (last 30 days of the ledger's Trading
    channel) with Production's stock value into one read-only summary, plus
    a simple day-to-day profit volatility signal. Each half degrades
    independently to zero/None if that tool has no data yet, rather than
    failing the whole overview - e.g. a fresh install with Trading data but
    no Production stock targets configured still shows what it has.

    daily_profit_volatility is a plain population standard deviation of
    per-day realized profit (not a formal Value-at-Risk model - this app has
    no options-pricing-grade statistics infrastructure, and a plain stdev of
    realized daily P&L is the standard, well-understood starting point real
    trading tools use for an at-a-glance risk indicator). None below 2 days
    of data - a single day has no meaningful spread.
    """
    from .trade_realized.report import portfolio_figures
    trading = portfolio_figures()
    trading_realized_profit = trading["trading_realized_profit"]
    trading_average_margin = trading["trading_average_margin"]
    daily_profit_volatility = trading["trading_daily_profit_volatility"]
    trade_count = trading["trading_trade_count"]

    production_stock_value = 0.0
    stock_targets_configured = bool(storage.load_stock_targets())
    if stock_targets_configured:
        from .production.config import PRODUCTION_CONFIG
        from .production.engine import stock_value
        production_stock_value = stock_value(PRODUCTION_CONFIG)["total_value"]

    return {
        "trading_realized_profit": trading_realized_profit,
        "trading_average_margin": trading_average_margin,
        "trading_daily_profit_volatility": daily_profit_volatility,
        "trading_trade_count": trade_count,
        "production_stock_value": production_stock_value,
        "production_stock_targets_configured": stock_targets_configured,
        "combined_value": trading_realized_profit + production_stock_value,
    }


def _priced(type_ids: set[int]) -> dict[int, float]:
    """Goonmetrics current-price quotes for `type_ids`, manual_item_prices
    overriding per type_id. Deliberately reuses production/pricing.py's
    raw Goonmetrics plumbing (`_goonmetrics_prices`, one full-market-list
    call each) rather than the narrower home_prices/jita_prices - those are
    ESI-first and scoped to explicit stock-target type_ids by design, while
    Total Wealth needs every type_id actually owned, a much larger,
    unpredictable set (PORTFOLIO_REWORK_PLAN.md section 6).

    Same rule as the buy list (production/pricing.buy_price): the cheaper
    of the home sell price and Jita sell plus freight
    (ProductionConfig.haul_cost_per_m3 x packaged m3). One overpriced
    sell order at home therefore cannot set the value of a stack that
    Jita sells for a fraction. The buy broker fee is left out: this is a
    value, not a purchase. A type whose volume is unknown is compared
    without freight."""
    ids = list(type_ids)
    if not ids:
        return {}
    from .production.config import PRODUCTION_CONFIG
    from .production.pricing import JITA_MARKET, _goonmetrics_prices
    manual = storage.load_manual_item_prices()
    home = _goonmetrics_prices(PRODUCTION_CONFIG.home_market, ids) if PRODUCTION_CONFIG.home_market else {}
    jita = _goonmetrics_prices(JITA_MARKET, ids)
    home_sell: dict[int, float] = {}
    jita_sell: dict[int, float] = {}
    for tid in ids:
        if tid in manual:
            continue
        home_quote = home.get(tid)
        jita_quote = jita.get(tid)
        if home_quote and home_quote.sell > 0:
            home_sell[tid] = home_quote.sell
        if jita_quote and jita_quote.sell > 0:
            jita_sell[tid] = jita_quote.sell
    # Freight only matters where Jita could win: no home quote, or a home
    # quote above Jita's. Volumes are looked up for those types only.
    need_volume = [
        tid for tid, sell in jita_sell.items()
        if tid not in home_sell or home_sell[tid] > sell
    ]
    volumes = _haul_volumes(need_volume)
    rate = float(PRODUCTION_CONFIG.haul_cost_per_m3 or 0.0)
    prices: dict[int, float] = {}
    for tid in ids:
        if tid in manual:
            prices[tid] = manual[tid]
            continue
        candidates = []
        if tid in home_sell:
            candidates.append(home_sell[tid])
        if tid in jita_sell:
            candidates.append(jita_sell[tid] + rate * (volumes.get(tid) or 0.0))
        if candidates:
            prices[tid] = min(candidates)
    return prices


def _haul_volumes(type_ids: list[int]) -> dict[int, float]:
    """Packaged m3 per type for freight, the buy list's volume rule
    (esi_client.resolve_effective_volume). One SDE read for all types;
    ships and modules without a cached packaged volume go through the
    shared bulk resolver, which caches what ESI returns."""
    if not type_ids:
        return {}
    from .esi_client import _MODULE_CATEGORY_ID, _SHIP_CATEGORY_ID, resolve_effective_volume_bulk
    rows = storage.sde_volumes_for_types(type_ids)
    out: dict[int, float] = {}
    to_resolve = []
    for type_id, volume, category_id, packaged in rows:
        if packaged is not None:
            out[type_id] = float(packaged)
        elif category_id in (_SHIP_CATEGORY_ID, _MODULE_CATEGORY_ID):
            to_resolve.append((type_id, volume, category_id))
        elif volume is not None:
            out[type_id] = float(volume)
    if to_resolve:
        resolved = resolve_effective_volume_bulk(to_resolve)
        out.update({tid: float(v) for tid, v in resolved.items() if v is not None})
    return out


def _manual_only_priced(type_ids: set[int]) -> dict[int, float]:
    """Manual overrides only, no Goonmetrics fallback - used for blueprint
    *copies* (see total_wealth's own docstring): a BPC has no separate
    market quote from its BPO, so pricing it against the BPO's Goonmetrics
    quote would systematically overstate Total Wealth for anyone holding
    many copies. Confirmed with the user: an unpriced BPC is excluded from
    the total, same as any other unpriced item, until a manual price is
    set for it specifically."""
    if not type_ids:
        return {}
    manual = storage.load_manual_item_prices()
    return {tid: manual[tid] for tid in type_ids if tid in manual}


_BPC_CACHE_TTL_SECONDS = 6 * 3600
_bpc_cache: dict[tuple, Optional[float]] = {}
_bpc_cache_at: dict[str, float] = {}
_bpc_lock = threading.Lock()


def _bpc_run_values(type_ids: set[int]) -> dict[int, float]:
    """Value per blueprint-copy run when no manual price is set.

    Invented blueprints (Tech II, Tech III): invention cost per run - the
    cheapest relic grade and decryptor, expected attempt cost (datacores,
    decryptor, relic, job fee) over success chance and output runs -
    production/invention's own estimate, with no build-side ME credit.
    Datacores and decryptors are priced from the same Goonmetrics quotes as
    Total Wealth through the buy-list rule.

    Everything else whose original is on the market (Tech I): the copy job
    fee per run (`invention.copy_cost_per_run`, confirmed with the user
    2026-11-08: a copy is worth what copying it costs, never its
    original's quote). A faction/officer copy, a type with an unpriced
    input, or no fee rates leave the copy unpriced.

    Cached per tenant for six hours behind one lock (a cold run took 15 s
    on the test server for ~450 types): a few hundred types
    each compare every decryptor, and Total Wealth is read several times
    per page load. Tenant-keyed because skills, structure and fees are
    tenant settings."""
    values, _complete = bpc_run_values_with_status(type_ids)
    return {tid: value for tid, value in values.items() if value is not None}


def bpc_run_values_with_status(type_ids: set[int]) -> tuple[dict[int, Optional[float]], bool]:
    """`_bpc_run_values` plus whether every value came from a complete
    computation: ({type_id: value or None}, complete). `complete` is False
    when this call computed something during a quote or fee-rate outage;
    a caller that freezes the values (the realized-profit ledger) must then
    store nothing. A None value under `complete` means the copy has no
    per-run value (faction/officer copy, unpriced input)."""
    if not type_ids:
        return {}, True
    tenant = str(storage.get_current_tenant())
    with _bpc_lock:
        now = time.time()
        if now - _bpc_cache_at.get(tenant, 0.0) > _BPC_CACHE_TTL_SECONDS:
            for key in [key for key in _bpc_cache if key[0] == tenant]:
                del _bpc_cache[key]
            _bpc_cache_at[tenant] = now
        missing = [tid for tid in type_ids if (tenant, tid) not in _bpc_cache]
        cached = {tid: _bpc_cache.get((tenant, tid)) for tid in type_ids if (tenant, tid) in _bpc_cache}
        if not missing:
            return cached, True
        computed, cacheable = _compute_bpc_run_values(missing)
        if cacheable:
            for tid, value in computed.items():
                _bpc_cache[(tenant, tid)] = value
        # Always return cached values plus this call's computed ones. Only
        # the write above depends on cacheable - otherwise a partial outage
        # would drop already-known BPC values from Total Wealth.
        out = dict(cached)
        for tid in missing:
            out[tid] = computed.get(tid)
        return out, bool(cacheable)


def bpc_run_value_source(type_id: int) -> str:
    """How `_compute_bpc_run_values` values a copy of this blueprint:
    "invention" for an invented blueprint, else "copy"."""
    if storage.find_invention_recipe_candidates_by_product_type_id(int(type_id)):
        return "invention"
    return "copy"


def _original_on_market(type_id: int) -> bool:
    """A blueprint whose original has an SDE market group (NPC-sold Tech I
    originals; faction, officer and Tech II originals have none)."""
    row = storage.get_sde_type(int(type_id))
    return bool(row and row[5] is not None)


def _compute_bpc_run_values(type_ids: list[int]) -> tuple[dict[int, Optional[float]], bool]:
    from .production import invention
    from .production.constants import ACTIVITY_COPYING
    from .production.config import PRODUCTION_CONFIG
    from .production.pricing import JITA_MARKET, _goonmetrics_prices

    out: dict[int, Optional[float]] = {tid: None for tid in type_ids}
    inventable = [
        tid for tid in type_ids
        if storage.find_invention_recipe_candidates_by_product_type_id(tid)
    ]
    # Not inventable: a copy is worth its copy job, but only where the
    # original is on the market (Tech I, NPC-sold). A faction or officer
    # original cannot be had, so its copy keeps needing a manual price.
    copyable = [
        tid for tid in type_ids
        if tid not in inventable and _original_on_market(tid)
        and storage.get_blueprint_time(tid, ACTIVITY_COPYING) is not None
    ]
    if not inventable and not copyable:
        return out, True
    cfg = PRODUCTION_CONFIG
    rates = invention.fee_rates(cfg)
    for tid in copyable:
        out[tid] = invention.copy_cost_per_run(tid, rates)
    if not inventable:
        return out, rates is not None
    inputs: set[int] = set()
    for tid in inventable:
        for candidate in storage.find_invention_recipe_candidates_by_product_type_id(tid):
            recipe = storage.get_invention_recipe(candidate, tid)
            if recipe:
                inputs.update(int(material_id) for material_id, _qty in recipe["datacores"])
            inputs.add(int(candidate))
    inputs.update(d.type_id for d in invention.DECRYPTORS.values() if d.type_id)
    ids = sorted(inputs)
    home = _goonmetrics_prices(cfg.home_market, ids) if cfg.home_market else {}
    jita = _goonmetrics_prices(JITA_MARKET, ids)
    cacheable = rates is not None and bool(home or jita)
    for tid in inventable:
        best = invention.best_recipe_and_decryptor(tid, home, jita, cfg, 0.0, rates=rates)
        if best is not None and best.expected_cost_per_run is not None:
            out[tid] = float(best.expected_cost_per_run)
    return out, cacheable


def _blueprint_effective_quantity(quantity: int) -> int:
    """ESI's `quantity` field on a blueprint item is usually a sentinel
    (-1 original / -2 copy), not a real stack size - same interpretation
    production/actions.py's do_list_owned_blueprints already applies to
    this exact field. Using the raw value directly (confirmed real bug in
    review) prices every owned BPO at *minus* one unit and every BPC at
    *minus* two."""
    return quantity if quantity and quantity > 0 else 1


# The attention line names at most this many characters, then "... and N more".
_WALLET_SCOPE_NAMES_SHOWN = 5


def _characters_missing_wallet_scope(character_ids: set[int]) -> list[dict]:
    """`character_ids`: every character sharing *any* of assets/blueprints/
    wallet_balance with Portfolio (not just wallet_balance - confirmed real
    bug in review: a character who has never ticked wallet_balance at all
    would never be flagged under that narrower set, even though they are
    exactly the audience this banner exists to nudge). Flags whichever of
    them has no stored token carrying the wallet scope yet - real
    limitation stated in the UI, not hidden (see PORTFOLIO_REWORK_PLAN.md
    section 2): a character added only through Production ("producer"
    role) has no wallet scope at all until re-authorized via the
    Characters page."""
    if not character_ids:
        return []
    from .auth import TokenManager
    from .config import OAUTH_CONFIG
    has_scope: dict[int, bool] = {}
    names: dict[int, str] = {}
    for rec in TokenManager(OAUTH_CONFIG).list_records():
        if rec.character_id not in character_ids:
            continue
        if rec.character_name:
            names[rec.character_id] = rec.character_name
        if "esi-wallet.read_character_wallet.v1" in (rec.scopes or "").split():
            has_scope[rec.character_id] = True
        else:
            has_scope.setdefault(rec.character_id, False)
    flagged = [cid for cid in sorted(character_ids) if not has_scope.get(cid, False)]
    unnamed = [cid for cid in flagged if cid not in names]
    if unnamed:
        # Names an earlier sync already stored (installer names of synced
        # industry jobs); no ESI call.
        try:
            from .realized.db import stored_owner_names
            names.update(stored_owner_names(unnamed))
        except Exception:  # noqa: BLE001 - a name lookup must not fail the wealth view
            log.warning("portfolio: stored character names unavailable", exc_info=True)
    return [
        {"character_id": cid, "character_name": names.get(cid, f"Character {cid}")}
        for cid in flagged
    ]


_WEALTH_KINDS = ("assets", "blueprints", "wallet_balance", "market_orders", "contracts", "industry_jobs")
_EMPTY_SYNC = {
    "assets": None, "blueprints": None, "listed": None,
    "contracts": None, "wallet": None, "escrow": None, "in_production": None,
}
_EMPTY_WEALTH = {
    "total_wealth": None,
    "wealth_assets_value": None,
    "wealth_blueprints_value": None,
    "wealth_wallet_balance": None,
    "wealth_listed_value": None,
    "wealth_contract_value": None,
    "wealth_escrow": None,
    "wealth_in_production_value": None,
    "wealth_priced_items": 0,
    "wealth_unpriced_items": 0,
    "characters_missing_wallet_scope": [],
    "blueprint_copies_without_runs": [],
    "sync": dict(_EMPTY_SYNC),
    "top_positions": None,
}
_EMPTY_BREAKDOWN = {
    "total": None, "by_owner": [], "by_location": [], "by_category": [], "top": [],
    "unpriced": [], "unpriced_types": 0,
}


def _portfolio_shares() -> dict[str, tuple[list[int], list[int]]]:
    from .esi_data.access import shared_owner_ids
    return {
        kind: (
            shared_owner_ids(kind, "portfolio", "character"),
            shared_owner_ids(kind, "portfolio", "corporation"),
        )
        for kind in _WEALTH_KINDS
    }


def _any_shared(shares: dict) -> bool:
    return any(ids for pair in shares.values() for ids in pair)


def _owner_pairs(chars: list[int], corps: list[int]) -> list[tuple[str, int]]:
    return [("character", int(i)) for i in chars] + [("corporation", int(i)) for i in corps]


def _sync_times(shares: dict, escrow_known: bool) -> dict:
    """Per line, the oldest data state (ESI `Last-Modified`, see
    `esi_freshness.data_as_of`) among the owners sharing it: everything in
    the line is at least that new. Each owner has its own ESI cache window,
    so one freshly synced owner must not hide another one's old data. Not
    the fetch time, which a re-fetch inside ESI's cache window would move.
    Owners that never synced have no data state and are left out."""
    rows = storage.list_esi_freshness()
    kind_for = {
        "assets": "assets", "blueprints": "blueprints", "listed": "market_orders",
        "contracts": "contracts", "wallet": "wallet_balance", "escrow": "market_orders",
        "in_production": "industry_jobs",
    }
    out = {}
    for label, kind in kind_for.items():
        if label == "escrow" and not escrow_known:
            out[label] = None
            continue
        chars, corps = shares[kind]
        owners = set(_owner_pairs(chars, corps))
        times = [
            row[6] for row in rows
            if row[2] == kind and (row[0], int(row[1])) in owners and row[3] and row[6]
        ]
        out[label] = min(times) if times else None
    return out


def _collect_wealth(cfg: TradingConfig = TRADING_CONFIG):
    """Rows Total Wealth and the breakdown both price. None when nobody
    shares any Portfolio kind. Listed sells and outstanding contracts are
    their own rows, never folded into assets."""
    shares = _portfolio_shares()
    if not _any_shared(shares):
        return None
    asset_chars, asset_corps = shares["assets"]
    bp_chars, bp_corps = shares["blueprints"]
    wallet_chars, wallet_corps = shares["wallet_balance"]
    order_chars, order_corps = shares["market_orders"]
    contract_chars, contract_corps = shares["contracts"]
    job_chars, job_corps = shares["industry_jobs"]

    assets = storage.load_assets_grouped(asset_chars, asset_corps) if (asset_chars or asset_corps) else []
    blueprints = storage.load_blueprints_grouped(bp_chars, bp_corps) if (bp_chars or bp_corps) else []
    listed = storage.load_sell_orders_grouped(order_chars, order_corps) if (order_chars or order_corps) else []
    contract_rows = []
    if contract_chars or contract_corps:
        from .realized.db import outstanding_contract_lines
        contract_rows = outstanding_contract_lines(_owner_pairs(contract_chars, contract_corps))
    job_rows = []
    if job_chars or job_corps:
        from .realized.db import in_production_input_lines
        job_rows = in_production_input_lines(_owner_pairs(job_chars, job_corps))
    wallet_rows = (
        storage.wallet_balances_by_owner(wallet_chars, wallet_corps)
        if (wallet_chars or wallet_corps) else []
    )
    escrow_rows = []
    escrow_known = True
    if order_chars or order_corps:
        from .realized.db import open_buy_escrow_by_owner
        escrow_rows = open_buy_escrow_by_owner(_owner_pairs(order_chars, order_corps))
        escrow_known = escrow_rows is not None

    items = []
    for owner_type, owner_id, location_id, type_id, quantity, is_copy in assets:
        if is_copy:
            # A copy known only from the asset list (its owner shares assets
            # without blueprints): a copy, never its original's quote. Runs
            # are unknown, so only a manual price values it.
            items.append({
                "component": "blueprints", "owner_type": owner_type, "owner_id": owner_id,
                "location_id": location_id, "type_id": type_id, "quantity": quantity,
                "manual_only": True, "runs": 0, "runs_unknown": True,
            })
            continue
        items.append({
            "component": "assets", "owner_type": owner_type, "owner_id": owner_id,
            "location_id": location_id, "type_id": type_id, "quantity": quantity,
            "manual_only": False,
        })
    for owner_type, owner_id, location_id, type_id, quantity, runs in blueprints:
        items.append({
            "component": "blueprints", "owner_type": owner_type, "owner_id": owner_id,
            "location_id": location_id, "type_id": type_id,
            "quantity": _blueprint_effective_quantity(quantity),
            "manual_only": runs != -1,
            "runs": runs,
        })
    for owner_type, owner_id, location_id, type_id, quantity in listed:
        items.append({
            "component": "listed", "owner_type": owner_type, "owner_id": owner_id,
            "location_id": location_id, "type_id": type_id, "quantity": quantity,
            "manual_only": False,
        })
    for owner_type, owner_id, type_id, quantity in contract_rows:
        items.append({
            "component": "contracts", "owner_type": owner_type, "owner_id": owner_id,
            "location_id": None, "type_id": type_id, "quantity": quantity,
            "manual_only": False,
        })
    # Materials of running jobs: gone from the asset list, output not there
    # yet. Valued like assets, so a job start leaves the total flat and the
    # delivery adds only the margin. A consumed blueprint copy (one per
    # invention/copy run) is valued like a copy in the Blueprints line
    # (manual price, else invention or copy-job cost per run x runs), never
    # at its original's market quote.
    for owner_type, owner_id, location_id, type_id, quantity, is_blueprint in job_rows:
        item = {
            "component": "in_production", "owner_type": owner_type, "owner_id": owner_id,
            "location_id": location_id, "type_id": type_id, "quantity": quantity,
            "manual_only": is_blueprint,
        }
        if is_blueprint:
            item["quantity"], item["runs"] = 1, int(quantity)
        items.append(item)

    price_items(items)

    wallets = [
        {"owner_type": owner_type, "owner_id": owner_id, "amount": amount}
        for owner_type, owner_id, amount in wallet_rows
    ]
    return {
        "items": items,
        "wallets": wallets,
        "escrow": None if not escrow_known else [
            {"owner_type": owner_type, "owner_id": owner_id, "amount": amount}
            for owner_type, owner_id, amount in (escrow_rows or [])
        ],
        "shares": shares,
        "escrow_known": escrow_known,
        "structure_id": cfg.structure_id,
    }


def _copy_collected(collected: dict, cfg: TradingConfig) -> dict:
    """A private copy of cached rows: readers (assemble, the breakdown) must
    never be able to change what the next request reads. `structure_id`
    comes from the caller's config, so a Settings change shows at once."""
    import copy

    return {
        "items": [dict(item) for item in collected["items"]],
        "wallets": [dict(row) for row in collected["wallets"]],
        "escrow": None if collected["escrow"] is None else [dict(row) for row in collected["escrow"]],
        "shares": copy.deepcopy(collected["shares"]),
        "escrow_known": collected["escrow_known"],
        "structure_id": cfg.structure_id,
    }


def _collect_wealth_cached(cfg: TradingConfig = TRADING_CONFIG):
    """`_collect_wealth`, shared for 120 s per tenant by the three read routes
    (`wealth_cache`). Inside `wealth_cache.bypassed()` (the snapshot write
    path) it computes anew and neither reads nor fills the cache. Nothing is
    stored while the quote feed is down, so a Goonmetrics outage cannot
    outlive itself by two minutes. Freshness and wallet-scope lines are not
    part of the cached rows; callers read them live."""
    collected = wealth_cache.get_or_compute(lambda: _collect_wealth(cfg), _quotes_available)
    return None if collected is None else _copy_collected(collected, cfg)


def price_items(items: list[dict]) -> list[dict]:
    """Sets `price` (per unit, None = unpriced) on every item, in place.

    The one valuation rule for owned items, shared by Total Wealth and the
    Asset Manager (docs/ASSET_MANAGER_PLAN.md D3 / R-3). Each item carries
    `type_id`, `manual_only` (a blueprint copy: only a manual price or its
    invention cost counts) and, for copies, `runs`. Market items use
    `_priced`; copies without a manual price are valued at their invention
    cost per run x remaining runs, copies of a BPO stay unpriced, and so
    does a copy with unknown runs (`runs` 0) without a manual price."""
    market_ids = {item["type_id"] for item in items if not item["manual_only"]}
    manual_ids = {item["type_id"] for item in items if item["manual_only"]}
    prices = _priced(market_ids)
    manuals = _manual_only_priced(manual_ids)
    per_run = _bpc_run_values(manual_ids - set(manuals))
    for item in items:
        book = manuals if item["manual_only"] else prices
        item["price"] = book.get(item["type_id"])
        # A copy without a manual price: what re-inventing its remaining
        # runs would cost. Copies of a BPO (no invention recipe) stay unpriced.
        if item["price"] is None and item["manual_only"] and (item.get("runs") or 0) > 0:
            value = per_run.get(item["type_id"])
            if value is not None:
                item["price"] = value * item["runs"]
    return items


def _copies_without_runs(items: list[dict]) -> list[dict]:
    """Per owner, the unpriced blueprint copies known only from the asset
    list (blueprints not shared): {owner_type, owner_id, copies}, most
    copies first. Sharing Blueprints for that owner values them by runs."""
    counts: dict[tuple[str, int], float] = {}
    for item in items:
        if item.get("runs_unknown") and item.get("price") is None:
            key = (item["owner_type"], int(item["owner_id"]))
            counts[key] = counts.get(key, 0.0) + float(item["quantity"] or 0)
    return [
        {"owner_type": owner_type, "owner_id": owner_id, "copies": int(copies)}
        for (owner_type, owner_id), copies in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    ]


def _wealth_from(collected: dict) -> dict:
    built = assemble(
        collected["items"], collected["wallets"], collected["escrow"],
        structure_id=collected["structure_id"],
    )
    parts = built["components"]
    shared_characters = set()
    for kind in ("assets", "blueprints", "wallet_balance"):
        shared_characters.update(collected["shares"][kind][0])
    return {
        "total_wealth": built["total"],
        "wealth_assets_value": parts["assets"],
        "wealth_blueprints_value": parts["blueprints"],
        "wealth_wallet_balance": parts["wallet"],
        "wealth_listed_value": parts["listed"],
        "wealth_contract_value": parts["contracts"],
        "wealth_escrow": parts["escrow"],
        "wealth_in_production_value": parts["in_production"],
        "wealth_priced_items": built["priced_items"],
        "wealth_unpriced_items": built["unpriced_items"],
        "characters_missing_wallet_scope": _characters_missing_wallet_scope(shared_characters),
        "blueprint_copies_without_runs": _copies_without_runs(collected["items"]),
        "sync": _sync_times(collected["shares"], collected["escrow_known"]),
        "top_positions": top_types(collected["items"]),
        "_built": built,
    }


def total_wealth(cfg: TradingConfig = TRADING_CONFIG) -> dict:
    """Assets + blueprints + wallet balances across every owner sharing
    with "portfolio" specifically - sharing the same data with another
    tool does not expose it here (PORTFOLIO_REWORK_PLAN.md section 4).

    total_wealth and each component stay None (not 0.0) until any owner
    shares anything with "portfolio" at all - a real gap ("nobody has
    opted in yet"), not "everything they own is worthless" (confirmed
    real bug in review: the original version returned 0.0 here, which the
    History chart then drew as an indistinguishable flat zero line).

    Listed sell orders and outstanding contract items are added on top of
    assets. ESI does not list those in the asset endpoint, so the same
    type in both piles is not subtracted. Buy-order escrow is None until
    a sync stores it, and that None is not added into the total. A kind
    that is not shared is 0 (known empty), not None.

    Blueprint pricing caveat, stated in the UI, not silently approximated
    away: a blueprint's ME/TE materially changes what it would actually
    sell for, but Goonmetrics has one quote per type_id, not per ME/TE
    level - every BPO is valued at the same market quote regardless of its
    own research level. The manual-price override exists partly to let a
    user correct an individual high-value BPO.

    A BPC (runs != -1) is deliberately priced *only* against
    manual_item_prices, never against a BPO's Goonmetrics quote - a copy
    has no separate market quote of its own, and pricing it against the
    original's would systematically overstate Total Wealth for a
    character holding many copies (confirmed with the user: an unpriced
    BPC is excluded from the total, exactly like any other unpriced item,
    until a manual price is set for it specifically - see
    _manual_only_priced).

    Sharing scope note: an owner who shares assets but not blueprints has
    no blueprint rows, so the asset list still holds its blueprints. Its
    originals stay assets at their market quote. Its copies (the asset's
    `is_blueprint_copy`) become Blueprints-line copies with unknown runs:
    a manual price values them, otherwise they are unpriced, and the
    attention list asks for the Blueprints share
    (`blueprint_copies_without_runs`). Pricing them as assets once put a
    corp's thousands of copies at their originals' quotes.

    The priced rows are shared for 120 s per tenant (`_collect_wealth_cached`).
    Every path that writes the result anywhere must call this inside
    `wealth_cache.bypassed()`."""
    from .production.config import PRODUCTION_CONFIG
    # The freight rate _priced adds to Jita quotes, so the page can state
    # the pricing rule with the number actually used.
    freight = float(PRODUCTION_CONFIG.haul_cost_per_m3 or 0.0)
    collected = _collect_wealth_cached(cfg)
    if collected is None:
        return {**_EMPTY_WEALTH, "sync": dict(_EMPTY_SYNC), "freight_per_m3": freight}
    result = _wealth_from(collected)
    result.pop("_built", None)
    result["freight_per_m3"] = freight
    return result


def do_get_portfolio_breakdown(cfg: TradingConfig = TRADING_CONFIG) -> dict:
    """Owner, location, category and top-20 shares of Total Wealth.

    The same rows as total_wealth(), so the three full breakdowns sum to
    that total. Top 20 is a slice. Unpriced rows are listed and excluded
    from the sums. Names are resolved here; the pure totals do not need them.
    """
    collected = _collect_wealth_cached(cfg)
    if collected is None:
        return dict(_EMPTY_BREAKDOWN)
    from .realized.names import owner_names
    items = collected["items"]
    wallets = collected["wallets"]
    escrow = collected["escrow"] or []
    owner_ids = {int(item["owner_id"]) for item in items}
    owner_ids.update(int(row["owner_id"]) for row in wallets)
    owner_ids.update(int(row["owner_id"]) for row in escrow)
    location_ids = [item["location_id"] for item in items if item.get("location_id") is not None]
    type_ids = {int(item["type_id"]) for item in items}
    built = assemble(
        items, wallets, collected["escrow"],
        structure_id=collected["structure_id"],
        owner_names=owner_names(owner_ids),
        location_names=storage.get_location_names(location_ids),
        category_names=storage.sde_categories_for_types(type_ids),
        type_names=storage.sde_type_names(type_ids),
    )
    return {
        "total": built["total"],
        "by_owner": built["by_owner"],
        "by_location": built["by_location"],
        "by_category": built["by_category"],
        "top": built["top"],
        "unpriced": built["unpriced"],
        "unpriced_types": built["unpriced_types"],
    }


def do_get_portfolio_capital(cfg: TradingConfig = TRADING_CONFIG) -> dict:
    """Cost and market value of capital in the realized-profit ledger.

    Owners are the union of realized-tool shares, not the Portfolio share.
    Prices are the same manual / home sell / Jita sell function as Total Wealth.
    """
    from .portfolio_capital import needs_rebuild, report
    from .realized.access import owner_scope_hash, shared_item_exchange_owners, shared_owners
    from .realized import db as ledger_db

    # Same check as the realized reports: layers built from other owners
    # than the ones shared now must not be shown (D11).
    run = ledger_db.latest_ledger_run()
    if run is None:
        return needs_rebuild("Recompute realized profit to build capital from the archive.")
    if run[4] is None or run[4] != owner_scope_hash():
        return needs_rebuild("Sharing changed since the last recompute. Recompute realized profit to update.")

    order_owners = shared_owners("market_orders")
    contract_owners = shared_item_exchange_owners()
    layers = [
        {
            "type_id": row[0], "unit": row[1], "quantity": row[2], "unit_cost": row[3], "origin": row[4],
            "assumed_me": row[5], "assumed_decryptor": row[6], "estimated_origin": row[7],
            "price_missing": row[8],
        }
        for row in ledger_db.list_remaining_layers()
    ]
    listed = [
        {"type_id": type_id, "quantity": quantity, "order_price": price}
        for type_id, quantity, price in ledger_db.open_sell_order_lines(order_owners)
    ]
    contracts = [
        {"contract_id": contract_id, "type_id": type_id, "quantity": quantity, "contract_price": price}
        for contract_id, type_id, quantity, price in ledger_db.outstanding_priced_contract_items(contract_owners)
    ]
    escrow_rows = ledger_db.open_buy_escrow_by_owner(order_owners)
    escrow = None if escrow_rows is None else sum(amount for _ot, _oid, amount in escrow_rows)
    # Copy runs are valued per run like Total Wealth's copies, never at the
    # original's quote; a manual price is per copy, so it does not apply.
    run_type_ids = {int(layer["type_id"]) for layer in layers if layer["unit"] == "bpc_run"}
    type_ids = {int(layer["type_id"]) for layer in layers if layer["unit"] != "bpc_run"}
    type_ids.update(int(row["type_id"]) for row in listed)
    type_ids.update(int(row["type_id"]) for row in contracts)
    prices = _priced(type_ids)
    run_prices = _bpc_run_values(run_type_ids)
    count, cost = ledger_db.running_job_cost()
    in_production = {"count": int(count or 0), "cost": float(cost or 0)}
    result = report(layers, listed, contracts, escrow, prices, in_production, bpc_run_prices=run_prices)
    # Goods held before this moment are the opening stock (reason "opening").
    return {**result, "cutover_t0": run[2]}


def take_portfolio_snapshot(cfg: TradingConfig = TRADING_CONFIG) -> dict:
    """Computes portfolio_overview() + total_wealth() and upserts today's
    row into portfolio_snapshots - idempotent, safe to call more than once
    on the same day (see storage.upsert_portfolio_snapshot). The two
    triggers (scheduler job + lazy fallback on page load) both call this
    same function, never portfolio_overview()/total_wealth() directly, so
    there is one write path, not two implementations that could drift.

    wealth_blueprints_value, the priced/unpriced counts, the wallet-scope
    list and sync times are not snapshot columns. wealth_listed_value,
    wealth_contract_value and wealth_escrow are. Escrow stays NULL until
    a sync stores it. Only the declared snapshot columns are persisted.

    Raises MarketQuotesUnavailable before any computation when Jita or the
    home market is down (a home-market HTTP 4xx does not count: that is a
    wrong slug, see _quotes_available) — a downed quote feed would otherwise
    write a near-empty wealth row that the calendar
    date check then keeps all day.
    """
    if not _quotes_available():
        raise MarketQuotesUnavailable("market quotes unavailable; refusing portfolio snapshot")
    overview = portfolio_overview(cfg)
    with wealth_cache.bypassed():
        wealth = total_wealth(cfg)
    storage.upsert_portfolio_snapshot(timeutil.utc_today(), {**overview, **wealth})
    return {**overview, **wealth}


def do_get_portfolio_overview(cfg: TradingConfig = TRADING_CONFIG) -> dict:
    """`GET /api/portfolio/overview`'s own action - a real decision (has a
    snapshot been taken today yet?), not a bare passthrough, so it lives
    here rather than directly in the router. Takes today's snapshot lazily
    on the first overview read of the day - the fallback path for when the
    scheduler is disabled (the default), so history still fills in one row
    per day purely from normal page usage. Every later read that same day
    is the cheap, plain live read - take_portfolio_snapshot() is never
    called more than once per day from here.

    If quotes are down, fall back to a live portfolio_overview so the page
    stays 200; a later call the same day can still write the snapshot.
    """
    if storage.latest_portfolio_snapshot_date() != timeutil.utc_today():
        try:
            overview = take_portfolio_snapshot(cfg)
        except MarketQuotesUnavailable:
            overview = portfolio_overview(cfg)
    else:
        overview = portfolio_overview(cfg)
    return {**overview, "wealth_change": wealth_change()}


def do_get_wealth_change(cfg: TradingConfig = TRADING_CONFIG) -> dict:
    """`GET /api/portfolio/wealth-change`: Total Wealth's 1/7/30-day change
    for the page header. Takes today's snapshot lazily like
    do_get_portfolio_overview (same one write path), so the page keeps
    filling history without reading the overview. Every later read that
    day is only a snapshot-table read - the overview's Production stock
    value took ~10 s on production and the page no longer shows it.

    If quotes are down, return wealth_change() without writing a snapshot
    so the page stays 200.
    """
    if storage.latest_portfolio_snapshot_date() != timeutil.utc_today():
        try:
            take_portfolio_snapshot(cfg)
        except MarketQuotesUnavailable:
            pass
    return wealth_change()


def do_get_portfolio_history(days: Optional[int] = None) -> list[dict]:
    """`GET /api/portfolio/history`'s own action. `days=None` returns every
    snapshot this tenant has ever taken (unbounded retention); otherwise
    only the last `days` days, inclusive of today. `days=0` (or negative)
    is clamped to 1 - the formula below computes a `since` date one day in
    the *future* for a non-positive `days`, which filtered out every row
    including today's (confirmed real bug in review), rather than a
    reasonable "just today" reading."""
    since = timeutil.utc_today() - timedelta(days=max(days, 1) - 1) if days is not None else None
    rows = storage.load_portfolio_snapshots(since=since)
    columns = ("snapshot_date",) + storage.PORTFOLIO_SNAPSHOT_COLUMNS
    return [dict(zip(columns, row)) for row in rows]


def do_list_manual_item_prices() -> dict:
    """Manual prices used only by Total Wealth when Goonmetrics has no
    quote for an owned item type (PORTFOLIO_REWORK_PLAN.md section 7) -
    Production's/Trading's own pricing chains are untouched, this table is
    Portfolio's own."""
    rows = [
        {"type_id": type_id, "type_name": type_name, "price": price, "updated_at": updated_at}
        for type_id, type_name, price, updated_at in storage.list_manual_item_prices()
    ]
    return {"rows": rows}


def do_set_manual_item_price(item_name: str, price: float) -> dict:
    """Resolves `item_name` (exact match, same lookup Production's manual
    override actions use) to a type_id and registers/updates its manual
    price."""
    if price < 0:
        raise ActionError("Price must not be negative.")
    matches = storage.search_sde_types(item_name, limit=2)
    exact = [m for m in matches if m[1].lower() == item_name.strip().lower()]
    if not exact:
        if not matches:
            raise ActionError(f"No type found for '{item_name}'. Refresh SDE first?")
        raise ActionError(f"No exact match for '{item_name}'. Did you mean: {matches[0][1]}?")
    type_id, resolved_name = exact[0]
    storage.upsert_manual_item_price(type_id, resolved_name, price)
    wealth_cache.invalidate_current_tenant()
    return {"type_id": type_id, "type_name": resolved_name, "price": price}


def do_remove_manual_item_price(type_id: int) -> dict:
    storage.delete_manual_item_price(type_id)
    wealth_cache.invalidate_current_tenant()
    return {"removed": type_id}
