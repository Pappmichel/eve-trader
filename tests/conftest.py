"""Project-wide pytest fixtures. Registers tests/pg_helpers.py's `tenant_pair`
fixture project-wide - it's pure in-memory `uuid.uuid4()`, zero I/O, so
sharing it here costs nothing even for the ~300+ non-Postgres tests that
never use it.

Deliberately does NOT also register `_apply_phase1_schema` here (it did,
briefly, in an earlier version of this session's work) - that fixture opens
a real network connection to check Postgres reachability, and a
conftest.py-registered session-autouse fixture runs for *every* `pytest`
invocation under tests/, not just the Postgres-specific ones. Confirmed
live: with the local dev Postgres stopped, that cost even a single-file,
Postgres-unrelated run (`pytest tests/test_shortlist.py`) an extra ~4-5s of
pure connection-timeout overhead it has no reason to pay. Each Postgres
test module (test_pg_tenant_isolation.py etc.) now imports
`_apply_phase1_schema` itself instead, so the cost is scoped to exactly the
runs that need it - see tests/pg_helpers.py for the fixture itself.
"""
from __future__ import annotations

import os

# The app has no built-in database credentials. Tests get a local-dev DSN
# before anything imports eve_trader (storage reads it at import time); an
# EVE_TRADER_PG_DSN already in the environment wins. tests/pg_helpers.py sets
# the app role's password to match whichever DSN is in effect.
os.environ.setdefault(
    "EVE_TRADER_PG_DSN",
    "host=localhost port=5432 dbname=eve_trader user=eve_trader_app password=app_devpassword",
)

# Fixed key for the stored-token encryption (never a real key).
os.environ.setdefault("TOKEN_ENCRYPTION_KEY", "dGVzdC10b2tlbi1rZXktMDAwMDAwMDAwMDAwMDAwMDA=")

import pytest

from eve_trader.config import ACCESS_CONFIG, OAUTH_CONFIG
from eve_trader.esi_client import ESIClient

from .pg_helpers import tenant_pair  # noqa: F401


@pytest.fixture(autouse=True)
def _access_gate_test_mode(request, monkeypatch):
    """P5-06: gate posture is explicit per test, not a hidden global bypass.

    Default (no marker, or `@pytest.mark.gate_off`): gate disabled, matching
    the historical trusted-operator path most business-logic router tests
    assume.

    `@pytest.mark.gate_enforced`: production posture. Security/integration
    modules that must fail if middleware stops enforcing the gate use this
    marker so they cannot accidentally run with the default off switch.
    """
    if request.node.get_closest_marker("gate_off"):
        monkeypatch.setattr(ACCESS_CONFIG, "access_gate_enabled", False)
        return
    if request.node.get_closest_marker("gate_enforced"):
        monkeypatch.setattr(ACCESS_CONFIG, "access_gate_enabled", True)
        if not OAUTH_CONFIG.session_secret_key:
            monkeypatch.setattr(OAUTH_CONFIG, "session_secret_key", "test-secret-key")
        return
    monkeypatch.setattr(ACCESS_CONFIG, "access_gate_enabled", False)


@pytest.fixture(autouse=True)
def _reset_token_key_cache():
    from eve_trader import token_crypto
    token_crypto.reset_key_cache()
    yield
    token_crypto.reset_key_cache()


@pytest.fixture(autouse=True)
def _no_real_http(monkeypatch):
    """Fails any test that sends a real HTTP request through `requests`
    (ESI, Goonmetrics, the SDE download, Discord). An unmocked ESI call used
    to pass silently after ESIClient's retry backoff (about 4.5 s per test),
    or reach the live API when the machine was online. The request raises
    a RuntimeError (not a RequestException, so no retry loop runs) and the
    test fails at teardown even when the code under test swallows it.
    FastAPI's TestClient uses httpx and is not affected."""
    import requests.adapters

    attempts: list[str] = []

    def _blocked(self, request, *args, **kwargs):
        attempts.append(f"{request.method} {request.url}")
        raise RuntimeError(f"real HTTP request in a test: {request.method} {request.url}")

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", _blocked)
    yield
    if attempts:
        pytest.fail("test sent real HTTP requests (mock them): " + "; ".join(attempts[:3]))


@pytest.fixture(autouse=True)
def _mineral_mip_in_process(monkeypatch):
    """A worker process per solve (mineral_supply_lp) would make the
    brute-force optimizer tests take minutes. test_mineral_supply_lp.py puts
    the real worker back for its own tests."""
    from eve_trader import mineral_supply_lp as supply
    def in_process(kwargs):
        result = supply.linprog(**kwargs)
        return None if result.x is None else (result.x, int(result.status))
    monkeypatch.setattr(supply, "_run_mip", in_process)


@pytest.fixture(autouse=True)
def _reset_goonmetrics_region_coverage():
    """goonmetrics_client remembers per process which regions Goonmetrics
    tracks; a probe answered by one test's mocked session must not decide
    another test's source."""
    from eve_trader.goonmetrics_client import clear_region_coverage_cache
    clear_region_coverage_cache()
    yield
    clear_region_coverage_cache()


@pytest.fixture(autouse=True)
def _no_live_invention_fee_rates(request, monkeypatch):
    """invention.estimate reads live ESI adjusted prices and cost indices for
    its job fees unless a caller passes `rates`. Tests never reach ESI:
    fees are left out unless a test passes its own FeeRates. Opt out with
    `@pytest.mark.live_fee_rates` when the test is specifically covering
    fee_rates itself (with ESIClient mocked)."""
    if request.node.get_closest_marker("live_fee_rates"):
        return
    from eve_trader.production import invention
    monkeypatch.setattr(invention, "fee_rates", lambda cfg=None: None)


@pytest.fixture(autouse=True)
def _reset_wealth_cache():
    """wealth_cache keeps Total Wealth's priced rows per tenant for 120 s;
    one test's monkeypatched result must not be served to the next."""
    from eve_trader import wealth_cache
    wealth_cache.clear()
    yield
    wealth_cache.clear()


@pytest.fixture(autouse=True)
def _reset_live_jita_prices():
    """jita_price_cache remembers live-read quotes for an hour; one test's
    mocked quote must not answer the next test's lookup."""
    from eve_trader.production import jita_price_cache
    jita_price_cache.clear_live_prices()
    yield
    jita_price_cache.clear_live_prices()


@pytest.fixture(autouse=True)
def _reset_reaction_solution_cache():
    """reaction_capacity shares solutions by input content; a test that
    patches the solver must not get an earlier test's plan back."""
    from eve_trader.production import reaction_capacity
    reaction_capacity.clear_solution_cache()
    yield
    reaction_capacity.clear_solution_cache()


@pytest.fixture(autouse=True)
def _reset_shortlist_trends_cache():
    """actions.do_shortlist_trends caches per tenant; tests that monkeypatch
    storage must not get an earlier test's result back."""
    from eve_trader import actions
    actions.clear_shortlist_trends_cache()
    yield
    actions.clear_shortlist_trends_cache()


@pytest.fixture(autouse=True)
def _reset_character_public_info_cache():
    """ESIClient.character_public_info's cache (docs/ESI_ACCESS_PLAN.md
    Known gap 2) is class-wide and keyed only by character_id, unscoped by
    tenant or test - many test files reuse the same small set of numeric
    character ids (1001/1002/...) with *different* monkeypatched
    corporation_ids, so a stale cross-test hit here would be a real,
    silent-failure-shaped bug, not just a performance nit. Unlike the SDE-
    lookup caches' own reverted blanket-clear fixture (see the note just
    below), clearing this one costs nothing for the ~vast majority of
    tests that never call character_public_info at all - it's a plain
    dict.clear() under a lock, no I/O, not a forced real connection."""
    ESIClient.clear_character_public_info_cache()
    ESIClient.clear_corporation_public_info_cache()
    ESIClient.clear_live_character_caches()
    yield
    ESIClient.clear_character_public_info_cache()
    ESIClient.clear_corporation_public_info_cache()

# Note on storage.py's @lru_cache'd SDE-lookup functions (get_sde_type,
# get_system_security, ...): before the multi-tenant cutover, `db_path` was
# part of every one of those signatures, so each test's own fresh SQLite
# file gave every test an isolated cache-key space for free. Postgres has
# no per-test file to piggyback on, so these caches are now genuinely
# global for the whole `pytest` process - a blanket "clear all of them
# before every test" fixture was tried here and reverted: it forced *every*
# test that transitively reaches a cached lookup (e.g. any
# production/engine.py cost calculation, via
# _security_multiplier_for -> get_system_security) through a real,
# uncached Postgres connection, even tests that fully monkeypatch
# storage.* and previously never touched a real connection at all -
# confirmed live, this alone turned ~18 previously Postgres-independent
# tests in test_production_engine.py into ones requiring it. The actual
# staleness risk this was meant to guard against is narrow in practice:
# replace_sde_data() (the one function tests use to seed fresh SDE data)
# already calls .cache_clear() on all of them itself, and the SDE-seeding
# tests that bypass it (test_storage_sde_queries.py) use non-overlapping
# type_ids per test. If a genuinely stale-cache test failure shows up later,
# fix it at the call site (explicit .cache_clear() in that test's own
# setup) rather than reintroducing a blanket fixture.
