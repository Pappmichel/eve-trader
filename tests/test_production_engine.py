import pytest

import math
from pathlib import Path

from eve_trader import storage
from eve_trader.config import TRADING_CONFIG
from eve_trader.storage import save_latest_buy_list as _save_latest_buy_list_impl
from eve_trader.goonmetrics_client import CurrentPrice
from eve_trader.production import engine
from eve_trader.production.config import ProductionConfig
from eve_trader.production.constants import (
    ANCIENT_RELIC_CATEGORY_ID, SCC_SURCHARGE_RATE, ACTIVITY_MODS, ACTIVITY_MANUFACTURING, ACTIVITY_REACTION,
    rig_security_multiplier,
)
from eve_trader.production.engine import (
    _activity_mods, _material_qty, _skill_time_mult, _structural_material_closure, _tech_ii_mods, _total_missing,
    classify_activity, compare_alchemy_profitability, find_alchemy_alternative,
)
from eve_trader.production.models import AlchemyComparison, AssetPlanJob, CharacterSlotRow, InventionResult

from . import pg_helpers
from .pg_helpers import _apply_phase1_schema, tenant, tenant_pair  # noqa: F401

# Only the plan_asset_optimized/plan_production tests below need `tenant` +
# postgres_required() - everything else in this file monkeypatches
# storage.* entirely, but those two are wrapped in
# @storage.with_batch_session(), which unconditionally checks out a real
# pooled connection (to run `SELECT set_config(...)`) even when every
# individual storage read/write inside is mocked - confirmed live, those
# tests still raised "no current tenant set" without this. No module-level
# pytestmark here (most tests in this file genuinely don't need Postgres) -
# each of the affected tests gets its own
# @pg_helpers.postgres_required() decorator instead.
psycopg = pytest.importorskip("psycopg")


@pytest.fixture(autouse=True)
def _noop_save_latest_buy_list(monkeypatch):
    # plan_production now persists its buy_list; most tests here never apply
    # production_buy_list_schema.sql. The dedicated persist spy below
    # re-monkeypatches this. plan_special_order / plan_asset_optimized must
    # not write that table, so a no-op here also keeps those calls honest
    # if someone wires them up by accident (they simply wouldn't be called).
    monkeypatch.setattr(storage, "save_latest_buy_list", lambda rows: None)


@pytest.fixture(autouse=True)
def _zero_trading_broker_fee(monkeypatch):
    # T3-04 (2026-09-26): ProductionConfig's own former jita_buy_broker_fee
    # field is gone - production/pricing.py's buy_price/_candidate_prices
    # now read TRADING_CONFIG.jita_buy_broker_fee directly (the single
    # source of truth after the merge). Zeroed here (this file's tests
    # previously passed ProductionConfig(...) to
    # get the same clean-arithmetic effect) so this doesn't need repeating
    # per test; a test that specifically wants a real fee value overrides
    # this locally.
    monkeypatch.setattr(TRADING_CONFIG, "jita_buy_broker_fee", 0.0)


@pytest.fixture(autouse=True)
def _reset_discover_cache():
    # discover_build_candidates now caches its own results (see engine.py's
    # _discover_cache) - without this, whichever test in this file runs
    # first would "win" and every later discover_build_candidates call in
    # the same test session would silently reuse its (monkeypatched, test-
    # specific) results instead of exercising its own setup.
    engine.invalidate_discover_cache()
    yield
    engine.invalidate_discover_cache()


@pytest.fixture(autouse=True)
def _stub_shared_production_owner_ids(monkeypatch):
    # Known gap 3 (docs/ESI_ACCESS_PLAN.md): engine.py's storage readers now
    # resolve sharing via shared_production_owner_ids (storage.connect(),
    # real Postgres) before calling storage.esi_stock_at_location/
    # sell_order_qty_*/get_owned_bpo_best_me_te/available_blueprint_copies/
    # has_bpo_at_location/esi_incoming_industry_qty. Almost every test in this
    # file monkeypatches those storage.* functions directly and has no
    # tenant/Postgres context at all - stub the resolver to (None, None)
    # ("unfiltered", the same
    # default every storage.* function itself falls back to) so it never
    # touches storage.connect(). A test that specifically wants to exercise
    # the sharing filter overrides this fixture's monkeypatch itself.
    monkeypatch.setattr(engine, "shared_production_owner_ids", lambda data_kind: (None, None))


@pytest.fixture(autouse=True)
def _default_manual_stock_at_location(monkeypatch):
    # docs/MANUAL_TRACKING_PLAN.md phase 3: _stock_at_location now also
    # calls storage.manual_stock_at_location whenever location_id is not
    # None - almost every test in this file monkeypatches storage.
    # esi_stock_at_location directly and has no tenant/Postgres context at
    # all, so default this to "no manual stock" the same way
    # _stub_shared_production_owner_ids above defaults the sharing
    # resolver. A test that specifically wants manual stock at a location
    # overrides this fixture's monkeypatch itself.
    monkeypatch.setattr(storage, "manual_stock_at_location", lambda type_id, location_id: 0.0)


@pytest.fixture(autouse=True)
def _logistics_bulk_stock_from_single_stubs(request, monkeypatch):
    # logistics_status/distribution_recommendations read stock through
    # engine._stock_lookup (bulk storage readers). Their tests below stub the
    # single-id storage.esi_stock_at_location/manual_stock_at_location with a
    # per-location fake; this adapter serves the bulk readers from those same
    # stubs (looked up at call time), so the fakes and expected values stay as
    # they were. Only these tests: others call the real single-id reader,
    # which itself goes through the bulk one.
    name = request.node.name
    if "logistics_status" not in name and "distribution_recommendations" not in name:
        return

    def bulk(type_ids, location_id, **kwargs):
        return {t: storage.esi_stock_at_location(t, location_id, **kwargs) for t in dict.fromkeys(type_ids)}

    def manual_bulk(type_ids, location_id):
        return {t: storage.manual_stock_at_location(t, location_id) for t in dict.fromkeys(type_ids)}

    monkeypatch.setattr(storage, "esi_stock_at_location_bulk", bulk)
    monkeypatch.setattr(storage, "manual_stock_at_location_bulk", manual_bulk)
    # The pull chain's "anywhere else" stop (_stock_holders_lookup): no stock
    # elsewhere unless a test says so (_stub_holders).
    monkeypatch.setattr(storage, "esi_stock_by_location_bulk", lambda type_ids, **kwargs: {t: {} for t in type_ids})
    monkeypatch.setattr(storage, "manual_stock_by_location_bulk", lambda type_ids: {t: {} for t in type_ids})


@pytest.fixture(autouse=True)
def _default_manual_blueprints(monkeypatch):
    # docs/MANUAL_TRACKING_PLAN.md phase 5: _owned_bpo_best_me_te/
    # _available_blueprint_copies/_has_bpo_at_location now also consult
    # manual_owned_blueprints - same "default to none, no real DB" reasoning
    # as _default_manual_stock_at_location above.
    monkeypatch.setattr(storage, "manual_bpo_best_me_te", lambda bp_type_id: None)
    monkeypatch.setattr(storage, "manual_bpc_runs", lambda bp_type_id, location_id=None: 0.0)
    monkeypatch.setattr(storage, "manual_has_bpo_at_location", lambda bp_type_id, location_id: False)


@pytest.fixture(autouse=True)
def _default_manual_incoming_qty(monkeypatch):
    # docs/MANUAL_TRACKING_PLAN.md phase 6: _current_stock now also adds
    # storage.manual_incoming_qty - same "default to none, no real DB"
    # reasoning as the fixtures above.
    monkeypatch.setattr(storage, "manual_incoming_qty", lambda type_id: 0.0)


@pytest.fixture(autouse=True)
def _default_manual_listed_stock(monkeypatch):
    # docs/MANUAL_TRACKING_PLAN.md phase 7: _total_missing/market_status
    # now also add storage.manual_listed_stock_qty - same "default to
    # none, no real DB" reasoning as the fixtures above.
    monkeypatch.setattr(storage, "manual_listed_stock_qty", lambda type_id, market: 0.0)


@pytest.fixture(autouse=True)
def _default_blueprint_skills(monkeypatch):
    # _skill_time_mult (job-time skill bonus, 2026-09-27) now also calls
    # storage.get_blueprint_skills for every _activity_mods/_tech_ii_mods
    # call - same "default to none, no real DB" reasoning as the fixtures
    # above. A test that specifically wants a blueprint-conditional
    # "specialist" skill (constants.SPECIALIST_TIME_SKILLS) overrides this
    # fixture's monkeypatch itself.
    monkeypatch.setattr(storage, "get_blueprint_skills", lambda blueprint_type_id, activity_id: [])


@pytest.fixture(autouse=True)
def _reset_ship_margin_cache():
    # Same reasoning as _reset_discover_cache above, for engine._ship_margin_cache.
    engine.invalidate_ship_margin_cache()
    yield
    engine.invalidate_ship_margin_cache()


@pytest.fixture(autouse=True)
def _default_volume_and_location_options(monkeypatch):
    # logistics_status/distribution_recommendations/invention_logistics all
    # compute a volume_m3 via _haul_volume now (real function, not mocked -
    # its own dedicated test_haul_volume_* tests below exercise it directly
    # and override get_type_category themselves), and logistics_status also
    # reads category_location_options for its orphaned-former-location
    # pull-from hint - neither existed when most tests in this file were
    # written. get_type_category defaults to a harmless non-Ship/Module
    # category (4, Material) so _haul_volume's real code takes the plain
    # "just return sde_volume" branch without ever reaching a real Postgres
    # connection; load_category_location_options defaults to "no history".
    # Individual tests that care about either still override them with their
    # own monkeypatch call (last-one-wins within a single test).
    monkeypatch.setattr(storage, "get_type_category", lambda type_id: 4)
    monkeypatch.setattr(storage, "load_category_location_options", lambda: {})


def test_material_qty_never_reduces_below_runs():
    # base_qty=1 is never ME-reduced in real EVE - floored at runs regardless
    # of how large the reduction is.
    assert _material_qty(1, 0.90, 10) == 10
    assert _material_qty(1, 0.60, 100) == 100


def test_material_qty_rounds_up_per_batch():
    # 10 runs * 3 base_qty * 0.90 = 27.0 exactly - no rounding needed.
    assert _material_qty(3, 0.90, 10) == 27
    # 7 runs * 5 base_qty * 0.97 = 33.95 -> rounds up to 34, still above the
    # runs=7 floor.
    assert _material_qty(5, 0.97, 7) == 34


def test_current_stock_checks_every_location_not_a_curated_set(monkeypatch):
    # Real bug found live (2026-08-01): a curated "configured production
    # locations" set (home structure + Logistik tab job_category_locations +
    # Jita stations) still missed a real 1,572,335-unit Silicates stash
    # sitting at a structure that was in *neither* the active category-
    # location list *nor* its saved quick-switch options - any maintained
    # whitelist can silently miss a real structure the same way. Fixed by
    # checking every location at once (location_id=None) instead of a list -
    # confirm _current_stock passes None through, not a specific location.
    calls = []

    def fake_esi_stock(type_id, location_id, allowed_flags=None, exclude_intake_at_location_id=None, **kwargs):
        calls.append({"location_id": location_id, "exclude": exclude_intake_at_location_id})
        return 1_572_335.0

    monkeypatch.setattr(storage, "esi_stock_at_location", fake_esi_stock)
    monkeypatch.setattr(storage, "esi_incoming_industry_qty", lambda type_id, **_kwargs: {"runs": 0, "jobs": 0})
    cfg = ProductionConfig(home_location_id=1000000000001)

    total = engine._current_stock(type_id=16636, manual_stock={}, cfg=cfg, bp=None)

    assert calls == [{"location_id": None, "exclude": 1000000000001}]
    assert total == 1_572_335.0


def test_current_stock_adds_manual_incoming_qty(monkeypatch):
    # docs/MANUAL_TRACKING_PLAN.md phase 6, decision 2 - a flat add, not
    # multiplied by product quantity (unlike the ESI incoming-runs branch).
    monkeypatch.setattr(storage, "esi_stock_at_location", lambda type_id, location_id, **kwargs: 0.0)
    monkeypatch.setattr(storage, "esi_incoming_industry_qty", lambda type_id, **kwargs: {"runs": 0, "jobs": 0})
    monkeypatch.setattr(storage, "manual_incoming_qty", lambda type_id: 42.0)

    assert engine._current_stock(34, {}, ProductionConfig(), None) == 42.0


def test_stock_at_location_adds_manual_stock_when_location_id_is_given(monkeypatch):
    # docs/MANUAL_TRACKING_PLAN.md phase 3, decision 6 - this is what
    # actually lets Logistics/Invention (both of which call
    # _stock_at_location with a real location_id) see manual stock at
    # their own specific location.
    monkeypatch.setattr(storage, "esi_stock_at_location", lambda type_id, location_id, **kwargs: 100.0)
    monkeypatch.setattr(storage, "manual_stock_at_location", lambda type_id, location_id: 25.0)

    assert engine._stock_at_location(34, 1000000000001) == 125.0


def test_stock_at_location_does_not_double_count_manual_stock_at_location_none(monkeypatch):
    # _current_stock/_stock_on_hand already add manual stock through their
    # own manual_stock dict (storage.load_manual_stock's all-locations
    # total) when they call _stock_at_location(type_id, None, ...) - adding
    # it again here would double-count it.
    monkeypatch.setattr(storage, "esi_stock_at_location", lambda type_id, location_id, **kwargs: 100.0)
    monkeypatch.setattr(storage, "manual_stock_at_location",
                         lambda type_id, location_id: pytest.fail("must not be called when location_id is None"))

    assert engine._stock_at_location(34, None) == 100.0


def test_owned_bpo_best_me_te_takes_max_of_esi_and_manual_independently(monkeypatch):
    # docs/MANUAL_TRACKING_PLAN.md phase 5, decision 1 - ME and TE each take
    # the max independently, not a max of the pair.
    monkeypatch.setattr(storage, "get_owned_bpo_best_me_te", lambda bp_id, **kwargs: (4, 20))
    monkeypatch.setattr(storage, "manual_bpo_best_me_te", lambda bp_id: (10, 8))

    assert engine._owned_bpo_best_me_te(690) == (10, 20)


def test_owned_bpo_best_me_te_none_when_neither_has_one(monkeypatch):
    monkeypatch.setattr(storage, "get_owned_bpo_best_me_te", lambda bp_id, **kwargs: None)
    monkeypatch.setattr(storage, "manual_bpo_best_me_te", lambda bp_id: None)

    assert engine._owned_bpo_best_me_te(690) is None


def test_owned_bpo_best_me_te_manual_only(monkeypatch):
    monkeypatch.setattr(storage, "get_owned_bpo_best_me_te", lambda bp_id, **kwargs: None)
    monkeypatch.setattr(storage, "manual_bpo_best_me_te", lambda bp_id: (6, 12))

    assert engine._owned_bpo_best_me_te(690) == (6, 12)


def test_available_blueprint_copies_adds_manual_runs(monkeypatch):
    monkeypatch.setattr(storage, "available_blueprint_copies", lambda type_id, location_id, **kwargs: 5.0)
    monkeypatch.setattr(storage, "manual_bpc_runs", lambda type_id, location_id=None: 3.0)

    assert engine._available_blueprint_copies(690, 1000000000001) == 8.0


def test_has_bpo_at_location_true_when_only_manual_has_one(monkeypatch):
    monkeypatch.setattr(storage, "has_bpo_at_location", lambda type_id, location_id, **kwargs: False)
    monkeypatch.setattr(storage, "manual_has_bpo_at_location", lambda type_id, location_id: True)

    assert engine._has_bpo_at_location(690, 1000000000001) is True


@pg_helpers.postgres_required()
def test_current_stock_does_not_count_configured_sorting_intake(monkeypatch, tenant):
    """examplepilot5's personal Hangar is a Sorting intake source AND a
    Production producer hangar. Stock sitting there is unsortiertes staging
    and must not cover Buy-List / _current_stock demand at C-J. The same
    character's Hangar at another structure, and a non-intake division at
    C-J, still count."""
    from pathlib import Path
    home = 1000000000001
    jita = 60003760
    sql = Path(__file__).resolve().parent.parent / "docs" / "sorting_schema.sql"
    with psycopg.connect(pg_helpers.OWNER_DSN, autocommit=True) as conn:
        conn.execute(sql.read_text(encoding="utf-8"))
    pg_helpers.wipe_tables("character_assets", "sorting_intake_sources")
    storage.replace_assets("character_assets", [
        (9101, 34, home, "Hangar", 500, 0, "examplepilot5"),
        (9102, 34, home, "CorpSAG1", 10, 0, "examplepilot5"),
        (9103, 34, jita, "Hangar", 80, 0, "examplepilot5"),
    ])
    storage.add_sorting_intake_source("character", "Hangar", owner_name="examplepilot5")
    monkeypatch.setattr(storage, "esi_incoming_industry_qty", lambda type_id, **_kwargs: {"runs": 0, "jobs": 0})
    cfg = ProductionConfig(home_location_id=home)

    assert engine._current_stock(34, {}, cfg, None) == 90.0
    assert engine._stock_on_hand(34, {}, cfg) == 90.0
    # Call sites that don't pass exclude_intake still see the intake stack.
    assert storage.esi_stock_at_location(34, None) == 590.0


def _no_listings(monkeypatch):
    monkeypatch.setattr(storage, "sell_order_qty_at_location", lambda type_id, location_id, **kwargs: 0.0)
    monkeypatch.setattr(storage, "sell_order_qty_in_region", lambda type_id, region_id, **kwargs: 0.0)


def test_market_status_skips_items_with_no_market_target(monkeypatch):
    # GitHub issue #33: a stock target that's purely backup/component stock
    # (never meant to be listed anywhere) has home_market_stock and
    # jita_market_stock both NULL/0 - it shouldn't clutter the Market Status
    # tab with two permanently-empty target columns. Confirmed live: Griffin
    # had home_market_stock=0 (not NULL) and still showed up before 0 was
    # treated the same as NULL.
    cfg = ProductionConfig(home_location_id=1000000000001)
    _no_listings(monkeypatch)
    monkeypatch.setattr(storage, "load_manual_stock", lambda: {})
    monkeypatch.setattr(storage, "esi_stock_at_location", lambda type_id, location_id, allowed_flags=None, exclude_intake_at_location_id=None, **kwargs: 0.0)
    monkeypatch.setattr(storage, "esi_incoming_industry_qty", lambda type_id, **_kwargs: {"runs": 0, "jobs": 0})
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Input", None))
    monkeypatch.setattr(storage, "load_stock_targets", lambda: [
        (1, "No Market Target", 10.0, None, None),
        (2, "Home Target Only", 0.0, 20.0, None),
        (3, "Jita Target Only", 0.0, None, 20.0),
        (4, "Griffin", 0.0, 0.0, None),
        (5, "Zero Both", 0.0, 0.0, 0.0),
    ])

    rows = engine.market_status(cfg)

    assert [r.type_id for r in rows] == [2, 3]


def test_market_status_home_and_jita_listed_include_manual(monkeypatch):
    # docs/MANUAL_TRACKING_PLAN.md phase 7, decision 7.
    cfg = ProductionConfig(home_location_id=1000000000001)
    monkeypatch.setattr(storage, "sell_order_qty_at_location", lambda type_id, location_id, **kwargs: 5.0)
    monkeypatch.setattr(storage, "sell_order_qty_in_region", lambda type_id, region_id, **kwargs: 3.0)
    monkeypatch.setattr(storage, "manual_listed_stock_qty",
                         lambda type_id, market: {"home": 10.0, "jita": 2.0}[market])
    monkeypatch.setattr(storage, "load_manual_stock", lambda: {})
    monkeypatch.setattr(storage, "esi_stock_at_location", lambda type_id, location_id, allowed_flags=None, exclude_intake_at_location_id=None, **kwargs: 0.0)
    monkeypatch.setattr(storage, "esi_incoming_industry_qty", lambda type_id, **_kwargs: {"runs": 0, "jobs": 0})
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Input", None))
    monkeypatch.setattr(storage, "load_stock_targets", lambda: [(1, "Item", 0.0, 20.0, 20.0)])

    rows = engine.market_status(cfg)

    assert rows[0].home_listed == 15.0  # 5 ESI + 10 manual
    assert rows[0].jita_listed == 5.0   # 3 ESI + 2 manual


def test_total_missing_owned_stock_beyond_backup_covers_market_targets(monkeypatch):
    # Real bug found via a user report ("Buy List zeigt was ich insgesamt
    # brauche, nicht was ich kaufen muss") - live example: Sentinel had
    # backup_stock=0, current_stock=20 (owned, unlisted), home/jita targets
    # of 20 each. Before this fix, current_stock was only ever netted
    # against backup_stock - since backup_stock was already 0, the 20 owned
    # hulls were silently discarded instead of covering half of the 40 units
    # of market-target demand.
    cfg = ProductionConfig(home_location_id=1000000000001)
    _no_listings(monkeypatch)

    missing = _total_missing(12005, backup_stock=0.0, home_market_stock=20.0, jita_market_stock=20.0,
                              current_stock=20.0, cfg=cfg)

    assert missing == 20.0  # 20 owned units cover half of the 40 total market-target demand


def test_total_missing_backup_reserve_is_covered_before_market_targets(monkeypatch):
    # Backup must be satisfied first - a unit "spoken for" by the reserve
    # isn't available to also cover a market target.
    cfg = ProductionConfig(home_location_id=1000000000001)
    _no_listings(monkeypatch)

    missing = _total_missing(1, backup_stock=10.0, home_market_stock=10.0, jita_market_stock=None,
                              current_stock=10.0, cfg=cfg)

    assert missing == 10.0  # all 10 owned units went to backup, none left for the home target


def test_total_missing_surplus_cascades_backup_then_home_then_jita(monkeypatch):
    cfg = ProductionConfig(home_location_id=1000000000001)
    _no_listings(monkeypatch)

    missing = _total_missing(1, backup_stock=5.0, home_market_stock=5.0, jita_market_stock=5.0,
                              current_stock=12.0, cfg=cfg)

    # 5 to backup (0 left), 5 to home (0 left), 2 left for jita -> jita short by 3.
    assert missing == 3.0


def test_total_missing_still_nets_against_already_listed_quantity(monkeypatch):
    # Listed units and owned-but-unlisted units are two different pools
    # (see _current_stock/_total_missing docstrings) - both must still net
    # against the target, not just one or the other.
    cfg = ProductionConfig(home_location_id=1000000000001)
    monkeypatch.setattr(storage, "sell_order_qty_at_location", lambda type_id, location_id, **kwargs: 5.0)
    monkeypatch.setattr(storage, "sell_order_qty_in_region", lambda type_id, region_id, **kwargs: 0.0)

    missing = _total_missing(1, backup_stock=0.0, home_market_stock=20.0, jita_market_stock=None,
                              current_stock=10.0, cfg=cfg)

    assert missing == 5.0  # 20 target - 5 already listed - 10 owned = 5 short


def test_total_missing_zero_current_stock_matches_prior_behavior(monkeypatch):
    cfg = ProductionConfig(home_location_id=1000000000001)
    _no_listings(monkeypatch)

    missing = _total_missing(1, backup_stock=0.0, home_market_stock=36.0, jita_market_stock=36.0,
                              current_stock=0.0, cfg=cfg)

    assert missing == 72.0


def test_total_missing_nets_against_manual_listed_stock(monkeypatch):
    # docs/MANUAL_TRACKING_PLAN.md phase 7, decision 7 - manual listed
    # quantities net against the market targets same as ESI open-sell-order
    # volume does.
    cfg = ProductionConfig(home_location_id=1000000000001)
    _no_listings(monkeypatch)
    monkeypatch.setattr(storage, "manual_listed_stock_qty",
                         lambda type_id, market: {"home": 10.0, "jita": 5.0}[market])

    missing = _total_missing(1, backup_stock=0.0, home_market_stock=20.0, jita_market_stock=20.0,
                              current_stock=0.0, cfg=cfg)

    # home short 20-10=10, jita short 20-5=15 -> 25 total
    assert missing == 25.0


def test_market_listing_shortfall_excludes_backup_only_targets(monkeypatch):
    from eve_trader.production.engine import market_listing_shortfall_by_type

    cfg = ProductionConfig(home_location_id=1000000000001)
    _no_listings(monkeypatch)
    monkeypatch.setattr(storage, "load_manual_stock", lambda: {})
    monkeypatch.setattr(storage, "esi_stock_at_location", lambda type_id, location_id, allowed_flags=None, exclude_intake_at_location_id=None, **kwargs: 0.0)
    monkeypatch.setattr(storage, "load_stock_targets", lambda: [
        (1, "Backup only", 10.0, None, None),
        (2, "Home listing", 0.0, 20.0, None),
    ])

    wanted = market_listing_shortfall_by_type(cfg)
    assert wanted == {2: 20.0}


def test_market_listing_shortfall_unit_covering_backup_is_not_double_counted_for_market(monkeypatch):
    # current_stock=10, backup=10, home=10: all 10 owned units cover the
    # backup reserve, so the market listing is still 10 short - the same
    # unit must not also count as available to list.
    from eve_trader.production.engine import market_listing_shortfall_by_type

    cfg = ProductionConfig(home_location_id=1000000000001)
    _no_listings(monkeypatch)
    monkeypatch.setattr(storage, "load_manual_stock", lambda: {1: 10.0})
    monkeypatch.setattr(storage, "esi_stock_at_location", lambda type_id, location_id, allowed_flags=None, exclude_intake_at_location_id=None, **kwargs: 0.0)
    monkeypatch.setattr(storage, "load_stock_targets", lambda: [(1, "Item", 10.0, 10.0, None)])

    wanted = market_listing_shortfall_by_type(cfg)
    assert wanted == {1: 10.0}


def test_market_listing_shortfall_surplus_after_backup_covers_market(monkeypatch):
    from eve_trader.production.engine import market_listing_shortfall_by_type

    cfg = ProductionConfig(home_location_id=1000000000001)
    _no_listings(monkeypatch)
    monkeypatch.setattr(storage, "load_manual_stock", lambda: {1: 12.0})
    monkeypatch.setattr(storage, "esi_stock_at_location", lambda type_id, location_id, allowed_flags=None, exclude_intake_at_location_id=None, **kwargs: 0.0)
    monkeypatch.setattr(storage, "load_stock_targets", lambda: [(1, "Item", 5.0, 5.0, 5.0)])

    # 5 to backup, 5 to home, 2 left for jita -> jita still 3 short. Backup
    # shortfall is 0, so market share is the full remaining 3.
    wanted = market_listing_shortfall_by_type(cfg)
    assert wanted == {1: 3.0}


def test_market_listing_shortfall_zero_when_listings_already_cover_targets(monkeypatch):
    from eve_trader.production.engine import market_listing_shortfall_by_type

    cfg = ProductionConfig(home_location_id=1000000000001)
    monkeypatch.setattr(storage, "sell_order_qty_at_location", lambda type_id, location_id, **kwargs: 20.0)
    monkeypatch.setattr(storage, "sell_order_qty_in_region", lambda type_id, region_id, **kwargs: 0.0)
    monkeypatch.setattr(storage, "load_manual_stock", lambda: {})
    monkeypatch.setattr(storage, "esi_stock_at_location", lambda type_id, location_id, allowed_flags=None, exclude_intake_at_location_id=None, **kwargs: 0.0)
    monkeypatch.setattr(storage, "load_stock_targets", lambda: [(1, "Item", 0.0, 20.0, None)])

    assert market_listing_shortfall_by_type(cfg) == {}


@pg_helpers.postgres_required()
def test_tech_iii_manual_decryptor_applies_without_invention_recipe(monkeypatch, tenant):
    # Defensive fallback case (rare - missing/stale SDE data, not the normal
    # Tech III path, which genuinely does have invention-recipe candidates -
    # see production/invention.py's own module docstring): no invention
    # recipe/candidate can be found at all, but a manually-selected
    # decryptor must still drive ME/TE instead of silently falling back to
    # the flat Tech II baseline.
    monkeypatch.setattr(storage, "find_invention_recipe_candidates_by_product_type_id", lambda blueprint_id: ())
    cfg = ProductionConfig()

    material_mult, time_mult, decryptor_name, chosen = _tech_ii_mods(
        type_id=1, blueprint_id=2, activity_id=1, cfg=cfg, home={}, jita={},
        selected_decryptors={1: "Accelerant"}, memo={},
    )
    # Accelerant: absolute ME4/TE14 -> multipliers 0.96/0.86 (no structure/rig bonus, cfg default = Citadel/no rig).
    assert round(material_mult, 4) == 0.96
    # 0.86 * skill_mult 0.68 (default Industry L5 × Advanced Industry L5 - Tech II/III's own build is Manufacturing)
    assert round(time_mult, 4) == 0.5848
    assert decryptor_name == "Accelerant"
    assert chosen is None  # no real recipe - this is the defensive override-only fallback


@pg_helpers.postgres_required()
def test_tech_iii_falls_back_to_flat_baseline_without_override(monkeypatch, tenant):
    monkeypatch.setattr(storage, "find_invention_recipe_candidates_by_product_type_id", lambda blueprint_id: ())
    cfg = ProductionConfig()

    material_mult, time_mult, decryptor_name, chosen = _tech_ii_mods(
        type_id=1, blueprint_id=2, activity_id=1, cfg=cfg, home={}, jita={},
        selected_decryptors={}, memo={},
    )
    assert round(material_mult, 4) == 0.98
    assert round(time_mult, 4) == 0.6528  # 0.96 * skill_mult 0.68 (default Industry L5 × Advanced Industry L5)
    assert decryptor_name is None
    assert chosen is None


@pg_helpers.postgres_required()
def test_tech_i_uses_owned_bpo_me_te_when_available(monkeypatch, tenant):
    # Owned BPO is ME10/TE6 (better ME than the flat "perfect" TE20 baseline
    # assumes, worse TE) - real owned data must win over the flat assumption.
    monkeypatch.setattr(storage, "get_owned_bpo_best_me_te", lambda blueprint_id, **kwargs: (10, 6))
    cfg = ProductionConfig()  # default structure = "Citadel (no bonuses)" -> no extra bonus

    material_mult, time_mult, _ = _activity_mods("Tech I", type_id=1, cfg=cfg, cost_indices={}, blueprint_id=2)
    assert round(material_mult, 4) == 0.90  # 1 - 10/100
    # (1 - 6/100) * skill_mult 0.68 (default Industry L5 × Advanced Industry L5, no specialist skill)
    assert round(time_mult, 4) == 0.6392


@pg_helpers.postgres_required()
def test_tech_i_falls_back_to_flat_baseline_when_bpo_not_owned(monkeypatch, tenant):
    monkeypatch.setattr(storage, "get_owned_bpo_best_me_te", lambda blueprint_id, **kwargs: None)
    cfg = ProductionConfig()

    material_mult, time_mult, _ = _activity_mods("Tech I", type_id=1, cfg=cfg, cost_indices={}, blueprint_id=2)
    assert round(material_mult, 4) == 0.90  # flat ACTIVITY_MODS["Tech I"] baseline
    assert round(time_mult, 4) == 0.544     # 0.80 * skill_mult 0.68 (default Industry L5 × Advanced Industry L5)


@pg_helpers.postgres_required()
def test_faction_is_always_me0_te0_and_ignores_owned_bpo_data(monkeypatch, tenant):
    # Confirmed with the user (2026-07-16): unlike Tech I, a Faction
    # blueprint's ME/TE is fixed at 0/0 in real EVE and can never be
    # researched or changed - even if get_owned_bpo_best_me_te somehow
    # returned something else (it never legitimately would for a real
    # Faction BPO), it must be ignored; ACTIVITY_MODS["Faction"] (1.00/1.00,
    # i.e. no reduction) is the one and only correct value, not a fallback.
    monkeypatch.setattr(storage, "get_owned_bpo_best_me_te", lambda blueprint_id, **kwargs: (10, 6))
    cfg = ProductionConfig()

    material_mult, time_mult, _ = _activity_mods("Faction", type_id=1, cfg=cfg, cost_indices={}, blueprint_id=2)
    assert round(material_mult, 4) == 1.00
    assert round(time_mult, 4) == 0.68  # 1.00 * skill_mult 0.68 (default Industry L5 × Advanced Industry L5)


@pg_helpers.postgres_required()
def test_manual_me_te_override_wins_over_owned_bpo_for_tech_i(monkeypatch, tenant):
    # Confirmed with the user 2026-09-16: a manual per-blueprint ME/TE
    # override (the Blueprints page's third table) is the top-priority entry
    # in _activity_mods' own resolution chain - it must win even over a real
    # owned BPO's own (better-for-material, worse-for-time) ME/TE.
    monkeypatch.setattr(storage, "get_owned_bpo_best_me_te", lambda blueprint_id, **kwargs: (10, 6))
    cfg = ProductionConfig()
    cost_indices = {"me_te_override:1": (7, 14)}

    material_mult, time_mult, _ = _activity_mods("Tech I", type_id=1, cfg=cfg, cost_indices=cost_indices, blueprint_id=2)
    assert round(material_mult, 4) == 0.93  # 1 - 7/100
    assert round(time_mult, 4) == 0.5848    # (1 - 14/100) * skill_mult 0.68 (default Industry L5 × Advanced Industry L5)


@pg_helpers.postgres_required()
def test_manual_me_te_override_wins_over_faction_flat_me0_te0(monkeypatch, tenant):
    # Same top-priority behavior, but for a Faction/Officer/Storyline/
    # Deadspace item - these are otherwise permanently pinned at ME0/TE0
    # (see test_faction_is_always_me0_te0_and_ignores_owned_bpo_data above),
    # but a deliberate manual override (e.g. Zirnitra - a Precursor/Faction
    # Titan whose real blueprint can't be researched in-game, but whose
    # actual known ME/TE differs from the tool's own ME0/TE0 assumption)
    # must still take priority.
    cfg = ProductionConfig()
    cost_indices = {"me_te_override:1": (10, 20)}

    material_mult, time_mult, _ = _activity_mods("Faction", type_id=1, cfg=cfg, cost_indices=cost_indices, blueprint_id=2)
    assert round(material_mult, 4) == 0.90  # 1 - 10/100
    assert round(time_mult, 4) == 0.544     # (1 - 20/100) * skill_mult 0.68 (default Industry L5 × Advanced Industry L5)


@pg_helpers.postgres_required()
def test_manual_me_te_override_absent_falls_back_to_existing_chain(monkeypatch, tenant):
    # No "me_te_override:<type_id>" entry for this type_id - must fall
    # through to the existing owned-BPO/flat-baseline chain unchanged.
    monkeypatch.setattr(storage, "get_owned_bpo_best_me_te", lambda blueprint_id, **kwargs: (10, 6))
    cfg = ProductionConfig()
    cost_indices = {"me_te_override:999": (0, 0)}  # a different type_id - must not apply here

    material_mult, time_mult, _ = _activity_mods("Tech I", type_id=1, cfg=cfg, cost_indices=cost_indices, blueprint_id=2)
    assert round(material_mult, 4) == 0.90  # owned BPO's ME10
    # owned BPO's TE6 (0.94) * skill_mult 0.68 (default Industry L5 × Advanced Industry L5)
    assert round(time_mult, 4) == 0.6392


def test_plan_context_loads_manual_me_te_overrides(monkeypatch):
    # _PlanContext must fold storage.load_manual_blueprint_me_te_overrides()
    # into cost_indices under "me_te_override:<type_id>" keys - the shape
    # _manual_me_te_override actually reads.
    from eve_trader import esi_client as esi_client_module
    from eve_trader.production import pricing as pricing_module

    monkeypatch.setattr(storage, "load_stock_targets", lambda: [])
    monkeypatch.setattr(storage, "load_manual_stock", lambda: {})
    monkeypatch.setattr(storage, "load_manual_build_buy", lambda: {})
    monkeypatch.setattr(storage, "load_selected_decryptors", lambda: {})
    monkeypatch.setattr(storage, "load_category_system_ids", lambda: {})
    monkeypatch.setattr(storage, "load_category_cost_index_overrides", lambda: {})
    monkeypatch.setattr(storage, "load_manual_blueprint_me_te_overrides",
                         lambda: [(11567, "Leviathan", 8, 16)])
    monkeypatch.setattr(pricing_module, "home_prices", lambda cfg, type_ids: {})
    monkeypatch.setattr(pricing_module, "jita_prices", lambda type_ids, *a, **k: {})
    monkeypatch.setattr(esi_client_module.ESIClient, "__init__", lambda self: None)
    monkeypatch.setattr(esi_client_module.ESIClient, "get_adjusted_prices", lambda self: {})

    ctx = engine._PlanContext(ProductionConfig(component_system_id=None, manufacturing_system_id=None))

    assert ctx.cost_indices["me_te_override:11567"] == (8, 16)


def test_plan_context_logs_and_falls_back_when_adjusted_prices_fetch_fails(monkeypatch, caplog):
    # Confirmed real 2026-09-16: a failed ESI get_adjusted_prices() call used
    # to fall back to {} completely silently - since EIV (and therefore
    # every BuildJobEntry.job_cost) reads 0 for every item when
    # adjusted_prices is empty, this looked exactly like "there's genuinely
    # no job cost" with zero diagnostic trail. Must now log a warning
    # (still falling back to {}, not raising - a transient ESI hiccup
    # shouldn't block the whole plan).
    from eve_trader import esi_client as esi_client_module
    from eve_trader.production import pricing as pricing_module

    monkeypatch.setattr(storage, "load_stock_targets", lambda: [])
    monkeypatch.setattr(storage, "load_manual_stock", lambda: {})
    monkeypatch.setattr(storage, "load_manual_build_buy", lambda: {})
    monkeypatch.setattr(storage, "load_selected_decryptors", lambda: {})
    monkeypatch.setattr(storage, "load_category_system_ids", lambda: {})
    monkeypatch.setattr(storage, "load_category_cost_index_overrides", lambda: {})
    monkeypatch.setattr(storage, "load_manual_blueprint_me_te_overrides", lambda: [])
    monkeypatch.setattr(pricing_module, "home_prices", lambda cfg, type_ids: {})
    monkeypatch.setattr(pricing_module, "jita_prices", lambda type_ids, *a, **k: {})
    monkeypatch.setattr(esi_client_module.ESIClient, "__init__", lambda self: None)
    monkeypatch.setattr(esi_client_module.ESIClient, "cost_indices_loaded", classmethod(lambda cls: False))
    monkeypatch.setattr(esi_client_module.ESIClient, "adjusted_prices_stale_seconds", classmethod(lambda cls: None))
    monkeypatch.setattr(esi_client_module.ESIClient, "cost_indices_stale_seconds", classmethod(lambda cls: None))

    def _raise(self):
        raise esi_client_module.ESIError("simulated ESI outage")
    monkeypatch.setattr(esi_client_module.ESIClient, "get_adjusted_prices", _raise)

    with caplog.at_level("WARNING", logger="eve_trader.production.engine"):
        ctx = engine._PlanContext(ProductionConfig(component_system_id=None, manufacturing_system_id=None))

    assert ctx.adjusted_prices == {}
    assert "simulated ESI outage" in caplog.text
    # T2-02 (business-logic audit, 2026-09-25/26): plan_production/plan_
    # special_order surface this on their own response so the frontend can
    # warn "Job Cost figures unavailable" instead of trusting the zeros.
    assert ctx.adjusted_prices_available is False
    assert ctx.job_costs_reliable is False


def test_plan_context_adjusted_prices_available_true_on_success(monkeypatch):
    from eve_trader import esi_client as esi_client_module
    from eve_trader.production import pricing as pricing_module

    monkeypatch.setattr(storage, "load_stock_targets", lambda: [])
    monkeypatch.setattr(storage, "load_manual_stock", lambda: {})
    monkeypatch.setattr(storage, "load_manual_build_buy", lambda: {})
    monkeypatch.setattr(storage, "load_selected_decryptors", lambda: {})
    monkeypatch.setattr(storage, "load_category_system_ids", lambda: {})
    monkeypatch.setattr(storage, "load_category_cost_index_overrides", lambda: {})
    monkeypatch.setattr(storage, "load_manual_blueprint_me_te_overrides", lambda: [])
    monkeypatch.setattr(pricing_module, "home_prices", lambda cfg, type_ids: {})
    monkeypatch.setattr(pricing_module, "jita_prices", lambda type_ids, *a, **k: {})
    monkeypatch.setattr(esi_client_module.ESIClient, "__init__", lambda self: None)
    monkeypatch.setattr(esi_client_module.ESIClient, "get_adjusted_prices", lambda self: {34: 5.0})
    monkeypatch.setattr(esi_client_module.ESIClient, "cost_indices_loaded", classmethod(lambda cls: False))
    monkeypatch.setattr(esi_client_module.ESIClient, "adjusted_prices_stale_seconds", classmethod(lambda cls: None))
    monkeypatch.setattr(esi_client_module.ESIClient, "cost_indices_stale_seconds", classmethod(lambda cls: None))

    ctx = engine._PlanContext(ProductionConfig(component_system_id=None, manufacturing_system_id=None))

    assert ctx.adjusted_prices_available is True
    # No system configured: empty indices are fine, not an outage.
    assert ctx.cost_indices_available is True
    assert ctx.job_costs_reliable is True
    assert ctx.prices_available is True  # empty universe, nothing to price
    assert ctx.price_data_stale_hours is None


def test_plan_context_cost_indices_unavailable_when_system_configured_but_catalog_missing(monkeypatch):
    from eve_trader import esi_client as esi_client_module
    from eve_trader.production import pricing as pricing_module
    from eve_trader.goonmetrics_client import CurrentPrice

    monkeypatch.setattr(storage, "load_stock_targets", lambda: [(34, "Tritanium", 1, 0, 0)])
    monkeypatch.setattr(storage, "load_manual_stock", lambda: {})
    monkeypatch.setattr(storage, "load_manual_build_buy", lambda: {})
    monkeypatch.setattr(storage, "load_selected_decryptors", lambda: {})
    monkeypatch.setattr(storage, "load_category_system_ids", lambda: {})
    monkeypatch.setattr(storage, "load_category_cost_index_overrides", lambda: {})
    monkeypatch.setattr(storage, "load_manual_blueprint_me_te_overrides", lambda: [])
    monkeypatch.setattr(engine, "_structural_material_closure", lambda ids: list(ids))
    quote = CurrentPrice(type_id=34, buy=1.0, sell=2.0, updated="")
    monkeypatch.setattr(pricing_module, "home_prices", lambda cfg, type_ids: {34: quote})
    monkeypatch.setattr(pricing_module, "jita_prices", lambda type_ids, *a, **k: {34: quote})
    monkeypatch.setattr(pricing_module, "system_cost_indices_for", lambda client, system_id: {})
    monkeypatch.setattr(esi_client_module.ESIClient, "__init__", lambda self: None)
    monkeypatch.setattr(esi_client_module.ESIClient, "get_adjusted_prices", lambda self: {34: 5.0})
    monkeypatch.setattr(esi_client_module.ESIClient, "cost_indices_loaded", classmethod(lambda cls: False))
    monkeypatch.setattr(esi_client_module.ESIClient, "adjusted_prices_stale_seconds", classmethod(lambda cls: None))
    monkeypatch.setattr(esi_client_module.ESIClient, "cost_indices_stale_seconds", classmethod(lambda cls: None))

    ctx = engine._PlanContext(ProductionConfig(component_system_id=None, manufacturing_system_id=30000142))

    assert ctx.cost_indices_available is False
    assert ctx.job_costs_reliable is False
    assert ctx.prices_available is True


def test_plan_context_prices_unavailable_when_both_markets_empty(monkeypatch):
    from eve_trader import esi_client as esi_client_module
    from eve_trader.production import pricing as pricing_module

    monkeypatch.setattr(storage, "load_stock_targets", lambda: [(34, "Tritanium", 1, 0, 0)])
    monkeypatch.setattr(storage, "load_manual_stock", lambda: {})
    monkeypatch.setattr(storage, "load_manual_build_buy", lambda: {})
    monkeypatch.setattr(storage, "load_selected_decryptors", lambda: {})
    monkeypatch.setattr(storage, "load_category_system_ids", lambda: {})
    monkeypatch.setattr(storage, "load_category_cost_index_overrides", lambda: {})
    monkeypatch.setattr(storage, "load_manual_blueprint_me_te_overrides", lambda: [])
    monkeypatch.setattr(engine, "_structural_material_closure", lambda ids: list(ids))
    monkeypatch.setattr(pricing_module, "home_prices", lambda cfg, type_ids: {})
    monkeypatch.setattr(pricing_module, "jita_prices", lambda type_ids, *a, **k: {})
    monkeypatch.setattr(pricing_module, "system_cost_indices_for", lambda client, system_id: {})
    monkeypatch.setattr(esi_client_module.ESIClient, "__init__", lambda self: None)
    monkeypatch.setattr(esi_client_module.ESIClient, "get_adjusted_prices", lambda self: {34: 5.0})
    monkeypatch.setattr(esi_client_module.ESIClient, "cost_indices_loaded", classmethod(lambda cls: True))
    monkeypatch.setattr(esi_client_module.ESIClient, "adjusted_prices_stale_seconds", classmethod(lambda cls: None))
    monkeypatch.setattr(esi_client_module.ESIClient, "cost_indices_stale_seconds", classmethod(lambda cls: None))

    ctx = engine._PlanContext(ProductionConfig(component_system_id=None, manufacturing_system_id=None))

    assert ctx.prices_available is False
    assert ctx.job_costs_reliable is True


def test_plan_context_ignores_stale_cost_indices_without_configured_system(monkeypatch):
    from eve_trader import esi_client as esi_client_module
    from eve_trader.production import pricing as pricing_module

    monkeypatch.setattr(storage, "load_stock_targets", lambda: [])
    monkeypatch.setattr(storage, "load_manual_stock", lambda: {})
    monkeypatch.setattr(storage, "load_manual_build_buy", lambda: {})
    monkeypatch.setattr(storage, "load_selected_decryptors", lambda: {})
    monkeypatch.setattr(storage, "load_category_system_ids", lambda: {})
    monkeypatch.setattr(storage, "load_category_cost_index_overrides", lambda: {})
    monkeypatch.setattr(storage, "load_manual_blueprint_me_te_overrides", lambda: [])
    monkeypatch.setattr(pricing_module, "home_prices", lambda cfg, type_ids: {})
    monkeypatch.setattr(pricing_module, "jita_prices", lambda type_ids, *a, **k: {})
    monkeypatch.setattr(esi_client_module.ESIClient, "__init__", lambda self: None)
    monkeypatch.setattr(esi_client_module.ESIClient, "get_adjusted_prices", lambda self: {34: 5.0})
    monkeypatch.setattr(esi_client_module.ESIClient, "cost_indices_loaded", classmethod(lambda cls: True))
    monkeypatch.setattr(esi_client_module.ESIClient, "adjusted_prices_stale_seconds", classmethod(lambda cls: None))
    monkeypatch.setattr(esi_client_module.ESIClient, "cost_indices_stale_seconds",
                        classmethod(lambda cls: 80 * 3600))

    ctx = engine._PlanContext(ProductionConfig(component_system_id=None, manufacturing_system_id=None))
    assert ctx.price_data_stale_hours is None
    assert ctx.cost_indices_available is True


def test_plan_context_stale_cost_indices_with_system_set_hours(monkeypatch):
    from eve_trader import esi_client as esi_client_module
    from eve_trader.production import pricing as pricing_module

    monkeypatch.setattr(storage, "load_stock_targets", lambda: [])
    monkeypatch.setattr(storage, "load_manual_stock", lambda: {})
    monkeypatch.setattr(storage, "load_manual_build_buy", lambda: {})
    monkeypatch.setattr(storage, "load_selected_decryptors", lambda: {})
    monkeypatch.setattr(storage, "load_category_system_ids", lambda: {})
    monkeypatch.setattr(storage, "load_category_cost_index_overrides", lambda: {})
    monkeypatch.setattr(storage, "load_manual_blueprint_me_te_overrides", lambda: [])
    monkeypatch.setattr(pricing_module, "home_prices", lambda cfg, type_ids: {})
    monkeypatch.setattr(pricing_module, "jita_prices", lambda type_ids, *a, **k: {})
    monkeypatch.setattr(pricing_module, "system_cost_indices_for", lambda client, system_id: {"manufacturing": 0.01})
    monkeypatch.setattr(esi_client_module.ESIClient, "__init__", lambda self: None)
    monkeypatch.setattr(esi_client_module.ESIClient, "get_adjusted_prices", lambda self: {34: 5.0})
    monkeypatch.setattr(esi_client_module.ESIClient, "cost_indices_loaded", classmethod(lambda cls: True))
    monkeypatch.setattr(esi_client_module.ESIClient, "adjusted_prices_stale_seconds", classmethod(lambda cls: None))
    monkeypatch.setattr(esi_client_module.ESIClient, "cost_indices_stale_seconds",
                        classmethod(lambda cls: 70 * 3600))

    ctx = engine._PlanContext(ProductionConfig(component_system_id=None, manufacturing_system_id=30000142))
    assert ctx.cost_indices_available is True
    assert ctx.price_data_stale_hours == pytest.approx(70.0)


def test_plan_context_cost_indices_unavailable_when_catalog_past_ceiling(monkeypatch):
    from eve_trader import esi_client as esi_client_module
    from eve_trader.production import pricing as pricing_module

    monkeypatch.setattr(storage, "load_stock_targets", lambda: [])
    monkeypatch.setattr(storage, "load_manual_stock", lambda: {})
    monkeypatch.setattr(storage, "load_manual_build_buy", lambda: {})
    monkeypatch.setattr(storage, "load_selected_decryptors", lambda: {})
    monkeypatch.setattr(storage, "load_category_system_ids", lambda: {})
    monkeypatch.setattr(storage, "load_category_cost_index_overrides", lambda: {})
    monkeypatch.setattr(storage, "load_manual_blueprint_me_te_overrides", lambda: [])
    monkeypatch.setattr(pricing_module, "home_prices", lambda cfg, type_ids: {})
    monkeypatch.setattr(pricing_module, "jita_prices", lambda type_ids, *a, **k: {})
    monkeypatch.setattr(pricing_module, "system_cost_indices_for", lambda client, system_id: {})
    monkeypatch.setattr(esi_client_module.ESIClient, "__init__", lambda self: None)
    monkeypatch.setattr(esi_client_module.ESIClient, "get_adjusted_prices", lambda self: {34: 5.0})
    monkeypatch.setattr(esi_client_module.ESIClient, "cost_indices_loaded", classmethod(lambda cls: False))
    monkeypatch.setattr(esi_client_module.ESIClient, "adjusted_prices_stale_seconds", classmethod(lambda cls: None))
    monkeypatch.setattr(esi_client_module.ESIClient, "cost_indices_stale_seconds",
                        classmethod(lambda cls: 80 * 3600))

    ctx = engine._PlanContext(ProductionConfig(component_system_id=None, manufacturing_system_id=30000142))
    assert ctx.cost_indices_available is False
    assert ctx.price_data_stale_hours == pytest.approx(80.0)


def test_classify_activity_treats_low_meta_level_invented_item_as_tech_ii(monkeypatch):
    # Real bug found against live SDE data: a Tech III subsystem ("Loki Core
    # - Augmented Nuclear Reactor") has metaLevel=1 - genuinely invented
    # (find_invention_recipe_candidates_by_product_type_id finds a real
    # recipe), and must be routed through the decryptor-based Tech II path,
    # not priced off the flat "perfect Tech I BPO" baseline - metaLevel
    # plays no part in the decision at all, only the invention recipe does.
    monkeypatch.setattr(storage, "get_blueprint_for_product", lambda type_id: (200, 1, 1.0))
    monkeypatch.setattr(storage, "find_invention_recipe_candidates_by_product_type_id", lambda blueprint_id: (999,))

    activity, bp = classify_activity(100)
    assert activity == "Tech II"
    assert bp == (200, 1, 1.0)


def test_classify_activity_still_tech_i_for_genuinely_uninvented_low_meta_item(monkeypatch):
    monkeypatch.setattr(storage, "get_blueprint_for_product", lambda type_id: (200, 1, 1.0))
    monkeypatch.setattr(storage, "find_invention_recipe_candidates_by_product_type_id", lambda blueprint_id: ())
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: (100, 958, "Plain Tech I Thing", 40.0, 1, 1125, 0, None))

    activity, _ = classify_activity(100)
    assert activity == "Tech I"


def test_classify_activity_treats_uninvented_faction_ship_as_faction_not_tech_i_or_ii(monkeypatch):
    # Real bug found against live SDE data (2026-07-16): Faction/Pirate ships
    # (Machariel, Nestor: metaLevel 8) have no real invention recipe at all -
    # they're built from their own real, directly-researchable blueprint,
    # same as a Tech I item mechanically - but the old "metaLevel>=2 OR
    # invented" rule classified any elevated-metaLevel item as "Tech II"
    # regardless, which wrongly priced them off the flat Tech II ME/TE
    # baseline instead of the correct Tech I-style one (confirmed live: this
    # hit 854 of 4208 scanned manufacturable items - Faction ships,
    # Officer/Deadspace modules, faction boosters). Fixed by dropping
    # metaLevel entirely from the Tech II decision - but per the user
    # (2026-07-16), these items should still be visibly labeled "Faction",
    # not lumped in as plain "Tech I", via the SDE's real metaGroupID (4).
    monkeypatch.setattr(storage, "get_blueprint_for_product", lambda type_id: (17739, 1, 1.0))
    monkeypatch.setattr(storage, "find_invention_recipe_candidates_by_product_type_id", lambda blueprint_id: ())
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: (17738, 27, "Machariel", 470000.0, 1, 1380, 8, 4))

    activity, bp = classify_activity(17738)  # Machariel's real type_id
    assert activity == "Faction"
    assert bp == (17739, 1, 1.0)


def test_classify_activity_treats_uninvented_officer_item_as_officer(monkeypatch):
    # Extended 2026-07-17: metaGroupID 5 = Officer - confirmed live against
    # this app's own cached SDE that Officer has real, blueprint-backed,
    # market-priceable products (e.g. "Zorya's Light Entropic Disintegrator",
    # a genuine 3-material Abyssal-tier blueprint), same treatment as Faction
    # (ME0/TE0, non-researchable label, see ACTIVITY_MODS["Officer"]).
    monkeypatch.setattr(storage, "get_blueprint_for_product", lambda type_id: (200, 1, 1.0))
    monkeypatch.setattr(storage, "find_invention_recipe_candidates_by_product_type_id", lambda blueprint_id: ())
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: (100, 1, "Some Officer Mod", 5.0, 1, 600, 14, 5))

    activity, _ = classify_activity(100)
    assert activity == "Officer"


def test_classify_activity_treats_uninvented_storyline_item_as_storyline(monkeypatch):
    # metaGroupID 3 = Storyline - confirmed live (e.g. "Purloined Sansha Data
    # Analyzer", built from a real "Mangled Sansha Data Analyzer" conversion
    # blueprint) - same ME0/TE0, non-researchable treatment as Faction.
    monkeypatch.setattr(storage, "get_blueprint_for_product", lambda type_id: (201, 1, 1.0))
    monkeypatch.setattr(storage, "find_invention_recipe_candidates_by_product_type_id", lambda blueprint_id: ())
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: (101, 1, "Some Storyline Mod", 5.0, 1, 600, 14, 3))

    activity, _ = classify_activity(101)
    assert activity == "Storyline"


def test_classify_activity_treats_uninvented_deadspace_item_as_deadspace(monkeypatch):
    # metaGroupID 6 = Deadspace - currently unreachable in the real SDE (no
    # Deadspace product has a blueprint at all, deadspace modules are
    # drop-only) but the branch exists for a future SDE that might add one;
    # exercised directly here since discover_build_candidates/plan_production
    # will never hit it against real data today.
    monkeypatch.setattr(storage, "get_blueprint_for_product", lambda type_id: (202, 1, 1.0))
    monkeypatch.setattr(storage, "find_invention_recipe_candidates_by_product_type_id", lambda blueprint_id: ())
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: (102, 1, "Some Deadspace Mod", 5.0, 1, 600, 14, 6))

    activity, _ = classify_activity(102)
    assert activity == "Deadspace"


def test_classify_activity_falls_back_to_tech_i_for_unmapped_meta_group(monkeypatch):
    # Any other real metaGroupID not explicitly mapped (e.g. 17/19 - SKINs,
    # apparel, boosters) still falls back to plain "Tech I", not a KeyError.
    monkeypatch.setattr(storage, "get_blueprint_for_product", lambda type_id: (203, 1, 1.0))
    monkeypatch.setattr(storage, "find_invention_recipe_candidates_by_product_type_id", lambda blueprint_id: ())
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: (103, 1, "Some Other Item", 5.0, 1, 600, 14, 17))

    activity, _ = classify_activity(103)
    assert activity == "Tech I"


def test_job_category_treats_advanced_capital_components_as_advanced_not_capital(monkeypatch):
    # Real item, real bug (2026-08-19): group 913 "Advanced Capital
    # Construction Components" (e.g. Capital Nanoelectrical Microprocessor)
    # is a Tech 2 *capital* component, but per its own ME rig's ESI
    # description it's built on the same "Standup M-Set Advanced Component
    # Manufacturing" structure as plain Tech 2/Tech 3/Tools/Data Interfaces
    # components, not the dedicated Basic-Capital-Component one - confirmed
    # against the user's own real build location. Only group 873 (actual
    # Basic Capital Components) should ever come back "Capital Components".
    monkeypatch.setattr(storage, "get_blueprint_for_product", lambda type_id: (29074, 1, 1.0))
    monkeypatch.setattr(storage, "find_invention_recipe_candidates_by_product_type_id", lambda blueprint_id: ())
    monkeypatch.setattr(
        storage, "get_sde_type",
        lambda type_id: (29073, 913, "Capital Nanoelectrical Microprocessor", 10.0, 1, 1884, None, None),
    )

    assert engine.job_category(29073) == "Advanced Components"


def test_job_category_treats_basic_capital_components_as_capital(monkeypatch):
    monkeypatch.setattr(storage, "get_blueprint_for_product", lambda type_id: (200, 1, 1.0))
    monkeypatch.setattr(storage, "find_invention_recipe_candidates_by_product_type_id", lambda blueprint_id: ())
    monkeypatch.setattr(
        storage, "get_sde_type",
        lambda type_id: (100, 873, "Capital Construction Parts", 10.0, 1, 1884, None, None),
    )

    assert engine.job_category(100) == "Capital Components"


def test_job_category_splits_titan_and_supercarrier_into_their_own_bucket(monkeypatch):
    # Confirmed with the user 2026-09-16: Titans/Supercarriers can't be
    # built at a regular Capital Ship structure at all (real EVE build-
    # location restriction), only at a dedicated supercapital-capable one -
    # they need their own Logistik category, separate from Rorqual/Carrier/
    # Dreadnought/FAX/Lancer Dreadnought's "Capital Ship".
    monkeypatch.setattr(storage, "get_blueprint_for_product", lambda type_id: (999, 1, 1.0))
    monkeypatch.setattr(storage, "find_invention_recipe_candidates_by_product_type_id", lambda blueprint_id: ())
    for type_id, group_id, name in [(3764, 30, "Leviathan"), (23917, 659, "Nyx")]:
        monkeypatch.setattr(storage, "get_sde_type",
                             lambda tid, group_id=group_id, name=name: (tid, group_id, name, 100.0, 1, 1884, None, None))
        assert engine.job_category(type_id) == "Super Capital Ship"


def test_job_category_puts_special_edition_yachts_into_medium_ships(monkeypatch):
    monkeypatch.setattr(storage, "get_blueprint_for_product", lambda type_id: (999, 1, 1.0))
    monkeypatch.setattr(storage, "find_invention_recipe_candidates_by_product_type_id", lambda blueprint_id: ())
    monkeypatch.setattr(
        storage, "get_sde_type",
        lambda type_id: (type_id, 5087, "Special Edition Yacht", 100.0, 1, 1884, None, None),
    )

    assert engine.job_category(77001) == "Medium Ships"


def test_job_category_keeps_regular_capital_ships_as_capital_ship(monkeypatch):
    monkeypatch.setattr(storage, "get_blueprint_for_product", lambda type_id: (999, 1, 1.0))
    monkeypatch.setattr(storage, "find_invention_recipe_candidates_by_product_type_id", lambda blueprint_id: ())
    monkeypatch.setattr(
        storage, "get_sde_type",
        lambda type_id: (19720, 485, "Revelation", 100.0, 1, 1884, None, None),  # Dreadnought
    )

    assert engine.job_category(19720) == "Capital Ship"


def test_job_category_splits_drones_and_fighters_from_ammunition(monkeypatch):
    # Split 2026-10-31 so each can be assigned its own structure.
    monkeypatch.setattr(storage, "get_blueprint_for_product", lambda type_id: (999, 1, 1.0))
    monkeypatch.setattr(storage, "find_invention_recipe_candidates_by_product_type_id", lambda blueprint_id: ())
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: (type_id, 1, "x", 1.0, 1, 1884, None, None))
    categories = {2488: 18, 40362: 87, 230: 8}  # Warrior I (drone), fighter, Antimatter Charge S
    monkeypatch.setattr(storage, "get_type_category", lambda type_id: categories[type_id])

    assert engine.job_category(2488) == "Drones & Fighters"
    assert engine.job_category(40362) == "Drones & Fighters"
    assert engine.job_category(230) == "Ammunition"


def test_structure_profile_uses_supercapital_for_titan_and_supercarrier(monkeypatch):
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: (type_id, 30, "Leviathan", 100.0, 1, 1884, None, None))
    assert engine._structure_profile("Tech I", 3764) == "supercapital"

    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: (type_id, 659, "Nyx", 100.0, 1, 1884, None, None))
    assert engine._structure_profile("Tech I", 23917) == "supercapital"


def test_structure_profile_keeps_manufacturing_for_regular_capital_ships(monkeypatch):
    # Dreadnought - "Capital Ship" (not split out), never "supercapital".
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: (type_id, 485, "Revelation", 100.0, 1, 1884, None, None))
    assert engine._structure_profile("Tech I", 19720) == "manufacturing"


def test_structure_rig_reads_supercapital_config_fields():
    cfg = ProductionConfig(supercapital_structure_type="Sotiyo (XL Engineering Complex)", supercapital_rig_tier="T2-Rig")
    assert engine._structure_rig("supercapital", cfg) == ("Sotiyo (XL Engineering Complex)", "T2-Rig")


def test_unit_cost_detail_returns_build_cost_and_buy_price_separately(monkeypatch):
    # unit_cost_detail exists so a caller (Doctrine's Shopping List) can show
    # Build cost and Buy price side by side, not just _unit_cost's own
    # min(buy, build) - confirms it exposes both, not just the winner.
    # Empty materials isolates unit_cost_detail's own new top-level formula
    # without needing to also exercise _unit_cost's recursion (never directly
    # tested even for _unit_cost itself in this file - always mocked away in
    # its own downstream tests).
    monkeypatch.setattr(storage, "get_blueprint_for_product", lambda type_id: (200, 1, 1.0))
    monkeypatch.setattr(storage, "find_invention_recipe_candidates_by_product_type_id", lambda blueprint_id: ())
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: (100, 958, "Plain Tech I Thing", 40.0, 1, 1125, 0, None))
    monkeypatch.setattr(storage, "get_type_category", lambda type_id: 99)  # not a ship - plain SDE volume path
    monkeypatch.setattr(storage, "get_owned_bpo_best_me_te", lambda blueprint_id, **kwargs: None)
    monkeypatch.setattr(storage, "get_blueprint_materials", lambda blueprint_id, activity_id: [])
    monkeypatch.setattr(storage, "get_manual_blueprint_copy_cost_per_run", lambda type_id: None)

    cfg = ProductionConfig()
    home = {100: _fake_quote(100, sell=500.0)}

    best, build_cost, buy_price = engine.unit_cost_detail(
        100, cfg, home, {}, memo={}, selected_decryptors={}, t2_memo={}, cost_indices={}, adjusted_prices={})

    assert buy_price == pytest.approx(500.0 * (1 + TRADING_CONFIG.jita_buy_broker_fee))
    assert build_cost == 0.0  # no materials, no job cost (adjusted_prices empty -> eiv=0)
    assert best == 0.0  # min(buy, 0.0) - build wins


def test_unit_cost_detail_adds_amortized_manual_bpc_cost_per_unit(monkeypatch):
    # GitHub issue #40: a blueprint copy that must be bought outright adds
    # its purchase cost, amortized over its included runs, to the per-unit
    # build cost - on top of materials/job cost.
    monkeypatch.setattr(storage, "get_blueprint_for_product", lambda type_id: (200, 1, 2.0))  # 2 units/run
    monkeypatch.setattr(storage, "find_invention_recipe_candidates_by_product_type_id", lambda blueprint_id: ())
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: (100, 958, "Plain Tech I Thing", 40.0, 1, 1125, 0, None))
    monkeypatch.setattr(storage, "get_type_category", lambda type_id: 99)
    monkeypatch.setattr(storage, "get_owned_bpo_best_me_te", lambda blueprint_id, **kwargs: None)
    monkeypatch.setattr(storage, "get_blueprint_materials", lambda blueprint_id, activity_id: [])
    # 1,000,000 ISK copy good for 10 runs -> 100,000 ISK/run -> 50,000 ISK/unit (2 units/run)
    monkeypatch.setattr(storage, "get_manual_blueprint_copy_cost_per_run", lambda type_id: 1_000_000.0 / 10)

    cfg = ProductionConfig()
    home = {100: _fake_quote(100, sell=500.0)}

    best, build_cost, buy_price = engine.unit_cost_detail(
        100, cfg, home, {}, memo={}, selected_decryptors={}, t2_memo={}, cost_indices={}, adjusted_prices={})

    assert build_cost == pytest.approx(50_000.0)
    assert best == pytest.approx(min(buy_price, 50_000.0))


def test_unit_cost_detail_returns_buy_only_when_not_buildable(monkeypatch):
    monkeypatch.setattr(storage, "get_blueprint_for_product", lambda type_id: None)  # no blueprint at all
    monkeypatch.setattr(storage, "find_invention_recipe_candidates_by_product_type_id", lambda blueprint_id: ())
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: (100, 958, "Buy-only Thing", 40.0, 1, 1125, 0, None))
    monkeypatch.setattr(storage, "get_type_category", lambda type_id: 99)

    cfg = ProductionConfig()
    home = {100: _fake_quote(100, sell=500.0)}

    best, build_cost, buy_price = engine.unit_cost_detail(
        100, cfg, home, {}, memo={}, selected_decryptors={}, t2_memo={}, cost_indices={}, adjusted_prices={})

    assert build_cost is None
    assert buy_price == best == pytest.approx(500.0 * (1 + TRADING_CONFIG.jita_buy_broker_fee))


def test_reaction_never_uses_owned_bpo_data(monkeypatch):
    # Reactions have no BPO research in real EVE - _owned_bpo_mods must never
    # be consulted for them, even if the lookup would return something.
    monkeypatch.setattr(storage, "get_owned_bpo_best_me_te", lambda blueprint_id, **kwargs: (10, 10))
    cfg = ProductionConfig()

    material_mult, time_mult, _ = _activity_mods("Reaction", type_id=1, cfg=cfg, cost_indices={}, blueprint_id=2)
    assert round(material_mult, 4) == 1.00
    assert round(time_mult, 4) == 0.80  # 1.00 * skill_mult 0.80 (default Reactions skill L5)


@pg_helpers.postgres_required()
def test_job_cost_rate_includes_facility_tax_and_scc_surcharge(monkeypatch, tenant):
    # Confirmed real bug (wiki.eveuniversity.org/Manufacturing): real job
    # cost = EIV * (system_index * structure_bonus + facility_tax + SCC
    # surcharge) - facility tax and the SCC surcharge are additive, not
    # folded into the index multiplication. Uses the flat ACTIVITY_MODS
    # fallback (empty cost_indices) so the expected number is easy to hand-
    # compute; default cfg structure is "Citadel (no bonuses)" -> cost_mult=1.0.
    cfg = ProductionConfig()
    _, _, job_cost_rate = _activity_mods("Tech I", type_id=1, cfg=cfg, cost_indices={}, blueprint_id=None)
    expected = ACTIVITY_MODS["Tech I"].job_cost_rate * 1.0 + cfg.facility_tax_rate + SCC_SURCHARGE_RATE
    assert round(job_cost_rate, 6) == round(expected, 6)
    # Sanity: the additive terms must actually move the number, not be a no-op.
    assert job_cost_rate > ACTIVITY_MODS["Tech I"].job_cost_rate


def test_job_cost_rate_prefers_category_system_index_over_flat_split(monkeypatch):
    # GitHub issue #12: a category-specific system index (from Logistik's
    # own per-category structure assignment) must win over the flat
    # component/manufacturing 2-way split when both are present.
    monkeypatch.setattr(storage, "get_blueprint_for_product", lambda type_id: (500, 11, 1.0))  # activity_id 11 = Reaction
    cfg = ProductionConfig()
    cost_indices = {
        "component": {"reaction": 0.05},  # flat split - must be ignored, not used
        "category:Reactions": {"reaction": 0.20},
    }

    _, _, job_cost_rate = _activity_mods("Reaction", type_id=1, cfg=cfg, cost_indices=cost_indices, blueprint_id=2)

    expected = 0.20 * 1.0 + cfg.facility_tax_rate + SCC_SURCHARGE_RATE  # cost_mult=1.0, default "Citadel" structure
    assert round(job_cost_rate, 6) == round(expected, 6)


def test_job_cost_rate_falls_back_to_flat_split_when_category_has_no_index(monkeypatch):
    # cost_indices carries *some* "category:" entry (so the lookup fires),
    # but not one for *this* item's own category - must still fall back to
    # the flat component/manufacturing split, not silently drop to the
    # ACTIVITY_MODS default while a perfectly good flat index sits right there.
    monkeypatch.setattr(storage, "get_blueprint_for_product", lambda type_id: (500, 11, 1.0))
    cfg = ProductionConfig()
    cost_indices = {
        "component": {"reaction": 0.05},
        "category:Capital Components": {"manufacturing": 0.30},  # a different category
    }

    _, _, job_cost_rate = _activity_mods("Reaction", type_id=1, cfg=cfg, cost_indices=cost_indices, blueprint_id=2)

    expected = 0.05 * 1.0 + cfg.facility_tax_rate + SCC_SURCHARGE_RATE
    assert round(job_cost_rate, 6) == round(expected, 6)


def test_job_cost_rate_skips_job_category_lookup_when_no_category_entries_present(monkeypatch):
    # Efficiency/tenant-safety guard: job_category(type_id) re-derives
    # classify_activity, a real storage-backed call - must not even be
    # attempted when cost_indices has no "category:" entries at all (the
    # overwhelming majority of call sites, including every test in this file
    # that passes cost_indices={} with no tenant context set up).
    def _boom(type_id):
        raise AssertionError("must not call storage.get_blueprint_for_product when no category entries exist")
    monkeypatch.setattr(storage, "get_blueprint_for_product", _boom)
    cfg = ProductionConfig()

    material_mult, time_mult, job_cost_rate = _activity_mods(
        "Reaction", type_id=1, cfg=cfg, cost_indices={"component": {"reaction": 0.05}}, blueprint_id=2)

    expected = 0.05 * 1.0 + cfg.facility_tax_rate + SCC_SURCHARGE_RATE
    assert round(job_cost_rate, 6) == round(expected, 6)


def test_job_cost_rate_manual_override_wins_over_category_index(monkeypatch):
    # Confirmed with the user 2026-08-27: a manual override always wins,
    # even over the per-category system index (the previous highest
    # priority) - not just a tiebreaker against the flat split.
    monkeypatch.setattr(storage, "get_blueprint_for_product", lambda type_id: (500, 11, 1.0))  # Reaction
    cfg = ProductionConfig(reaction_cost_index_override=0.42)
    cost_indices = {"category:Reactions": {"reaction": 0.20}}

    _, _, job_cost_rate = _activity_mods("Reaction", type_id=1, cfg=cfg, cost_indices=cost_indices, blueprint_id=2)

    expected = 0.42 * 1.0 + cfg.facility_tax_rate + SCC_SURCHARGE_RATE
    assert round(job_cost_rate, 6) == round(expected, 6)


def test_job_cost_rate_manual_override_works_with_no_system_configured_at_all(monkeypatch):
    # The whole point of an override is to work even without picking a
    # system in Settings - empty cost_indices, no category entries.
    cfg = ProductionConfig(reaction_cost_index_override=0.33)

    _, _, job_cost_rate = _activity_mods("Reaction", type_id=1, cfg=cfg, cost_indices={}, blueprint_id=2)

    expected = 0.33 * 1.0 + cfg.facility_tax_rate + SCC_SURCHARGE_RATE
    assert round(job_cost_rate, 6) == round(expected, 6)


def test_job_cost_rate_component_and_reaction_overrides_are_not_mixed_up(monkeypatch):
    # The "component" profile feeds two genuinely different rates - a
    # Reaction job must use reaction_cost_index_override, a Tech I/II
    # component-group job must use component_cost_index_override, even
    # though both resolve to the same "component" system_profile bucket.
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: (type_id, 334, "Fernite Plate", 0.01, 1, 1, 0, None))
    cfg = ProductionConfig(reaction_cost_index_override=0.11, component_cost_index_override=0.22)

    _, _, reaction_rate = _activity_mods("Reaction", type_id=1, cfg=cfg, cost_indices={}, blueprint_id=2)
    _, _, component_rate = _activity_mods("Tech I", type_id=1, cfg=cfg, cost_indices={}, blueprint_id=None)

    assert round(reaction_rate, 6) == round(0.11 * 1.0 + cfg.facility_tax_rate + SCC_SURCHARGE_RATE, 6)
    assert round(component_rate, 6) == round(0.22 * 1.0 + cfg.facility_tax_rate + SCC_SURCHARGE_RATE, 6)


def test_job_cost_rate_per_category_override_wins_over_flat_manual_override(monkeypatch):
    # Confirmed with the user 2026-09-16: a per-category override (Logistik,
    # storage.job_category_cost_index_overrides) is strictly finer-grained
    # than the flat reaction_/component_/manufacturing_cost_index_override
    # fields, so it must win over one even when both are set - a more
    # specific value should always beat a broader one, same reasoning
    # test_job_cost_rate_manual_override_wins_over_category_index already
    # established for override-over-live-system-lookup.
    monkeypatch.setattr(storage, "get_blueprint_for_product", lambda type_id: (500, 11, 1.0))  # Reaction
    cfg = ProductionConfig(reaction_cost_index_override=0.42)
    cost_indices = {"override:Reactions": 0.55}

    _, _, job_cost_rate = _activity_mods("Reaction", type_id=1, cfg=cfg, cost_indices=cost_indices, blueprint_id=2)

    expected = 0.55 * 1.0 + cfg.facility_tax_rate + SCC_SURCHARGE_RATE
    assert round(job_cost_rate, 6) == round(expected, 6)


def test_job_cost_rate_per_category_override_wins_over_category_system_index(monkeypatch):
    monkeypatch.setattr(storage, "get_blueprint_for_product", lambda type_id: (500, 11, 1.0))
    cfg = ProductionConfig()
    cost_indices = {"category:Reactions": {"reaction": 0.20}, "override:Reactions": 0.55}

    _, _, job_cost_rate = _activity_mods("Reaction", type_id=1, cfg=cfg, cost_indices=cost_indices, blueprint_id=2)

    expected = 0.55 * 1.0 + cfg.facility_tax_rate + SCC_SURCHARGE_RATE
    assert round(job_cost_rate, 6) == round(expected, 6)


def test_job_cost_rate_falls_back_to_flat_override_when_no_matching_category_override(monkeypatch):
    # An "override:" entry exists, but for a *different* category than this
    # item's own - must fall through to the flat manual override, same
    # "some entries exist but not for me" fallback behavior the category-
    # system-index lookup already has.
    monkeypatch.setattr(storage, "get_blueprint_for_product", lambda type_id: (500, 11, 1.0))
    cfg = ProductionConfig(reaction_cost_index_override=0.42)
    cost_indices = {"override:Capital Components": 0.55}  # a different category

    _, _, job_cost_rate = _activity_mods("Reaction", type_id=1, cfg=cfg, cost_indices=cost_indices, blueprint_id=2)

    expected = 0.42 * 1.0 + cfg.facility_tax_rate + SCC_SURCHARGE_RATE
    assert round(job_cost_rate, 6) == round(expected, 6)


def test_job_cost_rate_job_category_lookup_fires_for_override_only_entries_too(monkeypatch):
    # The cheap-call-sites guard (see test_job_cost_rate_skips_job_category_
    # lookup_when_no_category_entries_present) must also fire for "override:"
    # entries, not just "category:" ones - regression guard against a narrower
    # check that only looked for the "category:" prefix.
    monkeypatch.setattr(storage, "get_blueprint_for_product", lambda type_id: (500, 11, 1.0))
    cfg = ProductionConfig()
    cost_indices = {"override:Reactions": 0.55}  # no "category:" entry at all

    _, _, job_cost_rate = _activity_mods("Reaction", type_id=1, cfg=cfg, cost_indices=cost_indices, blueprint_id=2)

    expected = 0.55 * 1.0 + cfg.facility_tax_rate + SCC_SURCHARGE_RATE
    assert round(job_cost_rate, 6) == round(expected, 6)


def test_job_cost_rate_manufacturing_override_applies_to_non_component_items(monkeypatch):
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: (type_id, 999, "Some Ship", 0.01, 1, 1, 0, None))
    cfg = ProductionConfig(manufacturing_cost_index_override=0.07)

    _, _, job_cost_rate = _activity_mods("Tech I", type_id=1, cfg=cfg, cost_indices={}, blueprint_id=None)

    expected = 0.07 * 1.0 + cfg.facility_tax_rate + SCC_SURCHARGE_RATE
    assert round(job_cost_rate, 6) == round(expected, 6)


# ----------------------------------------------------- _structural_material_closure
def _fake_classify_activity(blueprints: dict[int, tuple]):
    """blueprints: {type_id: (blueprint_id, activity_id, product_qty)} - a
    type_id absent from this dict has no blueprint (a leaf/Buy-only item)."""
    def _classify(type_id):
        bp = blueprints.get(type_id)
        return ("Tech I" if bp else "Buy"), bp
    return _classify


def test_structural_material_closure_walks_multiple_levels_and_stops_at_no_blueprint_leaf(monkeypatch):
    monkeypatch.setattr(engine, "classify_activity", _fake_classify_activity({
        100: (1000, 1, 1.0),  # -> materials 200, 201
        200: (1002, 1, 1.0),  # -> material 300
        # 201, 300 have no blueprint - leaves
    }))
    materials = {(1000, 1): [(200, 5.0), (201, 3.0)], (1002, 1): [(300, 1.0)]}
    monkeypatch.setattr(storage, "get_blueprint_materials", lambda bp_id, activity_id: materials[(bp_id, activity_id)])

    result = _structural_material_closure([100])

    assert result == {100, 200, 201, 300}


def test_structural_material_closure_visits_a_shared_material_only_once(monkeypatch):
    # 100 and 400 both need 300 - a real, common BOM shape (shared base
    # mineral/component) - classify_activity must only be asked about 300
    # once, not once per parent that reaches it.
    classify_calls: list[int] = []
    classify = _fake_classify_activity({
        100: (1000, 1, 1.0),  # -> material 300
        400: (1004, 1, 1.0),  # -> material 300
    })

    def _tracking_classify(type_id):
        classify_calls.append(type_id)
        return classify(type_id)
    monkeypatch.setattr(engine, "classify_activity", _tracking_classify)
    materials = {(1000, 1): [(300, 1.0)], (1004, 1): [(300, 1.0)]}
    monkeypatch.setattr(storage, "get_blueprint_materials", lambda bp_id, activity_id: materials[(bp_id, activity_id)])

    result = _structural_material_closure([100, 400])

    assert result == {100, 400, 300}
    assert classify_calls.count(300) == 1


def test_structural_material_closure_includes_invention_inputs(monkeypatch):
    # A Tech III hull (100, blueprint 1000) invented from two relic grades
    # (500, 501): datacores, decryptors and the relics are not blueprint
    # materials but must be priced too, or every invention cost reads 0.
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: (
        ("Tech II", (1000, 1, 1.0)) if type_id == 100 else ("Input", None)))
    monkeypatch.setattr(storage, "get_blueprint_materials", lambda bp_id, activity_id: [(200, 5.0)])
    monkeypatch.setattr(storage, "find_invention_recipe_candidates_by_product_type_id",
                        lambda bp_id: (500, 501) if bp_id == 1000 else ())
    monkeypatch.setattr(storage, "get_invention_recipe",
                        lambda source_id, product_type_id=None: {"datacores": [(600, 3), (601, 3)]})
    monkeypatch.setattr(storage, "get_type_category", lambda type_id: engine.ANCIENT_RELIC_CATEGORY_ID)

    result = _structural_material_closure([100])

    decryptor_ids = {d.type_id for d in engine.DECRYPTORS.values() if d.type_id}
    assert {100, 200, 500, 501, 600, 601} | decryptor_ids <= result


def test_structural_material_closure_includes_reaction_formula_and_alchemy(monkeypatch):
    # The normal formula and the Unrefined alchemy formula are not blueprint
    # materials. The capacity solver buys a missing formula and prices
    # alchemy inputs from this set; leaving them out forces both to zero.
    def _classify(type_id):
        if type_id == 100:
            return ("Reaction", (1000, 11, 200.0))
        if type_id == 300:
            return ("Reaction", (3000, 11, 1.0))
        return ("Buy", None)

    materials = {
        (1000, 11): [(200, 100.0)],
        (1001, 11): [(300, 50.0)],
        (3000, 11): [(400, 1.0)],
    }
    monkeypatch.setattr(engine, "classify_activity", _classify)
    monkeypatch.setattr(storage, "get_blueprint_materials",
                        lambda bp_id, activity_id: materials.get((bp_id, activity_id), []))
    monkeypatch.setattr(engine, "find_alchemy_alternative", lambda type_id: (
        (1001, 11, 1.0), 500, [(100, 19.0), (600, 5.0)]
    ) if type_id == 100 else None)

    result = _structural_material_closure([100])

    assert {100, 200, 1000, 1001, 300, 400, 500, 600} <= result


def test_structural_material_closure_capped_at_max_depth(monkeypatch):
    # A chain deeper than MAX_DEPTH (10) - the walk must stop instead of
    # recursing forever (a real EVE BOM never legitimately goes this deep;
    # this only happens for a bad/circular blueprint reference).
    chain_length = 15
    blueprints = {i: (i * 10, 1, 1.0) for i in range(chain_length)}  # 0 needs 1, 1 needs 2, ...
    monkeypatch.setattr(engine, "classify_activity", _fake_classify_activity(blueprints))
    materials = {(i * 10, 1): [(i + 1, 1.0)] for i in range(chain_length - 1)}
    monkeypatch.setattr(storage, "get_blueprint_materials", lambda bp_id, activity_id: materials.get((bp_id, activity_id), []))

    result = _structural_material_closure([0])

    assert len(result) <= engine.MAX_DEPTH + 1  # seed depth + MAX_DEPTH more levels, never the full 15-item chain
    assert chain_length - 1 not in result  # the deepest item is never reached


def test_plan_context_populates_category_cost_indices_sharing_fetches_by_system(monkeypatch):
    # GitHub issue #12: _PlanContext.cost_indices gains one "category:<name>"
    # entry per Logistik category with a resolved system - two categories
    # sharing the same system must only trigger one ESI fetch for it.
    from eve_trader import esi_client as esi_client_module
    from eve_trader import goonmetrics_client as goonmetrics_client_module
    from eve_trader.production import pricing as pricing_module

    monkeypatch.setattr(storage, "load_stock_targets", lambda: [])
    monkeypatch.setattr(storage, "load_manual_stock", lambda: {})
    monkeypatch.setattr(storage, "load_manual_build_buy", lambda: {})
    monkeypatch.setattr(storage, "load_selected_decryptors", lambda: {})
    monkeypatch.setattr(storage, "load_category_system_ids",
                         lambda: {"Reactions": 30000142, "Capital Components": 30000142, "Equipment": 30000144})
    monkeypatch.setattr(storage, "load_category_cost_index_overrides", lambda: {})
    monkeypatch.setattr(storage, "load_manual_blueprint_me_te_overrides", lambda: [])
    monkeypatch.setattr(pricing_module, "home_prices", lambda cfg, type_ids: {})
    monkeypatch.setattr(pricing_module, "jita_prices", lambda type_ids, *a, **k: {})
    monkeypatch.setattr(goonmetrics_client_module.GoonmetricsClient, "__init__", lambda self: None)
    monkeypatch.setattr(esi_client_module.ESIClient, "__init__", lambda self: None)
    monkeypatch.setattr(esi_client_module.ESIClient, "get_adjusted_prices", lambda self: {})

    fetch_calls = []
    def fake_indices_for(client, system_id):
        fetch_calls.append(system_id)
        if system_id is None:
            return {}
        return {"manufacturing": 0.10 * system_id / 30000142, "reaction": 0.05}
    monkeypatch.setattr(pricing_module, "system_cost_indices_for", fake_indices_for)

    cfg = ProductionConfig(component_system_id=None, manufacturing_system_id=None)
    ctx = engine._PlanContext(cfg)

    real_system_fetches = sorted(s for s in fetch_calls if s is not None)
    assert real_system_fetches == [30000142, 30000144]  # one fetch per distinct system, not per category
    assert ctx.cost_indices["category:Reactions"] == ctx.cost_indices["category:Capital Components"]
    assert ctx.cost_indices["category:Equipment"] != ctx.cost_indices["category:Reactions"]


def test_plan_context_home_prices_exclude_a_live_confirmed_empty_market(monkeypatch):
    # End-to-end regression test for the reported bug (2026-08-26): a stock
    # target whose real C-J market has zero sell orders right now must not
    # show up priced at ctx.home, even if some other source (Goonmetrics)
    # would have reported a stale nonzero price.
    from eve_trader import esi_client as esi_client_module
    from eve_trader.esi_client import OrderStats
    from eve_trader.production import esi_sync as esi_sync_module

    monkeypatch.setattr(storage, "load_stock_targets", lambda: [(587, "Rifter", 1.0, None, None)])
    monkeypatch.setattr(storage, "load_manual_stock", lambda: {})
    monkeypatch.setattr(storage, "load_manual_build_buy", lambda: {})
    monkeypatch.setattr(storage, "load_selected_decryptors", lambda: {})
    monkeypatch.setattr(storage, "load_category_system_ids", lambda: {})
    monkeypatch.setattr(storage, "load_category_cost_index_overrides", lambda: {})
    monkeypatch.setattr(storage, "load_manual_blueprint_me_te_overrides", lambda: [])
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Buy", None))  # no blueprint - closure is just {587}

    monkeypatch.setattr(esi_sync_module, "list_capability_characters", lambda capability_key: [("esi:1", 1, "TestChar")])
    monkeypatch.setattr(esi_client_module.ESIClient, "structure_order_stats_bulk",
                         lambda self, location_id, type_ids, auth_role: {
                             587: OrderStats(sell_percentile=None, sell_volume=0.0, buy_percentile=None, buy_volume=0.0),
                         })
    monkeypatch.setattr(esi_client_module.ESIClient, "region_order_stats_bulk", lambda self, region_id, type_ids: {
        587: OrderStats(sell_percentile=100.0, sell_volume=5.0, buy_percentile=90.0, buy_volume=3.0),
    })
    monkeypatch.setattr(esi_client_module.ESIClient, "get_adjusted_prices", lambda self: {})

    cfg = ProductionConfig(component_system_id=None, manufacturing_system_id=None,
                            home_market="c-j6mt", home_location_id=1049588174021)
    ctx = engine._PlanContext(cfg)

    assert ctx.home[587].sell == 0.0
    assert ctx.jita[587].sell == 100.0


def test_reaction_te_rig_applies(monkeypatch):
    # Confirmed real bug: reactor Time Efficiency rigs are a real EVE item
    # (e.g. "Standup M-Set Composite Reactor Time Efficiency I/II") - this
    # used to be hard-coded to assume no such rig exists and always skip the
    # rig's TE bonus for reactions. A T2 TE rig (te_bonus=0.24) in a nullsec
    # system (is_reaction security multiplier 1.1x) must now measurably
    # reduce time even though the Athanor itself has no reaction-duration
    # structure bonus of its own.
    monkeypatch.setattr(storage, "get_system_security", lambda system_id: -0.5)  # nullsec
    # reactions_skill_level=0 isolates this test from the (unrelated)
    # job-time skill bonus - see _skill_time_mult - so the assertion below
    # stays purely about the rig/structure math it was written to check.
    cfg = ProductionConfig(reaction_structure_type="Athanor (M Refinery)", reaction_rig_tier="T2-Rig",
                            reactions_skill_level=0)

    _, time_mult, _ = _activity_mods("Reaction", type_id=1, cfg=cfg, cost_indices={}, blueprint_id=None)
    # Athanor has no reaction-duration structure bonus of its own
    # (te_multiplier=1.00, confirmed 2026-08-18 - see constants.py) - the rig
    # alone must still measurably reduce time.
    assert time_mult < 0.90
    assert round(time_mult, 5) == round(1.00 * (1 - 0.24 * 1.1), 5)


def test_skill_time_mult_matches_confirmed_live_reaction_example(monkeypatch):
    # Confirmed real gap (2026-09-27): _activity_mods/_tech_ii_mods never
    # modeled any character-skill (or implant) time bonus at all. This
    # reproduces the exact "Job Duration Modifiers" panel of a real reaction
    # job (Crystalline Carbonide Armor Plate Blueprint 17323) with Industry/
    # Advanced Industry/Molecular Engineering all trained to level 5: the
    # game showed "Skills and Implants -35.4%", i.e. a 0.646 multiplier.
    monkeypatch.setattr(storage, "get_blueprint_skills", lambda bp_id, activity_id: [(11529, 3)])  # Molecular Eng.
    cfg = ProductionConfig(industry_skill_level=5, advanced_industry_skill_level=5, specialist_skill_level=5)

    mult = _skill_time_mult(is_reaction=False, blueprint_id=17323, cfg=cfg)

    assert round(mult, 6) == 0.646


def test_skill_time_mult_reaction_uses_reactions_skill_not_industry(monkeypatch):
    # A Reaction job must use the Reactions skill alone (-4%/level) - Industry/
    # Advanced Industry never apply, and there is no "Advanced Reactions" time
    # skill (Mass Reactions/Advanced Mass Reactions are job-slot skills only).
    monkeypatch.setattr(storage, "get_blueprint_skills", lambda bp_id, activity_id: [])
    cfg = ProductionConfig(reactions_skill_level=5, industry_skill_level=5, advanced_industry_skill_level=5)

    mult = _skill_time_mult(is_reaction=True, blueprint_id=1, cfg=cfg)

    assert round(mult, 4) == 0.80  # 1 - 4%*5, Industry/Advanced Industry ignored


def test_skill_time_mult_ignores_specialist_skill_the_blueprint_does_not_require():
    # A blueprint whose industryActivitySkills.csv row lists no "specialist"
    # skill (constants.SPECIALIST_TIME_SKILLS) must not get that discount,
    # even with a nonzero specialist_skill_level configured - it only applies
    # to a blueprint that actually requires one (storage.get_blueprint_skills).
    cfg = ProductionConfig(industry_skill_level=0, advanced_industry_skill_level=0, specialist_skill_level=5)

    mult = _skill_time_mult(is_reaction=False, blueprint_id=None, cfg=cfg)

    assert mult == 1.0


def test_reaction_rig_security_multiplier_uses_refinery_table_not_engineering_complex_table():
    # Confirmed real bug: reaction/refinery rigs use a *different* security
    # scaling table than Engineering Complex rigs (no highsec case at all -
    # reactor rigs are hard-banned there since reactions can't run in
    # highsec; 1x lowsec; 1.1x null/wormhole) - verified against EVE Ref
    # dogma attributes on the real reactor TE rig items. Engineering Complex
    # rigs keep the well-known 1x/1.9x/2.1x table.
    assert rig_security_multiplier(0.9, is_reaction=False) == 1.0
    assert rig_security_multiplier(0.3, is_reaction=False) == 1.9
    assert rig_security_multiplier(-0.2, is_reaction=False) == 2.1

    assert rig_security_multiplier(0.9, is_reaction=True) == 1.0
    assert rig_security_multiplier(0.3, is_reaction=True) == 1.0
    assert rig_security_multiplier(-0.2, is_reaction=True) == 1.1


def test_ec_rig_security_multiplier_uses_rounded_not_raw_security():
    # Confirmed real bug: EVE classifies a system by its *rounded*, displayed
    # security status (CCP's own system-security dev docs), not the SDE's
    # raw multi-decimal true-sec. A system with raw true-sec 0.45-0.4999...
    # displays and is classified as 0.5 = highsec - the old code compared the
    # raw value directly and would have wrongly given such a system the
    # 1.9x lowsec rig bonus instead of the correct 1.0x (no bonus).
    assert rig_security_multiplier(0.45, is_reaction=False) == 1.0
    assert rig_security_multiplier(0.449, is_reaction=False) == 1.9  # rounds to 0.4, still lowsec
    assert rig_security_multiplier(0.4999, is_reaction=False) == 1.0


def _fake_quote(type_id, buy=100.0, sell=200.0):
    return CurrentPrice(type_id=type_id, updated="2026-01-01", buy=buy, sell=sell)


def test_margin_home_computes_net_of_market_fees():
    cfg = ProductionConfig(market_fees=0.05)
    home = {1: _fake_quote(1, sell=200.0)}

    # sell_price = 200 * 0.95 = 190; margin = (190 - 100) / 100 = 0.9
    assert engine.margin_home(1, 100.0, home, cfg) == pytest.approx(0.9)


def test_margin_home_none_when_no_home_sell_quote():
    cfg = ProductionConfig()
    assert engine.margin_home(1, 100.0, {}, cfg) is None


def test_margin_home_none_when_build_cost_invalid():
    cfg = ProductionConfig()
    home = {1: _fake_quote(1, sell=200.0)}

    assert engine.margin_home(1, None, home, cfg) is None
    assert engine.margin_home(1, 0.0, home, cfg) is None


def test_margin_jita_nets_fees_and_export_haul_cost(monkeypatch):
    cfg = ProductionConfig(market_fees=0.05, haul_cost_per_m3=10.0)
    jita = {1: _fake_quote(1, sell=200.0)}
    monkeypatch.setattr(engine, "_haul_volume", lambda *a, **k: 2.0)

    # sell_price = 200*0.95 - 10*2 = 190 - 20 = 170; margin = (170-100)/100 = 0.7
    assert engine.margin_jita(1, 100.0, jita, cfg) == pytest.approx(0.7)


def test_margin_jita_none_when_no_jita_sell_quote(monkeypatch):
    cfg = ProductionConfig()
    monkeypatch.setattr(engine, "_haul_volume", lambda *a, **k: 1.0)

    assert engine.margin_jita(1, 100.0, {}, cfg) is None


def test_build_margin_dispatches_to_jita_when_jita_target_set(monkeypatch):
    cfg = ProductionConfig()
    monkeypatch.setattr(engine, "margin_home", lambda *a, **k: 0.1)
    monkeypatch.setattr(engine, "margin_jita", lambda *a, **k: 0.9)

    assert engine._build_margin(1, 100.0, jita_target=5.0, home={}, jita={}, cfg=cfg) == 0.9


def test_build_margin_dispatches_to_home_when_no_jita_target(monkeypatch):
    cfg = ProductionConfig()
    monkeypatch.setattr(engine, "margin_home", lambda *a, **k: 0.1)
    monkeypatch.setattr(engine, "margin_jita", lambda *a, **k: 0.9)

    assert engine._build_margin(1, 100.0, jita_target=None, home={}, jita={}, cfg=cfg) == 0.1
    assert engine._build_margin(1, 100.0, jita_target=0.0, home={}, jita={}, cfg=cfg) == 0.1


@pg_helpers.postgres_required()
def test_item_margin_detail_passes_searched_type_id_as_extra_type_ids(monkeypatch, tenant):
    """Regression test: a Margin-page search for an item that isn't (and
    shares no materials with) any stock target - a Titan/Supercarrier being
    the real-world case that surfaced this - used to build build_cost=None
    every time, because _PlanContext's bulk price fetch only ever covered
    stock_targets' own material closure, never the searched item's. Confirmed
    live 2026-09-16 (Leviathan margin search)."""
    captured = {}

    class _CapturingPlanContext:
        def __init__(self, cfg, extra_type_ids=()):
            captured["extra_type_ids"] = list(extra_type_ids)
            self.stock_targets = []
            self.manual_stock = {}
            self.manual_overrides = {}
            self.selected_decryptors = {}
            self.home = {}
            self.jita = {}
            self.cost_indices = {}
            self.adjusted_prices = {}

    monkeypatch.setattr(engine, "_PlanContext", _CapturingPlanContext)
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Input", None))
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: None)

    engine.item_margin_detail(3514, "Leviathan", ProductionConfig())

    assert captured["extra_type_ids"] == [3514]


class _FakeGmClient:
    """Stub for GoonmetricsClient - avoids a real Goonmetrics history call in
    discover_build_candidates' second (post-margin-gate) pass. `movement_by_type`
    maps type_id -> list of daily movement values; a type_id with no entry has
    no history at all (daily_movement/potential_daily_profit both 0.0), same as
    a genuinely untraded item would."""
    def __init__(self, movement_by_type: dict[int, list[float]] | None = None):
        self.movement_by_type = movement_by_type or {}

    def price_history_chunked(self, region_id, type_ids):
        from eve_trader.goonmetrics_client import HistoryPoint
        points = []
        for type_id in type_ids:
            for m in self.movement_by_type.get(type_id, []):
                points.append(HistoryPoint(region_id=region_id, type_id=type_id, date="2026-01-01",
                                            min_price=0.0, max_price=0.0, avg_price=0.0,
                                            movement=m, num_orders=1))
        return points


class _FakePlanContext:
    """Stub for engine._PlanContext - avoids real ESI/Goonmetrics calls
    (network) for tests that only care about discover_build_candidates'
    scanning/filtering/sorting logic, not _PlanContext's own construction.
    Pre-populates a plausible (buy != sell, buy > 0) home quote for type_ids
    1-3 - discover_build_candidates now requires that before even looking at
    margin (see MAX_PLAUSIBLE_BUILD_MARGIN's buy==sell synthetic-price
    rejection), so every test needs one unless it's specifically testing
    that rejection. Accepts (and ignores) `extra_type_ids` - both
    _scan_build_candidates and _scan_ship_margins now pass every scanned
    item's own type_id through it (see their own docstrings)."""
    def __init__(self, cfg, extra_type_ids=()):
        self.stock_targets = [(1, "Already Tracked", 0, None, None)]
        self.manual_stock = {}
        self.manual_overrides = {}
        self.selected_decryptors = {}
        self.home = {tid: _fake_quote(tid) for tid in (1, 2, 3)}
        self.jita = {}
        self.cost_indices = {}
        self.adjusted_prices = {}
        self.adjusted_prices_available = True
        self.cost_indices_available = True
        self.prices_available = True
        self.price_data_stale_hours = None

    @property
    def job_costs_reliable(self):
        return self.adjusted_prices_available and self.cost_indices_available


@pg_helpers.postgres_required()
def test_discover_build_candidates_skips_existing_stock_targets(monkeypatch, tenant):
    monkeypatch.setattr(engine, "_PlanContext", _FakePlanContext)
    monkeypatch.setattr(storage, "load_sde_types_with_market_group", lambda: [
        (1, "Already Tracked", 1.0, 100, None, 7),  # type_id 1 - already a stock target, must be skipped
        (2, "New Widget", 1.0, 100, None, 7),
    ])
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Tech I", (999, 1, 1.0)))
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 100.0)
    monkeypatch.setattr(engine, "_build_margin", lambda *a, **k: 0.5)

    cfg = ProductionConfig(min_margin=0.15)
    results = engine.discover_build_candidates(cfg, client=_FakeGmClient())

    assert [r["type_id"] for r in results] == [2]


@pg_helpers.postgres_required()
def test_scan_build_candidates_passes_manufacturable_type_ids_as_extra_type_ids(monkeypatch, tenant):
    """Regression test for the same root cause item_margin_detail's own
    regression test covers: _scan_build_candidates used to build
    _PlanContext with no extra_type_ids, so a genuinely new candidate (not
    itself a sub-material of an existing stock target) could never get a
    home/Jita quote here at all - Discover Build Candidates could in
    practice only ever surface candidates that doubled as an existing stock
    target's own sub-material. Only manufacturable items (a real blueprint)
    should be passed through, not literally every scanned SDE row."""
    captured = {}

    class _CapturingPlanContext(_FakePlanContext):
        def __init__(self, cfg, extra_type_ids=()):
            captured["extra_type_ids"] = list(extra_type_ids)
            super().__init__(cfg, extra_type_ids)

    monkeypatch.setattr(engine, "_PlanContext", _CapturingPlanContext)
    monkeypatch.setattr(storage, "load_sde_types_with_market_group", lambda: [
        (1, "Buildable Widget", 1.0, 100, None, 7),
        (2, "Another Buildable Widget", 1.0, 100, None, 7),
        (3, "Raw Ore", 1.0, 100, None, 7),  # no blueprint - must be excluded
    ])
    monkeypatch.setattr(engine, "classify_activity",
                         lambda type_id: ("Tech I", (999, 1, 1.0)) if type_id != 3 else ("Input", None))
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 100.0)
    monkeypatch.setattr(engine, "_build_margin", lambda *a, **k: 0.5)

    engine.discover_build_candidates(ProductionConfig(min_margin=0.15), client=_FakeGmClient())

    assert sorted(captured["extra_type_ids"]) == [1, 2]


@pg_helpers.postgres_required()
def test_discover_build_candidates_skips_non_manufacturable_items(monkeypatch, tenant):
    monkeypatch.setattr(engine, "_PlanContext", _FakePlanContext)
    monkeypatch.setattr(storage, "load_sde_types_with_market_group", lambda: [
        (2, "Raw Ore", 1.0, 100, None, 7),
    ])
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Input", None))  # no blueprint at all

    results = engine.discover_build_candidates(ProductionConfig())

    assert results == []


@pg_helpers.postgres_required()
def test_discover_build_candidates_reports_progress_when_callback_given(monkeypatch, tenant):
    monkeypatch.setattr(engine, "_PlanContext", _FakePlanContext)
    monkeypatch.setattr(storage, "load_sde_types_with_market_group", lambda: [
        (2, "New Widget", 1.0, 100, None, 7),
        (3, "Another Widget", 1.0, 100, None, 7),
    ])
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Tech I", (999, 1, 1.0)))
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 100.0)
    monkeypatch.setattr(engine, "_build_margin", lambda *a, **k: 0.5)

    calls = []
    engine.discover_build_candidates(ProductionConfig(min_margin=0.15), client=_FakeGmClient(),
                                      progress_callback=calls.append)

    # First call at i=0 (batch 1/1, only 2 items against the 1000-item batch
    # size) and a final call once the scan (incl. alchemy/movement lookups)
    # is fully done, both reporting the same total_batches.
    assert len(calls) >= 2
    assert all(c["total_batches"] == 1 for c in calls)
    assert calls[0]["batch"] == 1
    assert calls[-1]["batch"] == 1


@pg_helpers.postgres_required()
def test_discover_build_candidates_no_progress_callback_by_default(monkeypatch, tenant):
    """Regression guard: omitting progress_callback (the plain in-process
    call shape, unchanged since before this feature existed) must not try
    to call anything - no crash, no callback invocations."""
    monkeypatch.setattr(engine, "_PlanContext", _FakePlanContext)
    monkeypatch.setattr(storage, "load_sde_types_with_market_group", lambda: [
        (2, "New Widget", 1.0, 100, None, 7),
    ])
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Tech I", (999, 1, 1.0)))
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 100.0)
    monkeypatch.setattr(engine, "_build_margin", lambda *a, **k: 0.5)

    results = engine.discover_build_candidates(ProductionConfig(min_margin=0.15), client=_FakeGmClient())

    assert [r["type_id"] for r in results] == [2]


@pg_helpers.postgres_required()
def test_discover_build_candidates_rejects_buy_equals_sell_as_synthetic_price(monkeypatch, tenant):
    # Confirmed live: 'Racket' Light Neutron Blaster I showed buy=sell=
    # 689083.36 to the ISK - a real independent buy-side/sell-side order
    # book essentially never coincides exactly, so this is treated as a
    # synthetic/fallback price (no real market for this item), not a
    # genuine live quote.
    class FakeContextWithDegeneratePrice(_FakePlanContext):
        def __init__(self, cfg, extra_type_ids=()):
            super().__init__(cfg, extra_type_ids)
            self.home = {2: _fake_quote(2, buy=100.0, sell=100.0)}  # buy == sell

    monkeypatch.setattr(engine, "_PlanContext", FakeContextWithDegeneratePrice)
    monkeypatch.setattr(storage, "load_sde_types_with_market_group", lambda: [
        (2, "Suspicious Item", 1.0, 100, None, 7),
    ])
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Tech I", (999, 1, 1.0)))
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 50.0)
    monkeypatch.setattr(engine, "_build_margin", lambda *a, **k: 0.5)

    results = engine.discover_build_candidates(ProductionConfig(min_margin=0.15))

    assert results == []


@pg_helpers.postgres_required()
def test_discover_build_candidates_applies_min_margin_gate(monkeypatch, tenant):
    monkeypatch.setattr(engine, "_PlanContext", _FakePlanContext)
    monkeypatch.setattr(storage, "load_sde_types_with_market_group", lambda: [
        (2, "Marginal Widget", 1.0, 100, None, 7),
    ])
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Tech I", (999, 1, 1.0)))
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 100.0)
    monkeypatch.setattr(engine, "_build_margin", lambda *a, **k: 0.05)  # below min_margin

    results = engine.discover_build_candidates(ProductionConfig(min_margin=0.15))

    assert results == []


@pg_helpers.postgres_required()
def test_discover_build_candidates_rejects_implausibly_high_margins(monkeypatch, tenant):
    # Confirmed real CCP SDE data quirk: reward/event ships (Gnosis, Praxis,
    # Sunesis, Metamorphosis) have a real published blueprint with a
    # vestigial 1-material placeholder list, producing a nonsensical
    # near-zero build cost and a billions-of-percent margin - must be
    # filtered out, not ranked #1.
    monkeypatch.setattr(engine, "_PlanContext", _FakePlanContext)
    monkeypatch.setattr(storage, "load_sde_types_with_market_group", lambda: [
        (2, "Vestigial Placeholder Ship", 1.0, 100, None, 6),
        (3, "Genuine Opportunity", 1.0, 100, None, 7),
    ])
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Tech I", (999, 1, 1.0)))
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 100.0)
    margins = {2: 50000.0, 3: 0.35}  # item 2: absurd (5,000,000%), item 3: a real, plausible 35%
    monkeypatch.setattr(engine, "_build_margin", lambda type_id, *a, **k: margins[type_id])

    results = engine.discover_build_candidates(ProductionConfig(min_margin=0.15), client=_FakeGmClient())

    assert [r["type_id"] for r in results] == [3]


def test_build_material_tree_recurses_until_a_bought_leaf(monkeypatch):
    sde_types = {1: (1, 1, "Widget", 1.0, 1, None, None), 2: (2, 1, "Raw Mineral", 1.0, 1, None, None)}
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: sde_types.get(type_id))

    def fake_classify(type_id):
        if type_id == 1:
            return ("Tech I", (10, 1, 1))  # blueprint_id=10, activity_id=1, 1 unit/run
        return ("Input", None)  # type 2 has no blueprint - a bought leaf
    monkeypatch.setattr(engine, "classify_activity", fake_classify)
    monkeypatch.setattr(engine, "_activity_mods", lambda *a, **k: (1.0, 1.0, 0.0))  # no ME reduction
    monkeypatch.setattr(storage, "get_blueprint_materials", lambda bp_id, activity_id: [(2, 5.0)])

    tree = engine.build_material_tree(1, quantity=3, cfg=ProductionConfig(), home={}, jita={},
                                       selected_decryptors={}, t2_memo={})

    assert tree["type_id"] == 1
    assert tree["type_name"] == "Widget"
    assert tree["quantity"] == 3
    assert tree["activity"] == "Tech I"
    assert len(tree["children"]) == 1
    child = tree["children"][0]
    assert child["type_id"] == 2
    assert child["type_name"] == "Raw Mineral"
    assert child["activity"] == "Buy"
    assert child["quantity"] == 15  # 3 runs * 5 base_qty, no ME reduction
    assert child["children"] == []


@pg_helpers.postgres_required()
def test_discover_build_candidates_sorts_by_potential_daily_profit_not_margin(monkeypatch, tenant):
    # Confirmed with the user: margin alone isn't a useful ranking - a huge
    # margin nobody actually trades is worthless. Item 3 has the higher raw
    # margin (80% vs 20%) but zero observed market movement (nobody's buying
    # it); item 2's lower margin still beats it once real daily liquidity is
    # factored in - it must rank first, not item 3.
    monkeypatch.setattr(engine, "_PlanContext", _FakePlanContext)
    monkeypatch.setattr(storage, "load_sde_types_with_market_group", lambda: [
        (2, "Modest Margin, Liquid", 1.0, 100, None, 7),
        (3, "High Margin, Illiquid", 1.0, 100, None, 7),
    ])
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Tech I", (999, 1, 1.0)))
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 100.0)
    margins = {2: 0.20, 3: 0.80}
    monkeypatch.setattr(engine, "_build_margin", lambda type_id, *a, **k: margins[type_id])
    client = _FakeGmClient({2: [50000.0, 60000.0]})  # item 3 has no history at all -> 0 movement

    results = engine.discover_build_candidates(ProductionConfig(min_margin=0.15), client=client)

    assert [r["type_id"] for r in results] == [2, 3]
    assert results[0]["potential_daily_profit"] > 0
    assert results[1]["potential_daily_profit"] == 0.0
    assert results[1]["margin"] > results[0]["margin"]  # the raw margin ranking would have gotten this backwards


@pg_helpers.postgres_required()
def test_discover_build_candidates_computes_potential_daily_profit_from_movement_and_margin(monkeypatch, tenant):
    monkeypatch.setattr(engine, "_PlanContext", _FakePlanContext)
    monkeypatch.setattr(storage, "load_sde_types_with_market_group", lambda: [
        (2, "Widget", 1.0, 100, None, 7),
    ])
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Tech I", (999, 1, 1.0)))
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 100.0)
    monkeypatch.setattr(engine, "_build_margin", lambda *a, **k: 0.5)  # 50%
    client = _FakeGmClient({2: [1000.0, 2000.0, 3000.0]})  # avg movement = 2000.0 units/day

    results = engine.discover_build_candidates(ProductionConfig(min_margin=0.15), client=client)

    assert results[0]["daily_movement"] == 2000.0
    # potential_daily_profit = daily_movement (units) * margin * build_cost = 2000 * 0.5 * 100
    assert round(results[0]["potential_daily_profit"], 6) == 100000.0


@pg_helpers.postgres_required()
def test_discover_build_candidates_applies_min_daily_profit_gate(monkeypatch, tenant):
    monkeypatch.setattr(engine, "_PlanContext", _FakePlanContext)
    monkeypatch.setattr(storage, "load_sde_types_with_market_group", lambda: [
        (2, "Untraded Widget", 1.0, 100, None, 7),
    ])
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Tech I", (999, 1, 1.0)))
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 100.0)
    monkeypatch.setattr(engine, "_build_margin", lambda *a, **k: 0.5)  # clears min_margin easily
    client = _FakeGmClient({})  # no trading history at all -> potential_daily_profit == 0.0

    cfg = ProductionConfig(min_margin=0.15, min_daily_profit=1.0)  # requires > 0
    results = engine.discover_build_candidates(cfg, client=client)

    assert results == []


@pg_helpers.postgres_required()
def test_discover_build_candidates_reuses_cache_within_ttl(monkeypatch, tenant):
    monkeypatch.setattr(engine, "_PlanContext", _FakePlanContext)
    scan_calls = []
    monkeypatch.setattr(storage, "load_sde_types_with_market_group", lambda: (
        scan_calls.append(1),
        [(2, "Widget", 1.0, 100, None, 7)],
    )[1])
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Tech I", (999, 1, 1.0)))
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 100.0)
    monkeypatch.setattr(engine, "_build_margin", lambda *a, **k: 0.5)
    cfg = ProductionConfig(min_margin=0.15)

    first = engine.discover_build_candidates(cfg, client=_FakeGmClient())
    # Second call, even with completely different (would-be) monkeypatched
    # results, must reuse the cache from the first call instead of re-scanning.
    monkeypatch.setattr(storage, "load_sde_types_with_market_group", lambda: (_ for _ in ()).throw(
        AssertionError("should not re-scan - cache should have been reused")))
    second = engine.discover_build_candidates(cfg, client=_FakeGmClient())

    assert scan_calls == [1]  # only the first call actually scanned
    assert second == first


@pg_helpers.postgres_required()
def test_discover_build_candidates_top_n_slices_the_cached_list(monkeypatch, tenant):
    monkeypatch.setattr(engine, "_PlanContext", _FakePlanContext)
    monkeypatch.setattr(storage, "load_sde_types_with_market_group", lambda: [
        (2, "Widget A", 1.0, 100, None, 7),
        (3, "Widget B", 1.0, 100, None, 7),
    ])
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Tech I", (999, 1, 1.0)))
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 100.0)
    monkeypatch.setattr(engine, "_build_margin", lambda *a, **k: 0.5)
    cfg = ProductionConfig(min_margin=0.15)

    full = engine.discover_build_candidates(cfg, top_n=200, client=_FakeGmClient())
    sliced = engine.discover_build_candidates(cfg, top_n=1, client=_FakeGmClient())

    assert len(full) == 2
    assert sliced == full[:1]


@pg_helpers.postgres_required()
def test_invalidate_discover_cache_forces_a_rescan(monkeypatch, tenant):
    monkeypatch.setattr(engine, "_PlanContext", _FakePlanContext)
    scan_calls = []
    monkeypatch.setattr(storage, "load_sde_types_with_market_group", lambda: (
        scan_calls.append(1),
        [(2, "Widget", 1.0, 100, None, 7)],
    )[1])
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Tech I", (999, 1, 1.0)))
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 100.0)
    monkeypatch.setattr(engine, "_build_margin", lambda *a, **k: 0.5)
    cfg = ProductionConfig(min_margin=0.15)

    engine.discover_build_candidates(cfg, client=_FakeGmClient())
    engine.invalidate_discover_cache()
    engine.discover_build_candidates(cfg, client=_FakeGmClient())

    assert scan_calls == [1, 1]  # scanned again after invalidation


@pg_helpers.postgres_required()
def test_invalidate_discover_cache_default_only_clears_the_current_tenant(tenant_pair):
    tenant_a, tenant_b = tenant_pair
    engine._discover_cache[tenant_a] = [{"item": "a"}]
    engine._discover_cache[tenant_b] = [{"item": "b"}]

    with storage.tenant_context(tenant_a):
        engine.invalidate_discover_cache()

    assert tenant_a not in engine._discover_cache
    assert tenant_b in engine._discover_cache  # untouched


@pg_helpers.postgres_required()
def test_invalidate_discover_cache_all_tenants_clears_every_tenant(tenant_pair):
    # GitHub issue #54's own follow-up bug (found in code review of PR #70):
    # admin.do_refresh_sde() is a global, cross-tenant action - the SDE
    # blueprint/material data every tenant's cache was built from can change,
    # not just the calling admin's own. Confirmed real gap: before this,
    # invalidate_discover_cache() had no way to clear anything but the
    # calling tenant's own entry, so every other tenant kept serving stale
    # discover results for up to the full cache TTL after a global refresh.
    tenant_a, tenant_b = tenant_pair
    engine._discover_cache[tenant_a] = [{"item": "a"}]
    engine._discover_cache[tenant_b] = [{"item": "b"}]

    engine.invalidate_discover_cache(all_tenants=True)

    assert engine._discover_cache == {}


@pg_helpers.postgres_required()
def test_invalidate_ship_margin_cache_all_tenants_clears_every_tenant(tenant_pair):
    tenant_a, tenant_b = tenant_pair
    engine._ship_margin_cache[tenant_a] = [{"item": "a"}]
    engine._ship_margin_cache[tenant_b] = [{"item": "b"}]

    engine.invalidate_ship_margin_cache(all_tenants=True)

    assert engine._ship_margin_cache == {}


@pg_helpers.postgres_required()
def test_discover_build_candidates_concurrent_calls_do_not_double_scan(monkeypatch, tenant):
    # A cold cache hit by two threads at once (e.g. the background scheduler
    # and a user's own browser request landing together) must serialize on
    # _discover_cache_lock - the loser should reuse the winner's fresh cache,
    # not redundantly repeat the (slow, real-world ~19,400-item) scan itself.
    import threading
    import time as time_module

    monkeypatch.setattr(engine, "_PlanContext", _FakePlanContext)
    scan_calls = []

    def slow_load():
        scan_calls.append(1)
        time_module.sleep(0.2)  # widen the race window so both threads are mid-cache-check together
        return [(2, "Widget", 1.0, 100, None, 7)]

    monkeypatch.setattr(storage, "load_sde_types_with_market_group", slow_load)
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Tech I", (999, 1, 1.0)))
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 100.0)
    monkeypatch.setattr(engine, "_build_margin", lambda *a, **k: 0.5)
    cfg = ProductionConfig(min_margin=0.15)

    results: list = [None, None]

    def call(i):
        # contextvars (the `tenant` fixture's storage.tenant_context) don't
        # propagate to a new thread automatically (unlike asyncio tasks) -
        # each spawned thread needs its own explicit set_current_tenant,
        # using the same tenant id the main thread's `tenant` fixture set.
        with storage.tenant_context(tenant):
            results[i] = engine.discover_build_candidates(cfg, client=_FakeGmClient())

    t1 = threading.Thread(target=call, args=(0,))
    t2 = threading.Thread(target=call, args=(1,))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert scan_calls == [1]  # only one thread actually performed the scan
    assert results[0] == results[1]


@pg_helpers.postgres_required()
def test_discover_build_candidates_cache_is_isolated_per_tenant(monkeypatch, tenant_pair):
    # GitHub issue #54 (real cross-tenant data leak, found in a
    # full-codebase audit 2026-08-21): _discover_cache used to be a single
    # process-global value shared by every tenant - the first tenant to call
    # discover_build_candidates got their scan served to every other tenant
    # for up to _DISCOVER_CACHE_TTL seconds. Two different tenants calling
    # within that window must each get their own scan, never the other's.
    tenant_a, tenant_b = tenant_pair
    monkeypatch.setattr(engine, "_PlanContext", _FakePlanContext)
    scan_calls = []

    def load_sde_types():
        scan_calls.append(1)
        # A different type_name each call, so the two tenants' results are
        # trivially distinguishable - if the cache leaked, tenant B would
        # see tenant A's "Tenant A Widget" instead of its own scan.
        name = f"Tenant {'A' if len(scan_calls) == 1 else 'B'} Widget"
        return [(2, name, 1.0, 100, None, 7)]

    monkeypatch.setattr(storage, "load_sde_types_with_market_group", load_sde_types)
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Tech I", (999, 1, 1.0)))
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 100.0)
    monkeypatch.setattr(engine, "_build_margin", lambda *a, **k: 0.5)
    cfg = ProductionConfig(min_margin=0.15)

    with storage.tenant_context(tenant_a):
        result_a = engine.discover_build_candidates(cfg, client=_FakeGmClient())
    with storage.tenant_context(tenant_b):
        result_b = engine.discover_build_candidates(cfg, client=_FakeGmClient())

    assert scan_calls == [1, 1]  # each tenant triggered its own scan, neither reused the other's
    assert result_a[0]["type_name"] == "Tenant A Widget"
    assert result_b[0]["type_name"] == "Tenant B Widget"

    # Re-calling within the TTL window still correctly reuses each tenant's
    # own cache (the fix isn't "never cache", just "cache per tenant").
    with storage.tenant_context(tenant_a):
        result_a_again = engine.discover_build_candidates(cfg, client=_FakeGmClient())
    assert scan_calls == [1, 1]  # no third scan - tenant A's own cache was reused
    assert result_a_again == result_a


# ---------------------------------------------------------------------- _haul_volume
def test_haul_volume_uses_flight_volume_for_non_ship_non_module_types(monkeypatch):
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: (type_id, 1, "Tritanium", 0.01, 1, 1, 0, None))
    monkeypatch.setattr(storage, "get_type_category", lambda type_id: 4)  # Material

    assert engine._haul_volume(34, ProductionConfig()) == 0.01


def test_haul_volume_uses_packaged_volume_for_ships(monkeypatch):
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: (type_id, 25, "Rifter", 27289.0, 1, 64, 0, None))
    monkeypatch.setattr(storage, "get_type_category", lambda type_id: engine.SHIP_CATEGORY_ID)
    monkeypatch.setattr(storage, "get_cached_packaged_volume", lambda type_id: 2500.0)

    assert engine._haul_volume(587, ProductionConfig()) == 2500.0


def test_haul_volume_uses_packaged_volume_for_capital_modules(monkeypatch):
    # GitHub issue #11 (still broken after the first "shipped" fix): capital
    # modules (e.g. Capital Shield Booster I, SDE flight volume 4000) also
    # shrink when packaged (confirmed live via ESI: packaged_volume=1000) -
    # not just ships.
    monkeypatch.setattr(storage, "get_sde_type",
                         lambda type_id: (type_id, 40, "Capital Shield Booster I", 4000.0, 1, 778, 0, None))
    monkeypatch.setattr(storage, "get_type_category", lambda type_id: engine.MODULE_CATEGORY_ID)
    monkeypatch.setattr(storage, "get_cached_packaged_volume", lambda type_id: 1000.0)

    assert engine._haul_volume(20703, ProductionConfig()) == 1000.0


def test_haul_volume_looks_up_esi_once_then_caches_for_modules(monkeypatch):
    monkeypatch.setattr(storage, "get_sde_type",
                         lambda type_id: (type_id, 40, "Capital Shield Booster I", 4000.0, 1, 778, 0, None))
    monkeypatch.setattr(storage, "get_type_category", lambda type_id: engine.MODULE_CATEGORY_ID)
    monkeypatch.setattr(storage, "get_cached_packaged_volume", lambda type_id: None)  # not cached yet
    cached = {}
    monkeypatch.setattr(storage, "set_cached_packaged_volume", lambda type_id, v: cached.setdefault(type_id, v))

    from eve_trader import esi_client
    monkeypatch.setattr(esi_client.ESIClient, "get_packaged_volume", lambda self, type_id: 1000.0)

    assert engine._haul_volume(20703, ProductionConfig()) == 1000.0
    assert cached == {20703: 1000.0}


def test_haul_volume_returns_none_when_type_not_in_sde(monkeypatch):
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: None)

    assert engine._haul_volume(999999, ProductionConfig()) is None


# ---------------------------------------------------------------- discover_ship_margins
# Minimal stand-in for the real sde_market_groups tree (market_group_id,
# parent_group_id, name) - 1612 "Special Edition Ships" and its child 1699
# "Special Edition Cruisers" mirror the real subtree confirmed live
# (2026-08-19) to contain every ship named in GitHub issue #7; 1379 "Navy
# Faction" is a sibling subtree that must stay unaffected (Faction ships like
# Navy Issue battleships should still show up on the Margin tab).
_FAKE_MARKET_GROUPS = [
    (1612, 4, "Special Edition Ships"),
    (1699, 1612, "Special Edition Cruisers"),
    (1379, 1378, "Navy Faction"),
]


def _stub_market_groups(monkeypatch):
    monkeypatch.setattr(storage, "load_sde_market_groups", lambda: _FAKE_MARKET_GROUPS)


@pg_helpers.postgres_required()
def test_scan_ship_margins_passes_every_ship_type_id_as_extra_type_ids(monkeypatch, tenant):
    """Regression test for the same root cause item_margin_detail's own
    regression test covers: _scan_ship_margins used to build _PlanContext
    with no extra_type_ids, so any ship whose BOM shares nothing with a
    stock target (every Titan/Supercarrier) priced as build_cost=None on
    the full Margin list too, not just the single-item search."""
    _stub_market_groups(monkeypatch)
    captured = {}

    class _CapturingPlanContext(_FakePlanContext):
        def __init__(self, cfg, extra_type_ids=()):
            captured["extra_type_ids"] = list(extra_type_ids)
            super().__init__(cfg, extra_type_ids)

    monkeypatch.setattr(engine, "_PlanContext", _CapturingPlanContext)
    monkeypatch.setattr(storage, "load_sde_types_with_market_group", lambda: [
        (1, "Some Ship", 1.0, 100, None, engine.SHIP_CATEGORY_ID),
        (2, "Another Ship", 1.0, 100, None, engine.SHIP_CATEGORY_ID),
        (3, "Some Module", 1.0, 100, None, 7),  # not a ship - excluded
    ])
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Tech I", (999, 1, 1.0)))
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 100.0)

    engine.discover_ship_margins(ProductionConfig())

    assert sorted(captured["extra_type_ids"]) == [1, 2]


@pg_helpers.postgres_required()
def test_discover_ship_margins_only_includes_ships(monkeypatch, tenant):
    monkeypatch.setattr(engine, "_PlanContext", _FakePlanContext)
    _stub_market_groups(monkeypatch)
    monkeypatch.setattr(storage, "load_sde_types_with_market_group", lambda: [
        (1, "Some Ship", 1.0, 100, None, engine.SHIP_CATEGORY_ID),
        (2, "Some Module", 1.0, 100, None, 7),  # not a ship - must be excluded
    ])
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Tech I", (999, 1, 1.0)))
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 100.0)

    results = engine.discover_ship_margins(ProductionConfig())

    assert [r["type_id"] for r in results] == [1]


@pg_helpers.postgres_required()
def test_discover_ship_margins_includes_already_tracked_stock_targets(monkeypatch, tenant):
    # Deliberately different from discover_build_candidates - the Margin page
    # is an information browser, not a candidate filter, so an already-
    # tracked stock target (type_id 1 in _FakePlanContext.stock_targets)
    # still appears here.
    monkeypatch.setattr(engine, "_PlanContext", _FakePlanContext)
    _stub_market_groups(monkeypatch)
    monkeypatch.setattr(storage, "load_sde_types_with_market_group", lambda: [
        (1, "Already Tracked Ship", 1.0, 100, None, engine.SHIP_CATEGORY_ID),
    ])
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Tech I", (999, 1, 1.0)))
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 100.0)

    results = engine.discover_ship_margins(ProductionConfig())

    assert [r["type_id"] for r in results] == [1]


@pg_helpers.postgres_required()
def test_discover_ship_margins_skips_non_manufacturable_ships(monkeypatch, tenant):
    monkeypatch.setattr(engine, "_PlanContext", _FakePlanContext)
    _stub_market_groups(monkeypatch)
    monkeypatch.setattr(storage, "load_sde_types_with_market_group", lambda: [
        (1, "Unbuildable Ship", 1.0, 100, None, engine.SHIP_CATEGORY_ID),
    ])
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Input", None))  # no blueprint

    results = engine.discover_ship_margins(ProductionConfig())

    assert results == []


@pg_helpers.postgres_required()
def test_discover_ship_margins_skips_special_edition_ships(monkeypatch, tenant):
    # GitHub issue #7 (still broken after the first "shipped" fix): a ship
    # with a real, published blueprint but market_group_id under "Special
    # Edition Ships" (1612) shouldn't show as buildable, even though the
    # existing published-blueprint filter alone doesn't catch it.
    monkeypatch.setattr(engine, "_PlanContext", _FakePlanContext)
    _stub_market_groups(monkeypatch)
    monkeypatch.setattr(storage, "load_sde_types_with_market_group", lambda: [
        (1, "Guardian-Vexor", 1.0, 1699, None, engine.SHIP_CATEGORY_ID),  # under 1612 via 1699
        (2, "Vexor", 1.0, 76, None, engine.SHIP_CATEGORY_ID),  # ordinary ship market group
    ])
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Tech I", (999, 1, 1.0)))
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 100.0)

    results = engine.discover_ship_margins(ProductionConfig())

    assert [r["type_id"] for r in results] == [2]


@pg_helpers.postgres_required()
def test_discover_ship_margins_keeps_navy_issue_ships(monkeypatch, tenant):
    # Faction ships (Navy Issue, market_group_id 1379 "Navy Faction") live in
    # a sibling subtree, not under "Special Edition Ships" - the user
    # explicitly wants these to keep showing (GitHub issue #7's own "auch
    # faction... schiffe" ask).
    monkeypatch.setattr(engine, "_PlanContext", _FakePlanContext)
    _stub_market_groups(monkeypatch)
    monkeypatch.setattr(storage, "load_sde_types_with_market_group", lambda: [
        (1, "Raven Navy Issue", 1.0, 1379, None, engine.SHIP_CATEGORY_ID),
    ])
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Tech I", (999, 1, 1.0)))
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 100.0)

    results = engine.discover_ship_margins(ProductionConfig())

    assert [r["type_id"] for r in results] == [1]


@pg_helpers.postgres_required()
def test_discover_ship_margins_populates_prices_and_both_margins(monkeypatch, tenant):
    monkeypatch.setattr(engine, "_PlanContext", _FakePlanContext)  # home[1]=(buy=100,sell=200), jita={}
    _stub_market_groups(monkeypatch)
    monkeypatch.setattr(storage, "load_sde_types_with_market_group", lambda: [
        (1, "Some Ship", 1.0, 100, None, engine.SHIP_CATEGORY_ID),
    ])
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Tech I", (999, 1, 1.0)))
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 100.0)
    monkeypatch.setattr(engine, "margin_home", lambda *a, **k: 0.5)
    monkeypatch.setattr(engine, "margin_jita", lambda *a, **k: None)  # no Jita quote in _FakePlanContext

    results = engine.discover_ship_margins(ProductionConfig())

    assert results == [{
        "type_id": 1, "type_name": "Some Ship", "activity": "Tech I",
            "home_price": 200.0, "jita_price": None, "build_cost": 100.0,
            "invention_cost_per_unit": None,
            "margin_home": 0.5, "margin_jita": None, "meta_level": None,
        }]


@pg_helpers.postgres_required()
def test_discover_ship_margins_reuses_cache_within_ttl(monkeypatch, tenant):
    monkeypatch.setattr(engine, "_PlanContext", _FakePlanContext)
    _stub_market_groups(monkeypatch)
    scan_calls = []
    monkeypatch.setattr(storage, "load_sde_types_with_market_group", lambda: (
        scan_calls.append(1),
        [(1, "Some Ship", 1.0, 100, None, engine.SHIP_CATEGORY_ID)],
    )[1])
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Tech I", (999, 1, 1.0)))
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 100.0)
    cfg = ProductionConfig()

    first = engine.discover_ship_margins(cfg)
    monkeypatch.setattr(storage, "load_sde_types_with_market_group", lambda: (_ for _ in ()).throw(
        AssertionError("should not re-scan - cache should have been reused")))
    second = engine.discover_ship_margins(cfg)

    assert scan_calls == [1]
    assert second == first


@pg_helpers.postgres_required()
def test_invalidate_ship_margin_cache_forces_a_rescan(monkeypatch, tenant):
    monkeypatch.setattr(engine, "_PlanContext", _FakePlanContext)
    _stub_market_groups(monkeypatch)
    scan_calls = []
    monkeypatch.setattr(storage, "load_sde_types_with_market_group", lambda: (
        scan_calls.append(1),
        [(1, "Some Ship", 1.0, 100, None, engine.SHIP_CATEGORY_ID)],
    )[1])
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Tech I", (999, 1, 1.0)))
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 100.0)
    cfg = ProductionConfig()

    engine.discover_ship_margins(cfg)
    engine.invalidate_ship_margin_cache()
    engine.discover_ship_margins(cfg)

    assert scan_calls == [1, 1]


# ---------------------------------------------------------------- _expand_all
# BOM used by every test below:
#   ItemA -> 10x Common
#   ItemB -> 10x Middle -> 10x Common
#   Common -> 1x Mineral (raw, bp=None)
# Common is reachable at depth 1 (via ItemA) *and* depth 2 (via ItemB ->
# Middle) - the shared-material-at-different-depths shape that reproduces
# the overbuild-buffer double-counting bug (see _expand_all's docstring,
# "buffered_parents").
_EXPAND_ALL_BP = {
    1: (101, 1, 1),  # ItemA
    2: (102, 1, 1),  # ItemB
    3: (103, 1, 1),  # Common
    4: (104, 1, 1),  # Middle
}
_EXPAND_ALL_MATERIALS = {
    101: [(3, 10)],   # ItemA needs 10x Common
    102: [(4, 10)],   # ItemB needs 10x Middle
    104: [(3, 10)],   # Middle needs 10x Common
    103: [(5, 1)],    # Common needs 1x Mineral
}


@pytest.fixture
def _expand_all_bom(monkeypatch):
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: (
        ("Tech I", _EXPAND_ALL_BP[type_id]) if type_id in _EXPAND_ALL_BP else ("Input", None)
    ))
    monkeypatch.setattr(storage, "get_blueprint_materials",
                         lambda blueprint_id, activity_id: _EXPAND_ALL_MATERIALS.get(blueprint_id, []))
    # No ME/TE reduction, no owned BPO - material_mult stays exactly 1.0 so
    # expected totals are exact integers, not rounding-dependent.
    monkeypatch.setattr(engine, "_activity_mods", lambda activity, type_id, cfg, cost_indices, blueprint_id=None: (1.0, 1.0, 0.0))
    monkeypatch.setattr(engine, "_buy_or_build_decision",
                         lambda type_id, cfg, home, jita, manual_overrides, cost_memo, bp, depth: "Buy" if bp is None else "Build")
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 0.0)
    monkeypatch.setattr(engine, "_current_stock", lambda *a, **k: 0.0)
    monkeypatch.setattr(engine, "_stock_on_hand", lambda *a, **k: 0.0)


# ------------------------------------------------------------------ _base_runs
# BOM for the pooled-ceil regression: two parents each need 5 of a component
# whose product_qty is 10. Depth-first (old) ceiled each edge to 1 run → 2;
# level-pooled (new) ceils 10 once → 1.
_BASE_RUNS_POOL_BP = {
    1: (201, 1, 1),   # ParentA
    2: (202, 1, 1),   # ParentB
    3: (203, 1, 10),  # Shared component: 10 units per run
}
_BASE_RUNS_POOL_MATERIALS = {
    201: [(3, 5)],
    202: [(3, 5)],
    203: [(4, 1)],  # leaf input (no BP)
}


@pytest.fixture
def _base_runs_pool_bom(monkeypatch):
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: (
        ("Tech I", _BASE_RUNS_POOL_BP[type_id]) if type_id in _BASE_RUNS_POOL_BP else ("Input", None)
    ))
    monkeypatch.setattr(storage, "get_blueprint_materials",
                         lambda blueprint_id, activity_id: _BASE_RUNS_POOL_MATERIALS.get(blueprint_id, []))
    monkeypatch.setattr(engine, "_activity_mods",
                         lambda activity, type_id, cfg, cost_indices, blueprint_id=None: (1.0, 1.0, 0.0))
    monkeypatch.setattr(engine, "_buy_or_build_decision",
                         lambda type_id, cfg, home, jita, manual_overrides, cost_memo, bp, depth: (
                             "Buy" if bp is None or manual_overrides.get(type_id) == "Buy" else "Build"))
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 0.0)


def test_base_runs_pools_shared_component_ceil_once_per_level(_base_runs_pool_bom):
    cfg = ProductionConfig(component_overbuild=0.0)
    stock_targets = [(1, "ParentA", 1, 0, 0), (2, "ParentB", 1, 0, 0)]
    base_runs = engine._base_runs(cfg, {}, {}, {}, {}, {}, {}, {}, {}, stock_targets)
    # ParentA + ParentB each 1 run; Shared: ceil((5+5)/10) = 1 (not 1+1=2).
    assert base_runs == {1: 1.0, 2: 1.0, 3: 1.0}


def test_base_runs_keeps_same_type_separate_across_depths(_expand_all_bom):
    # Common is reached at depth 1 (ItemA) and depth 2 (ItemB→Middle). Each
    # level still contributes its own ceil; pooling is within a level only.
    cfg = ProductionConfig(component_overbuild=0.0)
    stock_targets = [(1, "ItemA", 1, 0, 0), (2, "ItemB", 1, 0, 0)]
    base_runs = engine._base_runs(cfg, {}, {}, {}, {}, {}, {}, {}, {}, stock_targets)
    assert base_runs == {1: 1.0, 2: 1.0, 3: 110.0, 4: 10.0}


def test_base_runs_buy_override_stops_only_that_branch(_base_runs_pool_bom):
    cfg = ProductionConfig(component_overbuild=0.0)
    stock_targets = [(1, "ParentA", 1, 0, 0), (2, "ParentB", 1, 0, 0)]
    # Force ParentB to Buy: only ParentA's 5 units of Shared reach the next level.
    overrides = {2: "Buy"}
    base_runs = engine._base_runs(cfg, {}, {}, overrides, {}, {}, {}, {}, {}, stock_targets)
    assert 2 not in base_runs
    assert base_runs == {1: 1.0, 3: 1.0}  # ceil(5/10) = 1 from ParentA alone


def test_base_runs_fills_same_cost_memo_keys(_base_runs_pool_bom, monkeypatch):
    seen = []
    real = engine._unit_cost

    def track(type_id, *a, **k):
        seen.append(type_id)
        return real(type_id, *a, **k)

    monkeypatch.setattr(engine, "_unit_cost", track)
    cfg = ProductionConfig(component_overbuild=0.0)
    cost_memo: dict = {}
    stock_targets = [(1, "ParentA", 1, 0, 0), (2, "ParentB", 1, 0, 0)]
    engine._base_runs(cfg, {}, {}, {}, cost_memo, {}, {}, {}, {}, stock_targets)
    # Every visited type (parents + shared + leaf) gets a _unit_cost call;
    # leaf 4 is priced even though Buy ends expansion.
    assert set(seen) == {1, 2, 3, 4}


def test_base_runs_unit_cost_calls_do_not_grow_with_duplicate_targets(_base_runs_pool_bom, monkeypatch):
    calls = {"n": 0}

    def counting(*a, **k):
        calls["n"] += 1
        return 0.0

    monkeypatch.setattr(engine, "_unit_cost", counting)
    cfg = ProductionConfig(component_overbuild=0.0)
    one = [(1, "ParentA", 1, 0, 0), (2, "ParentB", 1, 0, 0)]
    many = one + [(1, "ParentA", 1, 0, 0)] * 20  # more demand on ParentA, same types
    engine._base_runs(cfg, {}, {}, {}, {}, {}, {}, {}, {}, one)
    n_one = calls["n"]
    calls["n"] = 0
    engine._base_runs(cfg, {}, {}, {}, {}, {}, {}, {}, {}, many)
    n_many = calls["n"]
    # Same type set, same depth levels → same visit count (pooled per level).
    assert n_many == n_one


def test_expand_all_does_not_double_count_overbuild_buffer_for_a_component_shared_at_different_depths(_expand_all_bom):
    # Real bug found via a user report ("Buy List total looks far too high") -
    # Common is reachable at depth 1 (from ItemA) and depth 2 (from ItemB via
    # Middle), landing it in two different rounds of _expand_all's breadth-
    # first walk. Before the buffered_parents fix, Common's *whole-tree*
    # overbuild buffer (component_overbuild * base_qty * material_mult *
    # base_runs[Common]) was added once per round it appeared in, not once
    # total - with hundreds of real stock targets sharing common minerals at
    # many different depths, this compounded into billions of units for a
    # base mineral instead of thousands.
    cfg = ProductionConfig(component_overbuild=0.5)
    stock_targets = [
        (1, "ItemA", 1, 0, 0),
        (2, "ItemB", 1, 0, 0),
    ]

    base_runs = engine._base_runs(cfg, {}, {}, {}, {}, {}, {}, {}, {}, stock_targets)
    assert base_runs == {1: 1.0, 2: 1.0, 3: 110.0, 4: 10.0}  # Common's whole-tree aggregate: 10 (via ItemA) + 100 (via ItemB->Middle)

    buy_totals, build_runs = engine._expand_all({1: 1.0, 2: 1.0}, cfg, {}, {}, {}, {}, {}, {}, {}, {}, base_runs)

    # Hand-verified expected values (see task notes): Common's own build
    # count still legitimately grows to 215 runs (its buffered quantity
    # cascades forward into its own material demand, which is correct - not
    # what this bug was about) - but Mineral must reflect exactly ONE
    # contribution of Common's buffer (55), not two (110).
    assert build_runs[(103, 1, 3)] == 215  # Common
    assert buy_totals[5] == 270  # Mineral - was 325 before the fix (one duplicate 55-unit buffer application)


def test_expand_all_still_pools_multiple_edges_to_the_same_material_within_one_round(_expand_all_bom):
    # The *other* half of the double-counting story (already handled before
    # this fix, confirmed still correct): two parents claiming the same
    # material in the *same* round must still only pool once, not double.
    cfg = ProductionConfig(component_overbuild=0.0)  # isolate pooling from the buffer math
    stock_targets = [(1, "ItemA", 1, 0, 0), (2, "ItemB", 1, 0, 0)]
    base_runs = engine._base_runs(cfg, {}, {}, {}, {}, {}, {}, {}, {}, stock_targets)

    buy_totals, build_runs = engine._expand_all({1: 1.0, 2: 1.0}, cfg, {}, {}, {}, {}, {}, {}, {}, {}, base_runs)

    # Common: 10 (ItemA, 1 run) + 100 (Middle, 10 runs) = 110, no buffer (overbuild=0).
    assert build_runs[(103, 1, 3)] == 110
    assert buy_totals[5] == 110  # Mineral: 1:1 with Common's runs, no buffer


def test_expand_all_component_overbuild_param_overrides_cfg(_expand_all_bom):
    # plan_special_order's own opt-out (confirmed 2026-09-16, found while
    # diagnosing a Leviathan cost mismatch against an external reference
    # tool): passing component_overbuild=0.0 explicitly must suppress the
    # buffer even when cfg.component_overbuild is nonzero.
    cfg = ProductionConfig(component_overbuild=0.5)  # nonzero in cfg
    stock_targets = [(1, "ItemA", 1, 0, 0), (2, "ItemB", 1, 0, 0)]
    base_runs = engine._base_runs(cfg, {}, {}, {}, {}, {}, {}, {}, {}, stock_targets)

    buy_totals, build_runs = engine._expand_all(
        {1: 1.0, 2: 1.0}, cfg, {}, {}, {}, {}, {}, {}, {}, {}, base_runs,
        component_overbuild=0.0)

    # Same totals as the cfg.component_overbuild=0.0 case (see the pooling
    # test above) - the explicit param wins over cfg's own nonzero value.
    assert build_runs[(103, 1, 3)] == 110
    assert buy_totals[5] == 110


@pg_helpers.postgres_required()
def test_expand_all_applies_manual_me_override_to_real_material_quantities(monkeypatch, tenant):
    # Confirmed real bug 2026-09-16, reported live: _expand_all - the
    # function that actually decides real material quantities (unlike
    # _unit_cost/_build_build_list, which only ever drive cost estimates) -
    # used to always pass {} to _activity_mods for material_mult, so a
    # manual per-blueprint ME/TE override (which lives inside cost_indices,
    # see CostIndices' own comment) had zero effect on a Special Order's
    # actual Buy List quantities, even after recompute. _activity_mods
    # itself is deliberately NOT mocked here (only its own storage-touching
    # helpers are) so this exercises the real priority-chain wiring, not a
    # stand-in.
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: (
        ("Tech I", (200, 1, 1.0)) if type_id == 1 else ("Input", None)))
    monkeypatch.setattr(storage, "get_blueprint_materials", lambda blueprint_id, activity_id: [(2, 10.0)])
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: None)
    monkeypatch.setattr(storage, "get_system_security", lambda system_id: 0.5)
    monkeypatch.setattr(engine, "_buy_or_build_decision",
                         lambda type_id, cfg, home, jita, manual_overrides, cost_memo, bp, depth: "Buy" if bp is None else "Build")
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 0.0)
    monkeypatch.setattr(engine, "_current_stock", lambda *a, **k: 0.0)
    monkeypatch.setattr(engine, "_stock_on_hand", lambda *a, **k: 0.0)

    cfg = ProductionConfig(component_overbuild=0.0)

    buy_no_override, _ = engine._expand_all({1: 1.0}, cfg, {}, {}, {}, {}, {}, {}, {}, {}, {})
    # ME 50 sets the base material_mult to 1 - 50/100 = 0.5, well below Tech
    # I's flat "assumes perfect research" baseline (ME10 -> 0.90).
    buy_with_override, _ = engine._expand_all({1: 1.0}, cfg, {}, {}, {}, {}, {}, {}, {}, {}, {},
                                               cost_indices={"me_te_override:1": (50, 0)})

    assert buy_no_override[2] == 9     # base_qty 10 * flat Tech I material_mult 0.90, no override
    assert buy_with_override[2] == 5   # base_qty 10 * override material_mult 0.5, override applied


def test_expand_all_ignore_current_stock_treats_every_material_as_zero_on_hand(monkeypatch, _expand_all_bom):
    # plan_special_order's net_against_stock=False ("from scratch") mode -
    # even though real stock is on hand (Common: 5 units), ignore_current_stock=True
    # must plan as if none of it exists, same totals as if _current_stock
    # always returned 0 (the _expand_all_bom fixture's own default).
    monkeypatch.setattr(engine, "_current_stock", lambda type_id, *a, **k: 5.0 if type_id == 3 else 0.0)
    cfg = ProductionConfig(component_overbuild=0.0)
    stock_targets = [(1, "ItemA", 1, 0, 0), (2, "ItemB", 1, 0, 0)]
    base_runs = engine._base_runs(cfg, {}, {}, {}, {}, {}, {}, {}, {}, stock_targets)

    with_stock = engine._expand_all({1: 1.0, 2: 1.0}, cfg, {}, {}, {}, {}, {}, {}, {}, {}, base_runs)
    ignored = engine._expand_all({1: 1.0, 2: 1.0}, cfg, {}, {}, {}, {}, {}, {}, {}, {}, dict(base_runs),
                                  ignore_current_stock=True)

    # With real netting on, Common's 5 units on hand reduce its target
    # (110) by exactly 5 before sizing its own build runs - with
    # ignore_current_stock, it's planned exactly as if _current_stock
    # always returned 0, matching the sibling pooling test's own totals
    # above (110, no netting at all).
    assert with_stock[1][(103, 1, 3)] == 105
    assert ignored[1][(103, 1, 3)] == 110
    assert ignored[0][5] == 110


# ------------------------------------------------------------ plan_special_order
def _make_fake_special_order_context(stock_targets=(), manual_stock=None):
    """Same idea as _make_fake_plan_context above, but also accepts
    extra_type_ids (plan_special_order's own addition to _PlanContext.__init__) -
    ignored here since these tests don't exercise real pricing at all."""
    class _FakeCtx:
        def __init__(self, cfg, extra_type_ids=()):
            self.stock_targets = list(stock_targets)
            self.manual_stock = manual_stock or {}
            self.manual_overrides = {}
            self.selected_decryptors = {}
            self.home = {}
            self.jita = {}
            self.cost_indices = {}
            self.adjusted_prices = {}
            self.adjusted_prices_available = True
    return _FakeCtx


@pg_helpers.postgres_required()
def test_plan_special_order_pools_a_shared_material_across_two_line_items(monkeypatch, tenant):
    # Two line items (Widget A, Widget B) both need Common - must be pooled
    # into one buy_list entry, not double-ordered, same guarantee
    # plan_production already gives across stock targets.
    monkeypatch.setattr(engine, "_PlanContext", _make_fake_special_order_context())
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: (
        ("Tech I", (100 + type_id, 1, 1.0)) if type_id in (10, 20) else ("Input", None)))
    monkeypatch.setattr(storage, "get_blueprint_materials",
                         lambda blueprint_id, activity_id: [(999, 1)])  # both need 1x Common per unit
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 100.0)
    monkeypatch.setattr(engine, "_current_stock", lambda *a, **k: 0.0)
    monkeypatch.setattr(engine, "_buy_or_build_decision",
                         lambda type_id, cfg, home, jita, manual_overrides, cost_memo, bp, depth: "Buy" if bp is None else "Build")

    items = [(10, "Widget A", 5.0), (20, "Widget B", 3.0)]
    result = engine.plan_special_order(items, ProductionConfig(component_overbuild=0.0), net_against_stock=False)

    assert {row.type_id for row in result["build_list"]} == {10, 20}
    assert result["buy_list"][0].type_id == 999
    assert result["buy_list"][0].quantity == 8.0  # 5 (Widget A) + 3 (Widget B), pooled once
    assert [li.type_id for li in result["line_items"]] == [10, 20]


@pg_helpers.postgres_required()
def test_plan_special_order_ignores_cfg_component_overbuild(monkeypatch, tenant):
    # Regression test (confirmed with the user 2026-09-16, found while
    # diagnosing a Leviathan special-order cost mismatch against an
    # external reference tool): plan_special_order must plan a one-off
    # order's material demand with NO stock-cushion buffer, even when
    # cfg.component_overbuild is the real, nonzero default (0.7) - that
    # cushion exists so a *standing* Bauliste doesn't get built down to
    # exactly zero run after run; a one-off order has no ongoing
    # replenishment to cushion, so its own buy_list should reflect exactly
    # 1:1 what the order's BOM needs, not demand x 1.7.
    monkeypatch.setattr(engine, "_PlanContext", _make_fake_special_order_context())
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: (
        ("Tech I", (110, 1, 1.0)) if type_id == 10 else ("Input", None)))
    monkeypatch.setattr(storage, "get_blueprint_materials",
                         lambda blueprint_id, activity_id: [(999, 10)])  # 10x Common per unit
    monkeypatch.setattr(engine, "_activity_mods",
                         lambda activity, type_id, cfg, cost_indices, blueprint_id=None: (1.0, 1.0, 0.0))
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 100.0)
    monkeypatch.setattr(engine, "_current_stock", lambda *a, **k: 0.0)
    monkeypatch.setattr(engine, "_buy_or_build_decision",
                         lambda type_id, cfg, home, jita, manual_overrides, cost_memo, bp, depth: "Buy" if bp is None else "Build")

    items = [(10, "Widget", 1.0)]
    cfg = ProductionConfig(component_overbuild=ProductionConfig().component_overbuild)  # real default, 0.7
    result = engine.plan_special_order(items, cfg, net_against_stock=False)

    # 1 unit x 10 Common per unit = 10, exactly - not 17 (1.7x with the
    # standing-Bauliste buffer applied).
    assert {row.type_id: row.quantity for row in result["buy_list"]} == {999: 10.0}


@pg_helpers.postgres_required()
def test_plan_special_order_material_demand_reflects_manual_me_override(monkeypatch, tenant):
    # End-to-end regression test for the same bug as _expand_all's own
    # test_expand_all_applies_manual_me_override_to_real_material_quantities,
    # exercised through the real plan_special_order/_expand_all wiring -
    # reported live: a Special Order's Buy List quantity didn't change
    # after setting a manual ME override for the built item, even after
    # recompute. _activity_mods is deliberately NOT mocked (unlike this
    # file's other plan_special_order tests) so the real priority-chain
    # lookup runs.
    ctx_cls = _make_fake_special_order_context()
    real_init = ctx_cls.__init__

    def fake_init(self, cfg, extra_type_ids=()):
        real_init(self, cfg, extra_type_ids)
        self.cost_indices = {"me_te_override:10": (50, 0)}  # ME 50 -> material_mult 0.5
    monkeypatch.setattr(ctx_cls, "__init__", fake_init)
    monkeypatch.setattr(engine, "_PlanContext", ctx_cls)
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: (
        ("Tech I", (110, 1, 1.0)) if type_id == 10 else ("Input", None)))
    monkeypatch.setattr(storage, "get_blueprint_materials", lambda blueprint_id, activity_id: [(999, 10)])
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: None)
    monkeypatch.setattr(storage, "get_system_security", lambda system_id: 0.5)
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 100.0)
    monkeypatch.setattr(engine, "_current_stock", lambda *a, **k: 0.0)
    monkeypatch.setattr(engine, "_buy_or_build_decision",
                         lambda type_id, cfg, home, jita, manual_overrides, cost_memo, bp, depth: "Buy" if bp is None else "Build")

    items = [(10, "Widget", 1.0)]
    result = engine.plan_special_order(items, ProductionConfig(), net_against_stock=False)

    # 1 unit x 10 base qty x 0.5 material_mult (ME 50 override) = 5, not the
    # Tech I flat-baseline 9 (ME10 -> material_mult 0.90) the bug used to
    # silently fall back to regardless of the override.
    assert {row.type_id: row.quantity for row in result["buy_list"]} == {999: 5.0}


@pg_helpers.postgres_required()
def test_plan_special_order_no_margin_gate_unprofitable_item_still_appears(monkeypatch, tenant):
    # plan_production would drop an unprofitable item's demand entirely
    # (test_plan_production_drops_demand_entirely_when_build_margin_fails_min_margin
    # above) - a special order must never do that, even if _build_margin
    # would say no. _build_margin is deliberately left unmocked/unpatched
    # here too - if plan_special_order ever called it, this test would fail
    # with an AttributeError-shaped surprise, not silently pass.
    monkeypatch.setattr(engine, "_PlanContext", _make_fake_special_order_context())
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Tech I", (110, 1, 1.0)))
    monkeypatch.setattr(storage, "get_blueprint_materials", lambda blueprint_id, activity_id: [])
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 100.0)
    monkeypatch.setattr(engine, "_current_stock", lambda *a, **k: 0.0)
    monkeypatch.setattr(engine, "_buy_or_build_decision", lambda *a, **k: "Build")

    items = [(10, "BadMargin", 1.0)]
    result = engine.plan_special_order(items, ProductionConfig(min_margin=0.99), net_against_stock=False)

    assert {row.type_id for row in result["build_list"]} == {10}


@pg_helpers.postgres_required()
def test_plan_special_order_build_list_includes_job_cost(monkeypatch, tenant):
    # Same job_cost wiring as plan_production's own
    # test_plan_production_build_list_includes_job_cost, exercised through
    # plan_special_order's own _PlanContext/_build_build_list call site.
    ctx_cls = _make_fake_special_order_context()
    real_init = ctx_cls.__init__

    def fake_init(self, cfg, extra_type_ids=()):
        real_init(self, cfg, extra_type_ids)
        self.adjusted_prices = {99: 1000.0}
    monkeypatch.setattr(ctx_cls, "__init__", fake_init)
    monkeypatch.setattr(engine, "_PlanContext", ctx_cls)
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Tech I", (110, 1, 1.0)))
    monkeypatch.setattr(storage, "get_blueprint_materials", lambda blueprint_id, activity_id: [(99, 10.0)])
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 100.0)
    monkeypatch.setattr(engine, "_current_stock", lambda *a, **k: 0.0)
    monkeypatch.setattr(engine, "_buy_or_build_decision", lambda *a, **k: "Build")
    monkeypatch.setattr(engine, "_job_cost_rate", lambda *a, **k: 0.05)

    items = [(10, "Widget", 1.0)]
    result = engine.plan_special_order(items, ProductionConfig(), net_against_stock=False)

    build_by_id = {row.type_id: row for row in result["build_list"]}
    assert build_by_id[10].job_cost == pytest.approx(500.0)


@pg_helpers.postgres_required()
def test_plan_special_order_net_against_stock_false_ignores_current_stock(monkeypatch, tenant):
    monkeypatch.setattr(engine, "_PlanContext", _make_fake_special_order_context())
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Input", None))  # plain Buy leaf
    monkeypatch.setattr(engine, "_current_stock", lambda *a, **k: 999.0)  # plenty on hand

    items = [(10, "Widget", 5.0)]
    result = engine.plan_special_order(items, ProductionConfig(), net_against_stock=False)

    assert {row.type_id: row.quantity for row in result["buy_list"]} == {10: 5.0}  # full quantity, stock ignored


@pg_helpers.postgres_required()
def test_plan_special_order_top_level_quantity_never_netted_against_stock(monkeypatch, tenant):
    # Confirmed with the user (2026-09-02): net_against_stock must never
    # reduce the ordered quantity itself, even when far more than enough is
    # already sitting on hand - the customer ordered 5, so 5 get sourced
    # fresh regardless (existing finished-good stock isn't "claimed" by
    # this order at all - see plan_special_order's own docstring). This
    # replaces the old (now-reverted) behavior where net_against_stock also
    # netted the line item's own top-level quantity.
    monkeypatch.setattr(engine, "_PlanContext", _make_fake_special_order_context())
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Input", None))
    monkeypatch.setattr(engine, "_current_stock", lambda *a, **k: 10.0)  # more than the 5 ordered

    items = [(10, "Widget", 5.0)]
    result = engine.plan_special_order(items, ProductionConfig(), net_against_stock=True)

    assert {row.type_id: row.quantity for row in result["buy_list"]} == {10: 5.0}


@pg_helpers.postgres_required()
def test_plan_special_order_net_against_stock_true_nets_sub_material_stock(monkeypatch, tenant):
    # Unlike the top-level order quantity (never netted, see test above),
    # component/material demand *below* the seed level still nets against
    # real stock normally when net_against_stock=True - and a component
    # fully covered by stock is still shown on the Buy List at quantity 0,
    # 100% on hand (not silently omitted - confirmed with the user).
    materials_by_blueprint = {110: [(20, 5)]}  # Widget needs 5x Component per unit
    monkeypatch.setattr(engine, "_PlanContext", _make_fake_special_order_context())
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: (
        ("Tech I", (110, 1, 1.0)) if type_id == 10 else ("Input", None)))
    monkeypatch.setattr(storage, "get_blueprint_materials",
                         lambda blueprint_id, activity_id: materials_by_blueprint.get(blueprint_id, []))
    monkeypatch.setattr(engine, "_activity_mods",
                         lambda activity, type_id, cfg, cost_indices, blueprint_id=None: (1.0, 1.0, 0.0))
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 100.0)
    monkeypatch.setattr(engine, "_current_stock", lambda type_id, *a, **k: 15.0 if type_id == 20 else 0.0)
    monkeypatch.setattr(engine, "_buy_or_build_decision",
                         lambda type_id, cfg, home, jita, manual_overrides, cost_memo, bp, depth: "Buy" if bp is None else "Build")

    items = [(10, "Widget", 1.0)]  # needs 5x Component, 15 already on hand -> fully covered
    result = engine.plan_special_order(items, ProductionConfig(component_overbuild=0.0), net_against_stock=True)

    assert {row.type_id for row in result["build_list"]} == {10}  # Widget itself still fully built
    component_entries = {row.type_id: row for row in result["buy_list"]}
    assert component_entries[20].quantity == 0.0
    assert component_entries[20].on_hand_pct == 100.0


@pg_helpers.postgres_required()
def test_plan_special_order_stock_overlap_warning_flags_shared_in_stock_items(monkeypatch, tenant):
    # 34 (Tritanium) is reachable from both the order's own item and a
    # configured stock target, and has real stock on hand - must be
    # flagged. 999 (only reachable from the stock target, never from the
    # order) must not appear even though it also has stock.
    stock_targets = [(20, "StockTargetWidget", 1, 0, 0)]
    monkeypatch.setattr(engine, "_PlanContext", _make_fake_special_order_context(stock_targets))
    monkeypatch.setattr(storage, "load_stock_targets", lambda: stock_targets)
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: (
        ("Tech I", (100 + type_id, 1, 1.0)) if type_id in (10, 20) else ("Input", None)))
    materials_by_blueprint = {110: [(34, 1)], 120: [(34, 1), (999, 1)]}
    monkeypatch.setattr(storage, "get_blueprint_materials", lambda blueprint_id, activity_id: materials_by_blueprint.get(blueprint_id, []))
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 100.0)
    monkeypatch.setattr(engine, "_current_stock", lambda type_id, *a, **k: {34: 500.0, 999: 200.0}.get(type_id, 0.0))
    monkeypatch.setattr(engine, "_buy_or_build_decision",
                         lambda type_id, cfg, home, jita, manual_overrides, cost_memo, bp, depth: "Buy" if bp is None else "Build")
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: (type_id, 1, f"Type{type_id}", 1.0, 1, 1, 0, None))

    items = [(10, "OrderWidget", 5.0)]
    result = engine.plan_special_order(items, ProductionConfig(component_overbuild=0.0), net_against_stock=True)

    assert {row.type_id for row in result["stock_overlap_warning"]} == {34}
    assert result["stock_overlap_warning"][0].current_stock == 500.0


@pg_helpers.postgres_required()
def test_plan_special_order_no_overlap_warning_when_net_against_stock_false(monkeypatch, tenant):
    stock_targets = [(20, "StockTargetWidget", 1, 0, 0)]
    monkeypatch.setattr(engine, "_PlanContext", _make_fake_special_order_context(stock_targets))
    monkeypatch.setattr(storage, "load_stock_targets", lambda: stock_targets)
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Input", None))
    monkeypatch.setattr(engine, "_current_stock", lambda *a, **k: 500.0)

    items = [(10, "OrderWidget", 5.0)]
    result = engine.plan_special_order(items, ProductionConfig(), net_against_stock=False)

    assert result["stock_overlap_warning"] == []


# ------------------------------------------------------------ plan_asset_optimized
@pg_helpers.postgres_required()
def test_plan_asset_optimized_applies_the_same_overbuild_buffer_as_expand_all(monkeypatch, _expand_all_bom, tenant):
    # Real gap reported live (2026-08-15): "in der asset optimized buildlist
    # taucht nur eine reaction auf. in der normalen build list sehr viel
    # mehr" - plan_asset_optimized computed bare demand only, no
    # cfg.component_overbuild buffer, while plan_production's _expand_all
    # did - the two Baulisten must agree on *how much* to build (see
    # plan_asset_optimized's docstring), not just whether. Same BOM/cfg as
    # test_expand_all_does_not_double_count_overbuild_buffer_for_a_component_shared_at_different_depths
    # (ItemA -> 10x Common, ItemB -> 10x Middle -> 10x Common, Common -> 1x
    # Mineral) - Common's job_runs here must land on the exact same 215 that
    # _expand_all's build_runs produces for the identical inputs.
    stock_targets = [(1, "ItemA", 1, 0, 0), (2, "ItemB", 1, 0, 0)]
    monkeypatch.setattr(engine, "_PlanContext", _make_fake_plan_context(stock_targets))
    monkeypatch.setattr(engine, "_buy_or_build_decision",
                         lambda type_id, cfg, home, jita, manual_overrides, cost_memo, bp, depth=0:
                         "Buy" if bp is None else "Build")
    monkeypatch.setattr(engine, "_build_margin", lambda *a, **k: None)  # never excluded on margin grounds
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: (type_id, 1, f"Item{type_id}", 1.0, 1, 1, 0, None))
    monkeypatch.setattr(storage, "get_blueprint_time", lambda blueprint_id, activity_id: 100.0)
    monkeypatch.setattr(engine, "job_category", lambda type_id: None)

    cfg = ProductionConfig(component_overbuild=0.5)
    result = engine.plan_asset_optimized(cfg)

    jobs_by_id = {job.type_id: job for job in result["jobs"]}
    assert jobs_by_id[3].job_runs == 215  # Common - matches _expand_all's build_runs[(103, 1, 3)] exactly


@pg_helpers.postgres_required()
def test_plan_asset_optimized_jobs_include_margin_home(monkeypatch, _expand_all_bom, tenant):
    # GitHub issue #38: AssetPlanJob.margin comes from margin_home, never
    # margin_jita - see plan_production's own equivalent test for why
    # margin_home itself is mocked rather than exercised end-to-end here.
    stock_targets = [(1, "ItemA", 1, 0, 0), (2, "ItemB", 1, 0, 0)]
    monkeypatch.setattr(engine, "_PlanContext", _make_fake_plan_context(stock_targets))
    monkeypatch.setattr(engine, "_buy_or_build_decision",
                         lambda type_id, cfg, home, jita, manual_overrides, cost_memo, bp, depth=0:
                         "Buy" if bp is None else "Build")
    monkeypatch.setattr(engine, "_build_margin", lambda *a, **k: None)
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: (type_id, 1, f"Item{type_id}", 1.0, 1, 1, 0, None))
    monkeypatch.setattr(storage, "get_blueprint_time", lambda blueprint_id, activity_id: 100.0)
    monkeypatch.setattr(engine, "job_category", lambda type_id: None)
    monkeypatch.setattr(engine, "margin_home", lambda type_id, *a, **k: 0.42 if type_id == 3 else None)

    cfg = ProductionConfig(component_overbuild=0.5)
    result = engine.plan_asset_optimized(cfg)

    jobs_by_id = {job.type_id: job for job in result["jobs"]}
    assert jobs_by_id[3].margin == pytest.approx(0.42)


@pg_helpers.postgres_required()
def test_plan_asset_optimized_pools_without_a_buffer_when_overbuild_is_zero(monkeypatch, _expand_all_bom, tenant):
    # Control case (component_overbuild=0.0) isolating pooling from the
    # buffer math, mirroring
    # test_expand_all_still_pools_multiple_edges_to_the_same_material_within_one_round.
    stock_targets = [(1, "ItemA", 1, 0, 0), (2, "ItemB", 1, 0, 0)]
    monkeypatch.setattr(engine, "_PlanContext", _make_fake_plan_context(stock_targets))
    monkeypatch.setattr(engine, "_buy_or_build_decision",
                         lambda type_id, cfg, home, jita, manual_overrides, cost_memo, bp, depth=0:
                         "Buy" if bp is None else "Build")
    monkeypatch.setattr(engine, "_build_margin", lambda *a, **k: None)
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: (type_id, 1, f"Item{type_id}", 1.0, 1, 1, 0, None))
    monkeypatch.setattr(storage, "get_blueprint_time", lambda blueprint_id, activity_id: 100.0)
    monkeypatch.setattr(engine, "job_category", lambda type_id: None)

    cfg = ProductionConfig(component_overbuild=0.0)
    result = engine.plan_asset_optimized(cfg)

    jobs_by_id = {job.type_id: job for job in result["jobs"]}
    assert jobs_by_id[3].job_runs == 110  # Common: 10 (ItemA) + 100 (Middle), no buffer


@pg_helpers.postgres_required()
def test_plan_asset_optimized_computes_stock_coverage_for_stock_targets_and_intermediates_alike(monkeypatch, _expand_all_bom, tenant):
    # Display-only "how much of this item itself is already on hand" signal
    # (user request 2026-08-15, refined after user pushback: "Blocked" only
    # tells you about *this item's own materials*, not about how much of
    # *this item itself* is in stock - two different questions). A stock
    # target (ItemA) nets against its configured backup/home/Jita goal; a
    # pure intermediate material (Common - only ever reached as ItemA's
    # blueprint material, no goal of its own) nets against the pooled
    # (bare + overbuild buffer) demand of the round it was queued in instead
    # - same underlying question ("how much of what's wanted is here"), two
    # different denominators.
    stock_targets = [(1, "ItemA", 10, 0, 0)]  # backup_stock target = 10
    monkeypatch.setattr(engine, "_PlanContext", _make_fake_plan_context(stock_targets))
    monkeypatch.setattr(engine, "_buy_or_build_decision",
                         lambda type_id, cfg, home, jita, manual_overrides, cost_memo, bp, depth=0:
                         "Buy" if bp is None else "Build")
    monkeypatch.setattr(engine, "_build_margin", lambda *a, **k: None)
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: (type_id, 1, f"Item{type_id}", 1.0, 1, 1, 0, None))
    monkeypatch.setattr(storage, "get_blueprint_time", lambda blueprint_id, activity_id: 100.0)
    monkeypatch.setattr(engine, "job_category", lambda type_id: None)
    # ItemA has 4 of its 10-unit target on hand; Common has 18 of the 60
    # units ItemA's 6 runs demand this round (10 base_qty * 1.0 mult * 6
    # runs, overbuild=0); everything else (e.g. Mineral) has none.
    monkeypatch.setattr(engine, "_current_stock",
                         lambda type_id, *a, **k: {1: 4.0, 3: 18.0}.get(type_id, 0.0))

    cfg = ProductionConfig(component_overbuild=0.0)
    result = engine.plan_asset_optimized(cfg)

    jobs_by_id = {job.type_id: job for job in result["jobs"]}
    assert round(jobs_by_id[1].stock_coverage, 2) == 0.4  # 4 of 10 target already on hand
    assert round(jobs_by_id[3].stock_coverage, 2) == 0.3  # 18 of 60 this-round demand already on hand


@pg_helpers.postgres_required()
def test_plan_asset_optimized_stock_coverage_counts_listed_units(monkeypatch, _expand_all_bom, tenant):
    # Live case 2026-10-03 (Moa): home market target 30, 29 already listed
    # at C-J, nothing in the hangar. The job is 1 run, so coverage must be
    # 29/30, not the 0% owned stock alone would give.
    stock_targets = [(1, "ItemA", 0, 30, None)]
    monkeypatch.setattr(engine, "_PlanContext", _make_fake_plan_context(stock_targets))
    monkeypatch.setattr(engine, "_buy_or_build_decision",
                         lambda type_id, cfg, home, jita, manual_overrides, cost_memo, bp, depth=0:
                         "Buy" if bp is None else "Build")
    monkeypatch.setattr(engine, "_build_margin", lambda *a, **k: None)
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: (type_id, 1, f"Item{type_id}", 1.0, 1, 1, 0, None))
    monkeypatch.setattr(storage, "get_blueprint_time", lambda blueprint_id, activity_id: 100.0)
    monkeypatch.setattr(engine, "job_category", lambda type_id: None)
    monkeypatch.setattr(engine, "_current_stock", lambda type_id, *a, **k: 0.0)
    monkeypatch.setattr(engine, "_sell_order_qty_at_location",
                         lambda type_id, location_id: 29.0 if type_id == 1 else 0.0)

    result = engine.plan_asset_optimized(ProductionConfig(component_overbuild=0.0, home_location_id=3000))

    job = {job.type_id: job for job in result["jobs"]}[1]
    assert job.job_runs == 1
    assert (job.activity, job.tech_level) == ("Manufacturing", "Tech I")
    assert job.stock_coverage == pytest.approx(29 / 30)


@pg_helpers.postgres_required()
def test_plan_asset_optimized_readiness_ignores_in_progress_industry_jobs(monkeypatch, tenant):
    # Real bug reported live (2026-08-15): user physically tried to queue
    # jobs off the Asset-Optimized list and couldn't, because a shared
    # material (Sylramic Fibers in their case) was already fully claimed by
    # an in-progress reaction - _current_stock counts that job's *eventual*
    # output as available ("as good as in stock" - correct for job *sizing*,
    # so as not to plan to build a redundant batch), but two DIFFERENT jobs
    # both needing that same material both showed "Ready Now" against a
    # batch that doesn't physically exist yet and can only ever satisfy one
    # of them. Readiness must be judged against _stock_on_hand (physically
    # there right now) instead, with its own ledger, independent of whatever
    # _current_stock (used for job sizing) reports.
    #
    # ItemP and ItemQ each need 10x Common (a raw/Buy-only material - no
    # blueprint of its own, so it never becomes a job itself here). 20 units
    # of Common are "incoming" (an in-progress job - _current_stock reports
    # 20, plenty to cover both P and Q's combined 20-unit demand for SIZING
    # purposes) but NONE of it is physically on hand yet (_stock_on_hand
    # reports 0) - so neither P nor Q should show as ready to start now.
    bp_by_id = {1: (101, 1, 1), 2: (102, 1, 1)}
    materials_by_bp = {101: [(3, 10)], 102: [(3, 10)]}
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: (
        ("Tech I", bp_by_id[type_id]) if type_id in bp_by_id else ("Input", None)
    ))
    monkeypatch.setattr(storage, "get_blueprint_materials",
                         lambda blueprint_id, activity_id: materials_by_bp.get(blueprint_id, []))
    monkeypatch.setattr(engine, "_activity_mods", lambda *a, **k: (1.0, 1.0, 0.0))
    monkeypatch.setattr(engine, "_buy_or_build_decision",
                         lambda type_id, cfg, home, jita, manual_overrides, cost_memo, bp, depth=0:
                         "Buy" if bp is None else "Build")
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 0.0)
    monkeypatch.setattr(engine, "_build_margin", lambda *a, **k: None)
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: (type_id, 1, f"Item{type_id}", 1.0, 1, 1, 0, None))
    monkeypatch.setattr(storage, "get_blueprint_time", lambda blueprint_id, activity_id: 100.0)
    monkeypatch.setattr(engine, "job_category", lambda type_id: None)
    monkeypatch.setattr(engine, "_current_stock", lambda type_id, *a, **k: 20.0 if type_id == 3 else 0.0)
    monkeypatch.setattr(engine, "_stock_on_hand", lambda type_id, *a, **k: 0.0)  # nothing physically here yet

    stock_targets = [(1, "ItemP", 1, 0, 0), (2, "ItemQ", 1, 0, 0)]
    monkeypatch.setattr(engine, "_PlanContext", _make_fake_plan_context(stock_targets))

    cfg = ProductionConfig(component_overbuild=0.0)
    result = engine.plan_asset_optimized(cfg)

    jobs_by_id = {job.type_id: job for job in result["jobs"]}
    assert jobs_by_id[1].runs_ready_now == 0  # not actually startable - Common isn't physically here
    assert jobs_by_id[2].runs_ready_now == 0
    # Blocked-column tooltip: both jobs are short the same direct material.
    assert [(b.type_id, b.type_name, b.needed, b.covered) for b in jobs_by_id[1].blockers] == [
        (3, "Item3", 10.0, 0.0),
    ]
    assert [(b.type_id, b.type_name, b.needed, b.covered) for b in jobs_by_id[2].blockers] == [
        (3, "Item3", 10.0, 0.0),
    ]


@pg_helpers.postgres_required()
def test_plan_asset_optimized_blockers_list_only_short_direct_materials(monkeypatch, tenant):
    # Blocked tooltip should name *what is missing*, not every input: a fully
    # covered material stays off the list, a partially covered one reports
    # what was still on hand for this job at its turn (_allocate_ready_runs),
    # and a completely missing one reports covered=0. ItemP needs 10 Common
    # (all on hand) + 10 Rare (3 on hand) + 5 Missing (none).
    bp_by_id = {1: (101, 1, 1)}
    materials_by_bp = {101: [(3, 10), (4, 10), (5, 5)]}
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: (
        ("Tech I", bp_by_id[type_id]) if type_id in bp_by_id else ("Input", None)
    ))
    monkeypatch.setattr(storage, "get_blueprint_materials",
                         lambda blueprint_id, activity_id: materials_by_bp.get(blueprint_id, []))
    monkeypatch.setattr(engine, "_activity_mods", lambda *a, **k: (1.0, 1.0, 0.0))
    monkeypatch.setattr(engine, "_buy_or_build_decision",
                         lambda type_id, cfg, home, jita, manual_overrides, cost_memo, bp, depth=0:
                         "Buy" if bp is None else "Build")
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 0.0)
    monkeypatch.setattr(engine, "_build_margin", lambda *a, **k: None)
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: (
        type_id, 1, {3: "Common", 4: "Rare", 5: "Gone"}.get(type_id, f"Item{type_id}"), 1.0, 1, 1, 0, None
    ))
    monkeypatch.setattr(storage, "get_blueprint_time", lambda blueprint_id, activity_id: 100.0)
    monkeypatch.setattr(engine, "job_category", lambda type_id: None)
    on_hand = {1: 0.0, 3: 10.0, 4: 3.0, 5: 0.0}
    monkeypatch.setattr(engine, "_current_stock", lambda type_id, *a, **k: on_hand.get(type_id, 0.0))
    monkeypatch.setattr(engine, "_stock_on_hand", lambda type_id, *a, **k: on_hand.get(type_id, 0.0))

    stock_targets = [(1, "ItemP", 1, 0, 0)]
    monkeypatch.setattr(engine, "_PlanContext", _make_fake_plan_context(stock_targets))

    cfg = ProductionConfig(component_overbuild=0.0)
    result = engine.plan_asset_optimized(cfg)

    job = {j.type_id: j for j in result["jobs"]}[1]
    assert job.job_runs == 1
    assert job.runs_ready_now == 0  # bottlenecked by Rare/Gone, not Common
    assert [(b.type_name, b.needed, b.covered) for b in job.blockers] == [
        ("Rare", 10.0, 3.0),
        ("Gone", 5.0, 0.0),
    ]


def test_merge_asset_plan_blockers_sums_the_same_material_across_rounds():
    from eve_trader.production.models import AssetPlanBlocker
    a = [AssetPlanBlocker(type_id=3, type_name="Common", needed=10.0, covered=4.0)]
    b = [AssetPlanBlocker(type_id=3, type_name="Common", needed=20.0, covered=1.0),
         AssetPlanBlocker(type_id=4, type_name="Rare", needed=5.0, covered=0.0)]
    merged = engine._merge_asset_plan_blockers(a, b)
    assert [(x.type_name, x.needed, x.covered) for x in merged] == [
        ("Common", 30.0, 5.0),
        ("Rare", 5.0, 0.0),
    ]


@pg_helpers.postgres_required()
def test_plan_asset_optimized_recommends_slot_split_for_eligible_categories_only(monkeypatch, tenant):
    # User request 2026-08-15: recommend how many free character job slots to
    # split a job's ready runs across, but only for Reactions/Advanced
    # Components/Capital Components - not Equipment/Ships/etc. Only one
    # eligible job in the pool here, so the slot allocator (see
    # the dedicated priority tests below) degenerates to "give it the whole
    # pool, capped at its own ready runs" - ItemP (Reactions, 5 ready runs)
    # and ItemQ (Equipment, 5 ready runs) share the same setup otherwise, so
    # only ItemP should get a recommendation at all.
    bp_by_id = {1: (101, 11, 1), 2: (102, 11, 1)}  # activity_id 11 = Reaction
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Reaction", bp_by_id[type_id]))
    monkeypatch.setattr(storage, "get_blueprint_materials", lambda blueprint_id, activity_id: [])
    monkeypatch.setattr(engine, "_activity_mods", lambda *a, **k: (1.0, 1.0, 0.0))
    monkeypatch.setattr(engine, "_buy_or_build_decision", lambda *a, **k: "Build")
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 0.0)
    monkeypatch.setattr(engine, "_build_margin", lambda *a, **k: None)
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: (type_id, 1, f"Item{type_id}", 1.0, 1, 1, 0, None))
    monkeypatch.setattr(storage, "get_blueprint_time", lambda blueprint_id, activity_id: 100.0)
    monkeypatch.setattr(engine, "_current_stock", lambda *a, **k: 0.0)
    monkeypatch.setattr(engine, "_stock_on_hand", lambda *a, **k: 0.0)
    monkeypatch.setattr(engine, "job_category", lambda type_id: "Reactions" if type_id == 1 else "Equipment")
    monkeypatch.setattr(engine, "character_slot_overview", lambda: [
        CharacterSlotRow(character_name="Alice", job_type="Reactions", total_slots=3, used_slots=0, free_slots=3),
        CharacterSlotRow(character_name="Alice", job_type="Manufacturing", total_slots=5, used_slots=0, free_slots=5),
    ])

    stock_targets = [(1, "ItemP", 5, 0, 0), (2, "ItemQ", 5, 0, 0)]
    monkeypatch.setattr(engine, "_PlanContext", _make_fake_plan_context(stock_targets))

    cfg = ProductionConfig(component_overbuild=0.0)
    result = engine.plan_asset_optimized(cfg)

    jobs_by_id = {job.type_id: job for job in result["jobs"]}
    assert jobs_by_id[1].runs_ready_now == 5  # no materials needed - fully ready
    assert jobs_by_id[1].recommended_slots == 3  # capped by the 3 free Reaction slots, not the 5 ready runs
    assert jobs_by_id[2].recommended_slots is None  # Equipment - not an eligible category


def test_free_slots_by_category_excludes_flagged_characters(monkeypatch):
    # GitHub issue #39: a character flagged excluded_from_planning (e.g. an
    # alt kept registered for ESI sync/asset visibility but not meant to run
    # production jobs) must not contribute to the shared free-slot pool.
    monkeypatch.setattr(engine, "character_slot_overview", lambda: [
        CharacterSlotRow(character_name="Alice", job_type="Reactions", total_slots=3, used_slots=0, free_slots=3),
        CharacterSlotRow(character_name="Bob", job_type="Reactions", total_slots=5, used_slots=0, free_slots=5,
                          excluded_from_planning=True),
    ])

    totals = engine._free_slots_by_category()

    assert totals == {"Reactions": 3}  # Bob's 5 free slots excluded entirely


def test_allocate_slots_min_makespan_gives_extra_slots_to_the_longest_job():
    # User request 2026-10-10: spread the pool so everything finishes as early
    # as possible. Each job gets one slot, the 7 spare slots go to whichever
    # job currently takes longest per slot (claims: type_id, ready_seconds,
    # runs_ready_now, unlock_time_seconds, stock_coverage).
    result = engine._allocate_slots_min_makespan(
        [(1, 1000.0, 50, 0.0, 0.5), (2, 2000.0, 50, 0.0, 0.1), (3, 7000.0, 50, 0.0, 0.9)], available=10)

    assert result == {1: 1, 2: 2, 3: 7}  # longest per-slot time ends at 1000s for every job


def test_allocate_slots_min_makespan_one_short_job_no_longer_takes_the_pool():
    # Regression for the 2026-10-10 export: a short job with a high unlock
    # score used to claim every free slot (one run per slot) while longer jobs
    # got nothing.
    result = engine._allocate_slots_min_makespan(
        [(1, 9.0, 1000, 500.0, 0.1), (2, 900.0, 1000, 0.0, 0.9)], available=10)

    assert result == {1: 1, 2: 9}


def test_allocate_slots_min_makespan_never_exceeds_ready_runs():
    # A huge pool still caps every job at one slot per ready run.
    result = engine._allocate_slots_min_makespan(
        [(1, 1000.0, 2, 0.0, 0.1), (2, 10.0, 3, 0.0, 0.2)], available=100)

    assert result == {1: 2, 2: 3}


def test_allocate_slots_min_makespan_fewer_slots_than_jobs_starts_unlock_then_longest_first():
    # Pool smaller than the job count: one slot each for the jobs that start
    # now - highest unlock_time_seconds first, then longest ready_seconds,
    # then lowest stock_coverage - and 0 for the rest.
    result = engine._allocate_slots_min_makespan(
        [(1, 100.0, 5, 0.0, 0.1), (2, 50.0, 5, 10.0, 0.9), (3, 900.0, 5, 0.0, 0.9), (4, 100.0, 5, 0.0, 0.5)],
        available=3)

    assert result == {1: 1, 2: 1, 3: 1, 4: 0}


def test_allocate_slots_min_makespan_uses_every_slot_runs_allow():
    # 20 slots, 5000s and 2500s of work with plenty of runs: every slot is
    # used (the days target is only a maximum and never leaves slots free -
    # user request 2026-10-10), the longest slot ends as early as possible.
    result = engine._allocate_slots_min_makespan(
        [(1, 5000.0, 50, 0.0, 0.5), (2, 2500.0, 50, 0.0, 0.5)], available=20)

    assert result == {1: 13, 2: 7}


def test_runs_per_slot_spreads_evenly_without_a_target():
    assert engine._runs_per_slot(20, 3, 100.0, 0.0) == 7


def test_runs_per_slot_caps_at_the_target():
    # 5758 runs on 16 slots would be 360 runs (~21 days at 1.404 h); a
    # 13-day target fits only floor(13 * 24 / 1.404) = 222 runs per slot.
    assert engine._runs_per_slot(5758, 16, 1.404 * 3600, 13 * 86400) == 222
    # Below the cap the even spread wins.
    assert engine._runs_per_slot(100, 10, 3600.0, 13 * 86400) == 10


def test_runs_per_slot_at_least_one_run_when_one_run_exceeds_the_target():
    assert engine._runs_per_slot(5, 5, 2 * 86400.0, 86400.0) == 1


def _split_total(runs_per_slot: int, at_max: int, slots: int) -> int:
    return at_max * runs_per_slot + (slots - at_max) * (runs_per_slot - 1)


def test_slot_split_adds_up_to_exactly_the_ready_runs():
    # 10 on 4 slots: ceil gives 3, but 4 x 3 = 12 would ask for 2 runs
    # without inputs - two slots run 3, two run 2.
    assert engine._slot_split(10, 4, 100.0, 0.0) == (3, 2)
    assert engine._slot_split(20, 3, 100.0, 0.0) == (7, 2)
    assert engine._slot_split(12, 4, 100.0, 0.0) == (3, 4)
    assert engine._slot_split(7, 1, 100.0, 0.0) == (7, 1)
    for ready in range(1, 60):
        for slots in range(1, ready + 1):
            per, at_max = engine._slot_split(ready, slots, 100.0, 0.0)
            assert 1 <= at_max <= slots
            assert _split_total(per, at_max, slots) == ready


def test_slot_split_reaction_job_size_never_overshoots_ready():
    # 2026-12-05 incident: 300 ready, solver job size 222 -> 2 slots. The
    # old split queued 2 x 222 = 444 runs and the second job lacked inputs.
    assert engine._slot_split(300, 2, 100.0, 0.0, max_runs=222) == (150, 2)
    assert engine._slot_split(445, 3, 100.0, 0.0, max_runs=222) == (149, 1)
    # Exactly full jobs stay at the job size.
    assert engine._slot_split(444, 2, 100.0, 0.0, max_runs=222) == (222, 2)


def test_slot_split_cap_fills_every_slot_and_the_rest_waits():
    assert engine._slot_split(5758, 16, 1.404 * 3600, 13 * 86400) == (222, 16)
    assert engine._slot_split(500, 2, 100.0, 0.0, max_runs=222) == (222, 2)


def test_allocate_slots_min_makespan_empty_or_zero_pool():
    assert engine._allocate_slots_min_makespan([], available=10) == {}
    assert engine._allocate_slots_min_makespan([(1, 10.0, 5, 0.0, 0.0)], available=0) == {1: 0}


def _make_asset_plan_job(monkeypatch, type_id, job_runs, runs_ready_now, job_time_seconds, blocker_type_ids,
                          categories):
    """Minimal AssetPlanJob for _unlock_time_by_type unit tests - blockers
    are built from bare type_ids (needed/covered values don't matter to
    _unlock_time_by_type, only which materials are still short and their
    own job_category). `categories` maps type_id -> job_category() return
    value (None = not buildable, dropped before grouping)."""
    from eve_trader.production.models import AssetPlanBlocker
    monkeypatch.setattr(engine, "job_category", lambda tid: categories.get(tid))
    return AssetPlanJob(
        type_id=type_id, type_name=f"Item{type_id}", blueprint_type_id=type_id, activity="Reaction",
        quantity=job_runs, job_runs=job_runs, runs_ready_now=runs_ready_now, job_time_seconds=job_time_seconds,
        unit_build_cost=None,
        blockers=[AssetPlanBlocker(type_id=b, type_name=f"Item{b}", needed=1.0, covered=0.0) for b in blocker_type_ids],
    )


def test_unlock_time_by_type_credits_sole_same_category_blocker(monkeypatch):
    # Parent P (job_runs=10, runs_ready_now=4, job_time_seconds=1000) has one
    # blocker (material 1, category "Reactions"). Blocked runs = 6, so
    # material 1 should be credited 1000 * 6/10 = 600.0 seconds.
    parent = _make_asset_plan_job(
        monkeypatch, type_id=99, job_runs=10, runs_ready_now=4, job_time_seconds=1000.0,
        blocker_type_ids=[1], categories={1: "Reactions"},
    )
    result = engine._unlock_time_by_type({99: parent})

    assert result == {1: pytest.approx(600.0)}


def test_unlock_time_by_type_withholds_credit_with_two_same_category_blockers(monkeypatch):
    # Parent has two still-short "Reactions"-category blockers (1 and 2) -
    # neither is the *sole* remaining one in its category, so neither earns
    # credit yet (user request 2026-09-22: "mehrere reaction blocker werden
    # beruecksichtigt" - only a lone same-category blocker counts).
    parent = _make_asset_plan_job(
        monkeypatch, type_id=99, job_runs=10, runs_ready_now=0, job_time_seconds=1000.0,
        blocker_type_ids=[1, 2], categories={1: "Reactions", 2: "Reactions"},
    )
    result = engine._unlock_time_by_type({99: parent})

    assert result == {}


def test_unlock_time_by_type_ignores_non_buildable_blockers(monkeypatch):
    # Parent has a "Reactions" blocker (1) and a raw-buy material blocker
    # (9, job_category None - nothing with a blueprint at all). The raw
    # material is dropped before grouping, leaving material 1 as the sole
    # remaining *buildable* blocker in its category - it still earns credit,
    # and the raw material is never credited (job_category None entirely
    # excluded from consideration - user-confirmed 2026-09-22).
    parent = _make_asset_plan_job(
        monkeypatch, type_id=99, job_runs=10, runs_ready_now=0, job_time_seconds=1000.0,
        blocker_type_ids=[1, 9], categories={1: "Reactions", 9: None},
    )
    result = engine._unlock_time_by_type({99: parent})

    assert result == {1: pytest.approx(1000.0)}


def test_unlock_time_by_type_allows_cross_category_unlock(monkeypatch):
    # The blocking material's category (Reactions) need not match the
    # parent's own category (Advanced Components) - this is the motivating
    # "Reactions for Components" example. Parent has exactly one
    # Reactions-category blocker (1), so it's credited regardless of the
    # parent's own, unrelated category.
    from eve_trader.production.models import AssetPlanBlocker
    monkeypatch.setattr(engine, "job_category", lambda tid: {1: "Reactions"}.get(tid))
    parent = AssetPlanJob(
        type_id=50, type_name="ComponentA", blueprint_type_id=50, activity="Manufacturing",
        job_category="Advanced Components", quantity=10, job_runs=10, runs_ready_now=0, job_time_seconds=1000.0,
        unit_build_cost=None,
        blockers=[AssetPlanBlocker(type_id=1, type_name="Item1", needed=1.0, covered=0.0)],
    )
    result = engine._unlock_time_by_type({50: parent})

    assert result == {1: pytest.approx(1000.0)}


def test_unlock_time_by_type_sums_credit_across_multiple_parents(monkeypatch):
    # One job (material 1) is the sole same-category blocker for two
    # different parents - credit accumulates rather than being overwritten.
    parent_a = _make_asset_plan_job(
        monkeypatch, type_id=91, job_runs=10, runs_ready_now=0, job_time_seconds=1000.0,
        blocker_type_ids=[1], categories={1: "Reactions"},
    )
    parent_b = _make_asset_plan_job(
        monkeypatch, type_id=92, job_runs=4, runs_ready_now=0, job_time_seconds=400.0,
        blocker_type_ids=[1], categories={1: "Reactions"},
    )
    result = engine._unlock_time_by_type({91: parent_a, 92: parent_b})

    assert result == {1: pytest.approx(1400.0)}


def test_unlock_time_by_type_no_blockers_or_no_blocked_runs_credits_nothing(monkeypatch):
    monkeypatch.setattr(engine, "job_category", lambda tid: "Reactions")
    fully_ready = _make_asset_plan_job(
        monkeypatch, type_id=93, job_runs=10, runs_ready_now=10, job_time_seconds=1000.0,
        blocker_type_ids=[1], categories={1: "Reactions"},
    )
    no_blockers = _make_asset_plan_job(
        monkeypatch, type_id=94, job_runs=10, runs_ready_now=0, job_time_seconds=1000.0,
        blocker_type_ids=[], categories={},
    )
    result = engine._unlock_time_by_type({93: fully_ready, 94: no_blockers})

    assert result == {}


@pg_helpers.postgres_required()
def test_plan_asset_optimized_slot_priority_favors_unlock_time_over_coverage(monkeypatch, tenant):
    # User request 2026-09-22: a Reaction that's the sole thing still
    # blocking a Component job should outrank a better-stocked Reaction that
    # unlocks nothing, even though the unblocking Reaction's own coverage
    # (0.9) is far better than the other's (0.0) and its job is shorter -
    # unlock_time_seconds decides who starts first when there are fewer free
    # slots than jobs (only one Reaction slot here, 2026-10-10). This is the end-to-end version of
    # the motivating "Reactions for Components" example, built through the
    # real dependency-tree expansion rather than hand-built AssetPlanJobs.
    #
    # ComponentA (stock target, backup=5, Advanced Components) needs 10
    # units of ReactionX per run - 50 units total for 5 runs. ReactionX has
    # 45 "incoming" units (_current_stock, informational coverage = 0.9) but
    # 0 physically on hand right now (_stock_on_hand), so ComponentA is
    # still fully blocked on it today (runs_ready_now=0) - a real, common
    # scenario (stock counted as incoming from an already-running job isn't
    # available to click "start" with yet). ReactionY is an unrelated stock
    # target (backup=20, nothing on hand - coverage 0.0) that nothing else
    # depends on.
    bp_by_id = {10: (1000, ACTIVITY_MANUFACTURING, 1), 1: (101, ACTIVITY_REACTION, 1), 2: (102, ACTIVITY_REACTION, 1)}
    classify_by_id = {10: ("Tech I", bp_by_id[10]), 1: ("Reaction", bp_by_id[1]), 2: ("Reaction", bp_by_id[2])}
    materials_by_bp = {(1000, ACTIVITY_MANUFACTURING): [(1, 10.0)]}
    current_stock_by_id = {10: 0.0, 1: 45.0, 2: 0.0}
    stock_on_hand_by_id = {1: 0.0}
    names = {10: "ComponentA", 1: "ReactionX", 2: "ReactionY"}
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: classify_by_id[type_id])
    monkeypatch.setattr(
        storage, "get_blueprint_materials",
        lambda blueprint_id, activity_id: materials_by_bp.get((blueprint_id, activity_id), []),
    )
    monkeypatch.setattr(engine, "_activity_mods", lambda *a, **k: (1.0, 1.0, 0.0))
    monkeypatch.setattr(engine, "_buy_or_build_decision", lambda *a, **k: "Build")
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 0.0)
    monkeypatch.setattr(engine, "_build_margin", lambda *a, **k: None)
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: (type_id, 1, names[type_id], 1.0, 1, 1, 0, None))
    monkeypatch.setattr(storage, "get_blueprint_time", lambda blueprint_id, activity_id: 100.0)
    monkeypatch.setattr(engine, "_current_stock", lambda type_id, *a, **k: current_stock_by_id[type_id])
    monkeypatch.setattr(engine, "_stock_on_hand", lambda type_id, *a, **k: stock_on_hand_by_id.get(type_id, 0.0))
    monkeypatch.setattr(engine, "job_category", lambda type_id: {
        10: "Advanced Components", 1: "Reactions", 2: "Reactions",
    }.get(type_id))
    monkeypatch.setattr(engine, "character_slot_overview", lambda: [
        CharacterSlotRow(character_name="Alice", job_type="Reactions", total_slots=1, used_slots=0, free_slots=1),
        CharacterSlotRow(character_name="Alice", job_type="Manufacturing", total_slots=10, used_slots=0, free_slots=10),
    ])

    stock_targets = [(10, "ComponentA", 5, 0, 0), (2, "ReactionY", 20, 0, 0)]
    monkeypatch.setattr(engine, "_PlanContext", _make_fake_plan_context(stock_targets))

    cfg = ProductionConfig(component_overbuild=0.0)
    result = engine.plan_asset_optimized(cfg)

    jobs_by_id = {job.type_id: job for job in result["jobs"]}
    component = jobs_by_id[10]
    assert component.job_runs == 5
    assert component.runs_ready_now == 0  # fully blocked on ReactionX right now
    assert [b.type_id for b in component.blockers] == [1]

    reaction_x = jobs_by_id[1]
    assert reaction_x.job_runs == 5   # shortfall = 50 - 45 = 5 units -> 5 runs
    assert reaction_x.runs_ready_now == 5  # its own recipe has no materials - fully ready
    assert reaction_x.stock_coverage == pytest.approx(0.9)
    assert reaction_x.unlock_time_seconds == pytest.approx(500.0)  # ComponentA's own blocked job time

    reaction_y = jobs_by_id[2]
    assert reaction_y.stock_coverage == pytest.approx(0.0)
    assert reaction_y.unlock_time_seconds == pytest.approx(0.0)

    # ReactionX gets the only slot despite better coverage (0.9 vs 0.0) and
    # less job time (500s vs 2000s) - unlock_time_seconds is consulted first.
    assert reaction_x.recommended_slots == 1
    assert reaction_y.recommended_slots == 0


@pg_helpers.postgres_required()
def test_plan_asset_optimized_slot_split_finishes_everything_as_early_as_possible(monkeypatch, tenant):
    # User request 2026-10-10: three jobs with 10/20/70 ready runs at 100s
    # each (1000/2000/7000s) sharing 15 Reaction slots. Each gets one slot,
    # the spare slots go to whichever job takes longest per slot, so ItemC
    # (most work) gets the most slots - regardless of stock_coverage.
    #
    # Backup targets are scaled up (40/700, not a flat 20/70) so that
    # current_stock can simultaneously produce distinct coverage
    # (current/backup) *and* leave the desired missing quantity
    # (backup - current, what actually drives ready runs) unchanged -
    # backup=need/(1-coverage), current=coverage*backup.
    bp_by_id = {1: (101, 11, 1), 2: (102, 11, 1), 3: (103, 11, 1)}
    current_stock_by_id = {1: 0.0, 2: 20.0, 3: 630.0}  # coverage vs backup 10/40/700 -> 0.0/0.5/0.9
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Reaction", bp_by_id[type_id]))
    monkeypatch.setattr(storage, "get_blueprint_materials", lambda blueprint_id, activity_id: [])
    monkeypatch.setattr(engine, "_activity_mods", lambda *a, **k: (1.0, 1.0, 0.0))
    monkeypatch.setattr(engine, "_buy_or_build_decision", lambda *a, **k: "Build")
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 0.0)
    monkeypatch.setattr(engine, "_build_margin", lambda *a, **k: None)
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: (type_id, 1, f"Item{type_id}", 1.0, 1, 1, 0, None))
    monkeypatch.setattr(storage, "get_blueprint_time", lambda blueprint_id, activity_id: 100.0)
    monkeypatch.setattr(engine, "_current_stock", lambda type_id, *a, **k: current_stock_by_id[type_id])
    monkeypatch.setattr(engine, "_stock_on_hand", lambda type_id, *a, **k: current_stock_by_id[type_id])
    monkeypatch.setattr(engine, "job_category", lambda type_id: "Reactions")
    monkeypatch.setattr(engine, "character_slot_overview", lambda: [
        CharacterSlotRow(character_name="Alice", job_type="Reactions", total_slots=15, used_slots=0, free_slots=15),
    ])

    stock_targets = [(1, "ItemA", 10, 0, 0), (2, "ItemB", 40, 0, 0), (3, "ItemC", 700, 0, 0)]
    monkeypatch.setattr(engine, "_PlanContext", _make_fake_plan_context(stock_targets))

    cfg = ProductionConfig(component_overbuild=0.0)
    result = engine.plan_asset_optimized(cfg)

    jobs_by_id = {job.type_id: job for job in result["jobs"]}
    assert (jobs_by_id[1].runs_ready_now, jobs_by_id[2].runs_ready_now, jobs_by_id[3].runs_ready_now) == (10, 20, 70)
    assert (jobs_by_id[1].stock_coverage, jobs_by_id[2].stock_coverage, jobs_by_id[3].stock_coverage) == (0.0, 0.5, 0.9)
    assert jobs_by_id[1].recommended_slots == 2   # 500s per slot
    assert jobs_by_id[2].recommended_slots == 3   # 667s per slot
    assert jobs_by_id[3].recommended_slots == 10  # 700s per slot
    assert sum(j.recommended_slots for j in jobs_by_id.values()) == 15  # sums to the real pool


@pg_helpers.postgres_required()
def test_plan_asset_optimized_slot_split_follows_job_time_not_coverage(monkeypatch, tenant):
    # ItemA has few ready runs (10) but each takes 100s (1000s total); ItemB
    # has 90 ready runs at 1s each (90s total) and the lower stock_coverage.
    # Since 2026-10-10 the split minimizes the time until everything is done,
    # so ItemA gets every spare slot. Backup targets scaled up so ItemA's
    # coverage (0.9) doesn't eat into its stated 10 ready runs.
    bp_by_id = {1: (101, 11, 1), 2: (102, 11, 1)}
    time_by_bp = {101: 100.0, 102: 1.0}
    current_stock_by_id = {1: 90.0, 2: 0.0}  # coverage vs backup 100/90 -> 0.9/0.0
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Reaction", bp_by_id[type_id]))
    monkeypatch.setattr(storage, "get_blueprint_materials", lambda blueprint_id, activity_id: [])
    monkeypatch.setattr(engine, "_activity_mods", lambda *a, **k: (1.0, 1.0, 0.0))
    monkeypatch.setattr(engine, "_buy_or_build_decision", lambda *a, **k: "Build")
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 0.0)
    monkeypatch.setattr(engine, "_build_margin", lambda *a, **k: None)
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: (type_id, 1, f"Item{type_id}", 1.0, 1, 1, 0, None))
    monkeypatch.setattr(storage, "get_blueprint_time", lambda blueprint_id, activity_id: time_by_bp[blueprint_id])
    monkeypatch.setattr(engine, "_current_stock", lambda type_id, *a, **k: current_stock_by_id[type_id])
    monkeypatch.setattr(engine, "_stock_on_hand", lambda type_id, *a, **k: current_stock_by_id[type_id])
    monkeypatch.setattr(engine, "job_category", lambda type_id: "Reactions")
    monkeypatch.setattr(engine, "character_slot_overview", lambda: [
        CharacterSlotRow(character_name="Alice", job_type="Reactions", total_slots=10, used_slots=0, free_slots=10),
    ])

    stock_targets = [(1, "ItemA", 100, 0, 0), (2, "ItemB", 90, 0, 0)]
    monkeypatch.setattr(engine, "_PlanContext", _make_fake_plan_context(stock_targets))

    cfg = ProductionConfig(component_overbuild=0.0)
    result = engine.plan_asset_optimized(cfg)

    jobs_by_id = {job.type_id: job for job in result["jobs"]}
    assert jobs_by_id[1].runs_ready_now == 10
    assert jobs_by_id[2].runs_ready_now == 90
    assert jobs_by_id[1].recommended_slots == 9    # 1000s of work -> ~111s per slot
    assert jobs_by_id[2].recommended_slots == 1    # 90s of work fits one slot
    assert sum(j.recommended_slots for j in jobs_by_id.values()) == 10


def _ready_reaction_plan(monkeypatch, stock_targets, free_slots, cfg, time_by_type=None,
                         job_category_by_id=None, current_stock_by_id=None):
    """Minimal plan_asset_optimized setup for slot-recommendation tests:
    every stock target is a fully-ready job (no materials). time_by_type is
    per-type-id blueprint time in seconds (default 100). job_category_by_id
    defaults every type to Reactions. current_stock_by_id overrides the
    default 0.0-for-everyone stock (and therefore stock_coverage), keyed by
    type_id - needed for tests where slot *priority order* matters, not
    just the pool size."""
    bp_by_id = {tid: (100 + tid, 11, 1) for tid, *_ in stock_targets}
    times = time_by_type or {}
    cats = job_category_by_id or {}
    stocks = current_stock_by_id or {}
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Reaction", bp_by_id[type_id]))
    monkeypatch.setattr(storage, "get_blueprint_materials", lambda blueprint_id, activity_id: [])
    monkeypatch.setattr(engine, "_activity_mods", lambda *a, **k: (1.0, 1.0, 0.0))
    monkeypatch.setattr(engine, "_buy_or_build_decision", lambda *a, **k: "Build")
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 0.0)
    monkeypatch.setattr(engine, "_build_margin", lambda *a, **k: None)
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: (type_id, 1, f"Item{type_id}", 1.0, 1, 1, 0, None))
    monkeypatch.setattr(
        storage, "get_blueprint_time",
        lambda blueprint_id, activity_id: times.get(blueprint_id - 100, 100.0),
    )
    monkeypatch.setattr(engine, "_current_stock", lambda type_id, *a, **k: stocks.get(type_id, 0.0))
    monkeypatch.setattr(engine, "_stock_on_hand", lambda type_id, *a, **k: stocks.get(type_id, 0.0))
    monkeypatch.setattr(engine, "job_category", lambda type_id: cats.get(type_id, "Reactions"))
    monkeypatch.setattr(engine, "character_slot_overview", lambda: [
        CharacterSlotRow(character_name="Alice", job_type="Reactions",
                         total_slots=free_slots, used_slots=0, free_slots=free_slots),
        CharacterSlotRow(character_name="Alice", job_type="Manufacturing",
                         total_slots=free_slots, used_slots=0, free_slots=free_slots),
    ])
    monkeypatch.setattr(engine, "_PlanContext", _make_fake_plan_context(stock_targets))
    return engine.plan_asset_optimized(cfg)


@pg_helpers.postgres_required()
def test_plan_asset_optimized_days_target_none_uses_the_whole_pool(monkeypatch, tenant):
    # asset_plan_slot_days_target=None: the whole 10-slot pool is spread to
    # finish 1000/2000/7000s of ready work as early as possible (1000s per
    # slot at most), regardless of stock_coverage.
    cfg = ProductionConfig(component_overbuild=0.0, asset_plan_slot_days_target=None)
    result = _ready_reaction_plan(
        monkeypatch,
        [(1, "ItemA", 10, 0, 0), (2, "ItemB", 40, 0, 0), (3, "ItemC", 700, 0, 0)],
        free_slots=10, cfg=cfg,
        current_stock_by_id={1: 0.0, 2: 20.0, 3: 630.0},  # coverage 0.0 / 0.5 / 0.9
    )
    jobs_by_id = {job.type_id: job for job in result["jobs"]}
    assert (jobs_by_id[1].runs_ready_now, jobs_by_id[2].runs_ready_now, jobs_by_id[3].runs_ready_now) == (10, 20, 70)
    assert jobs_by_id[1].recommended_slots == 1
    assert jobs_by_id[2].recommended_slots == 2
    assert jobs_by_id[3].recommended_slots == 7
    assert sum(j.recommended_slots for j in jobs_by_id.values()) == 10


@pg_helpers.postgres_required()
def test_plan_asset_optimized_days_target_surplus_uses_slots_up_to_ready_runs(monkeypatch, tenant):
    # 20 free slots, 5 + 3 ready runs of one day each. The target is only a
    # maximum (user request 2026-10-10) - it never leaves slots free - so each
    # job gets one slot per ready run; the rest stay free only because there
    # are no more runs to put on them.
    day = 86400.0
    cfg = ProductionConfig(component_overbuild=0.0, asset_plan_slot_days_target=1.0)
    result = _ready_reaction_plan(
        monkeypatch,
        [(1, "ItemA", 5, 0, 0), (2, "ItemB", 3, 0, 0)],
        free_slots=20, cfg=cfg, time_by_type={1: day, 2: day},
    )
    jobs_by_id = {job.type_id: job for job in result["jobs"]}
    assert jobs_by_id[1].recommended_slots == 5
    assert jobs_by_id[2].recommended_slots == 3
    assert sum(j.recommended_slots for j in jobs_by_id.values()) == 8  # capped by ready runs, not by the target


@pg_helpers.postgres_required()
def test_plan_asset_optimized_days_target_does_not_change_the_split(monkeypatch, tenant):
    # Own 1-day needs are 2 (ItemA) + 8 (ItemB) against only 5 free slots -
    # the target is out of reach. The slot split is the same fastest split
    # as without a target (both start, ItemB gets the 3 spare slots), but no
    # slot is loaded past the target. ItemA's backup is scaled up (4, not 2) so its 0.5
    # coverage doesn't also shrink its own need below the stated 2.
    day = 86400.0
    cfg = ProductionConfig(component_overbuild=0.0, asset_plan_slot_days_target=1.0)
    result = _ready_reaction_plan(
        monkeypatch,
        [(1, "ItemA", 4, 0, 0), (2, "ItemB", 8, 0, 0)],
        free_slots=5, cfg=cfg, time_by_type={1: day, 2: day},
        current_stock_by_id={1: 2.0, 2: 0.0},  # coverage 0.5 / 0.0
    )
    jobs_by_id = {job.type_id: job for job in result["jobs"]}
    assert (jobs_by_id[1].runs_ready_now, jobs_by_id[2].runs_ready_now) == (2, 8)
    assert jobs_by_id[1].recommended_slots == 1
    assert jobs_by_id[2].recommended_slots == 4
    assert sum(j.recommended_slots for j in jobs_by_id.values()) == 5
    # The target is a hard maximum per slot: one 1-day run per slot, the
    # other runs (1 of ItemA, 4 of ItemB) wait for the next round.
    assert (jobs_by_id[1].runs_per_slot, jobs_by_id[2].runs_per_slot) == (1, 1)
    assert jobs_by_id[1].days_to_complete_at_recommended_slots == pytest.approx(1.0)
    assert jobs_by_id[2].days_to_complete_at_recommended_slots == pytest.approx(1.0)


@pg_helpers.postgres_required()
def test_plan_asset_optimized_days_to_complete_computed_in_both_modes(monkeypatch, tenant):
    # Informational in both modes whenever recommended_slots > 0 - not gated
    # on asset_plan_slot_days_target. Default 2/3/10 split of 15 slots (see
    # the dedicated split test above).
    # Days-target surplus case: 5 slots for 5 * 86400s of work -> exactly
    # 1.0 day.
    cfg_default = ProductionConfig(component_overbuild=0.0, asset_plan_slot_days_target=None)
    default = _ready_reaction_plan(
        monkeypatch,
        [(1, "ItemA", 10, 0, 0), (2, "ItemB", 40, 0, 0), (3, "ItemC", 700, 0, 0)],
        free_slots=15, cfg=cfg_default,
        current_stock_by_id={1: 0.0, 2: 20.0, 3: 630.0},  # coverage 0.0 / 0.5 / 0.9 (backup scaled up - see above)
    )
    jobs_by_id = {job.type_id: job for job in default["jobs"]}
    assert (jobs_by_id[1].runs_ready_now, jobs_by_id[2].runs_ready_now) == (10, 20)
    assert jobs_by_id[1].recommended_slots == 2
    assert jobs_by_id[1].days_to_complete_at_recommended_slots == pytest.approx((10 * 100.0 / 2) / 86400)
    assert jobs_by_id[2].recommended_slots == 3
    assert jobs_by_id[2].runs_per_slot == 7  # ceil(20 / 3)
    assert jobs_by_id[2].days_to_complete_at_recommended_slots == pytest.approx((7 * 100.0) / 86400)
    assert jobs_by_id[3].recommended_slots == 10
    assert jobs_by_id[3].days_to_complete_at_recommended_slots == pytest.approx((70 * 100.0 / 10) / 86400)

    day = 86400.0
    cfg_target = ProductionConfig(component_overbuild=0.0, asset_plan_slot_days_target=1.0)
    targeted = _ready_reaction_plan(
        monkeypatch,
        [(1, "ItemA", 5, 0, 0)],
        free_slots=10, cfg=cfg_target, time_by_type={1: day},
    )
    job = targeted["jobs"][0]
    assert job.recommended_slots == 5
    assert job.days_to_complete_at_recommended_slots == pytest.approx(1.0)


@pg_helpers.postgres_required()
def test_plan_asset_optimized_days_to_complete_none_when_no_slots_or_ineligible(monkeypatch, tenant):
    # None when recommended_slots is 0 (pool empty) or the job isn't in a
    # recommendation category (Equipment) - same "nothing to report" as
    # recommended_slots itself.
    cfg = ProductionConfig(component_overbuild=0.0)
    empty_pool = _ready_reaction_plan(
        monkeypatch, [(1, "ItemA", 5, 0, 0)], free_slots=0, cfg=cfg,
    )
    empty_job = empty_pool["jobs"][0]
    assert empty_job.recommended_slots == 0
    assert empty_job.days_to_complete_at_recommended_slots is None
    assert empty_job.runs_per_slot is None

    ineligible = _ready_reaction_plan(
        monkeypatch,
        [(1, "ItemP", 5, 0, 0), (2, "ItemQ", 5, 0, 0)],
        free_slots=3, cfg=cfg, job_category_by_id={1: "Reactions", 2: "Equipment"},
    )
    jobs_by_id = {job.type_id: job for job in ineligible["jobs"]}
    assert jobs_by_id[1].recommended_slots == 3
    assert jobs_by_id[1].runs_per_slot == 2  # ceil(5 / 3)
    assert jobs_by_id[1].days_to_complete_at_recommended_slots == pytest.approx((2 * 100.0) / 86400)
    assert jobs_by_id[2].recommended_slots is None
    assert jobs_by_id[2].days_to_complete_at_recommended_slots is None


# ------------------------------------------------------------- plan_production
def _make_fake_plan_context(stock_targets, manual_stock=None):
    class _FakeCtx:
        def __init__(self, cfg, extra_type_ids=()):
            self.stock_targets = stock_targets
            self.manual_stock = manual_stock or {}
            self.manual_overrides = {}
            self.selected_decryptors = {}
            self.home = {}
            self.jita = {}
            self.cost_indices = {}
            self.adjusted_prices = {}
            self.adjusted_prices_available = True
            self.cost_indices_available = True
            self.prices_available = True
            self.price_data_stale_hours = None

        @property
        def job_costs_reliable(self):
            return self.adjusted_prices_available and self.cost_indices_available
    return _FakeCtx


@pg_helpers.postgres_required()
def test_plan_production_buy_list_falls_back_to_sde_category_when_no_job_category(monkeypatch, tenant):
    # Buy List's "category" prefers the build/rig bucket (job_category) but
    # falls back to the real SDE item category name for anything job_category
    # can't classify - job_category is None for anything without a blueprint,
    # which is most of what actually ends up on a Buy List (a raw mineral here
    # has no blueprint at all), so it correctly shows "Material", not empty.
    stock_targets = [(34, "Tritanium", 1, 0, 0)]
    monkeypatch.setattr(engine, "_PlanContext", _make_fake_plan_context(stock_targets))
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Input", None))  # no blueprint -> job_category is None
    monkeypatch.setattr(engine, "_current_stock", lambda *a, **k: 0.0)
    monkeypatch.setattr(engine, "_buy_or_build_decision", lambda *a, **k: "Buy")
    monkeypatch.setattr(storage, "get_type_category", lambda type_id: 4)  # 4 = Material
    monkeypatch.setattr(storage, "load_sde_category_names", lambda: {4: "Material", 6: "Ship"})

    result = engine.plan_production(ProductionConfig())

    assert {row.type_id: row.category for row in result["buy_list"]} == {34: "Material"}


def test_build_buy_list_prefers_job_category_over_commodity_sde_category(monkeypatch):
    # A buildable construction component (e.g. Capital Jump Bridge Array) is
    # filed under the misleading SDE category "Commodity" by CCP, even though
    # it's built with a specific structure/rig - so the Buy List shows its
    # build/rig bucket (job_category) instead. Raw materials with no such
    # bucket still fall back to the SDE category name (see the fallback test
    # above). This exercises _build_buy_list's category branch directly.
    monkeypatch.setattr(engine, "job_category", lambda tid: {24545: "Capital Components"}.get(tid))
    monkeypatch.setattr(storage, "get_sde_type", lambda tid: (
        tid, 0, {24545: "Capital Jump Bridge Array", 34: "Tritanium"}[tid], 1.0, 1, 0, 0, None))
    monkeypatch.setattr(storage, "get_type_category", lambda tid: {24545: 17, 34: 4}[tid])
    monkeypatch.setattr(storage, "load_sde_category_names", lambda: {17: "Commodity", 4: "Material"})
    monkeypatch.setattr(engine, "_haul_volume", lambda tid, cfg: 1.0)
    monkeypatch.setattr(engine.pricing, "buy_price", lambda *a, **k: 10.0)
    monkeypatch.setattr(engine.pricing, "buy_source", lambda *a, **k: "Jita")

    buy_totals = {24545: 5.0, 34: 100.0}
    rows = engine._build_buy_list(buy_totals, dict(buy_totals), ProductionConfig(), {}, {})

    by_id = {row.type_id: row.category for row in rows}
    assert by_id[24545] == "Capital Components"  # job_category, not "Commodity"
    assert by_id[34] == "Material"  # no job_category -> SDE category fallback


def test_open_buy_orders_in_the_hub_region_reduce_to_buy(monkeypatch):
    from eve_trader.production.models import BuyListEntry
    from eve_trader.realized import access as ledger_access
    from eve_trader.realized import db as ledger_db

    seen = {}
    monkeypatch.setattr(ledger_access, "shared_owners_for",
                        lambda kind, tool: seen.setdefault("owners", (kind, tool)) and [("character", 1)])

    def volume(owners, regions):
        seen["regions"] = regions
        return {34: 40.0, 35: 500.0}
    monkeypatch.setattr(ledger_db, "open_buy_order_volume", volume)
    rows = [
        BuyListEntry(34, "Tritanium", 100.0, 2.0, 200.0),
        BuyListEntry(35, "Pyerite", 50.0, 3.0, 150.0),
        BuyListEntry(36, "Mexallon", 10.0, None, None),
    ]
    engine._annotate_open_buy_orders(rows, ProductionConfig(hub_region_id=10000002))

    by_id = {r.type_id: r for r in rows}
    assert seen == {"owners": ("market_orders", "production"), "regions": {10000002}}
    assert (by_id[34].on_order, by_id[34].to_buy, by_id[34].total_price) == (40.0, 60.0, 120.0)
    assert (by_id[35].on_order, by_id[35].to_buy, by_id[35].total_price) == (50.0, 0.0, 0.0)
    assert (by_id[36].on_order, by_id[36].to_buy, by_id[36].total_price) == (0.0, 10.0, None)
    assert by_id[34].quantity == 100.0  # full demand stays for Sorting / PI
    assert [r.type_id for r in rows][0] == 34  # re-sorted by what is left to pay


def test_open_buy_orders_use_every_trade_hub_for_all_hubs(monkeypatch):
    from eve_trader import hubs
    from eve_trader.production.models import BuyListEntry
    from eve_trader.realized import access as ledger_access
    from eve_trader.realized import db as ledger_db

    seen = {}
    monkeypatch.setattr(ledger_access, "shared_owners_for", lambda kind, tool: [])
    monkeypatch.setattr(ledger_db, "open_buy_order_volume",
                        lambda owners, regions: seen.setdefault("regions", regions) and {})
    engine._annotate_open_buy_orders([BuyListEntry(34, "Tritanium", 1.0, 1.0, 1.0)],
                                     ProductionConfig(hub_region_id=hubs.ALL_HUBS))
    assert seen["regions"] == set(hubs.TRADE_HUBS)


@pg_helpers.postgres_required()
def test_plan_production_drops_demand_entirely_when_build_margin_fails_min_margin(monkeypatch, tenant):
    # Real bug reported live: Ishtar/Golem (build margin 2.5%/10.7%, both
    # below the 15% default min_margin) showed up as ~10B ISK Buy List
    # entries purely because the tool used to fall back to force-buying an
    # unprofitable-to-build stock target instead of dropping its demand -
    # confirmed with the user (2026-08-01) that doesn't make sense ("wenn es
    # sich nicht lohnt sie zu bauen, wieso sollte ich sie kaufen?"): if
    # building isn't profitable, buying isn't assumed to be either, so the
    # item should appear in neither buy_list nor build_list at all.
    stock_targets = [
        (10, "GoodMargin", 1, 0, 0),
        (20, "BadMargin", 1, 0, 0),
    ]
    monkeypatch.setattr(engine, "_PlanContext", _make_fake_plan_context(stock_targets))
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Tech I", (100 + type_id, 1, 1.0)))
    monkeypatch.setattr(storage, "get_blueprint_materials", lambda blueprint_id, activity_id: [])
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 100.0)
    monkeypatch.setattr(engine, "_current_stock", lambda *a, **k: 0.0)
    monkeypatch.setattr(engine, "_buy_or_build_decision", lambda *a, **k: "Build")
    margins = {10: 0.50, 20: 0.05}  # GoodMargin clears min_margin=0.15, BadMargin doesn't
    monkeypatch.setattr(engine, "_build_margin", lambda type_id, *a, **k: margins[type_id])

    cfg = ProductionConfig(min_margin=0.15)
    result = engine.plan_production(cfg)

    assert {row.type_id for row in result["build_list"]} == {10}  # only GoodMargin was built
    assert {row.type_id for row in result["buy_list"]} == set()  # BadMargin was NOT bought as a fallback

    # Regardless of margin, the real shortfall is still reported for display
    # (InventoryRow/total_missing) - only the buy/build recommendation is gated.
    inventory_by_id = {row.type_id: row for row in result["inventory"]}
    assert inventory_by_id[20].total_missing == 1.0


@pg_helpers.postgres_required()
def test_plan_production_build_list_includes_margin_home(monkeypatch, tenant):
    # GitHub issue #38: BuildJobEntry.margin comes from margin_home, never
    # margin_jita - Production sells only at C-J. margin_home itself is
    # mocked here (its own pricing math has its own dedicated tests) - this
    # only confirms plan_production's BuildJobEntry construction actually
    # wires the field through with the right type_id/home/cfg.
    stock_targets = [(10, "Widget", 1, 0, 0)]
    monkeypatch.setattr(engine, "_PlanContext", _make_fake_plan_context(stock_targets))
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Tech I", (110, 1, 1.0)))
    monkeypatch.setattr(storage, "get_blueprint_materials", lambda blueprint_id, activity_id: [])
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 100.0)
    monkeypatch.setattr(engine, "_current_stock", lambda *a, **k: 0.0)
    monkeypatch.setattr(engine, "_buy_or_build_decision", lambda *a, **k: "Build")
    monkeypatch.setattr(engine, "_build_margin", lambda *a, **k: 1.0)  # clears the min_margin gate
    monkeypatch.setattr(engine, "margin_home", lambda type_id, *a, **k: 0.9 if type_id == 10 else None)

    cfg = ProductionConfig(min_margin=0.0)
    result = engine.plan_production(cfg)

    build_by_id = {row.type_id: row for row in result["build_list"]}
    assert build_by_id[10].margin == pytest.approx(0.9)


@pg_helpers.postgres_required()
def test_plan_production_build_list_includes_job_cost(monkeypatch, tenant):
    # Confirmed with the user 2026-09-16: the Special Order Buy List total is
    # materials-only, so BuildJobEntry needs its own job_cost (the facility-
    # fee-only slice of unit_build_cost, per unit) to show the other half of
    # what a build actually costs. job_cost = EIV * job_cost_rate /
    # product_qty, mirroring _unit_cost's own local job_cost var - EIV here
    # is 10 units of material 99 at its adjusted_price (1000), times a
    # (mocked) job_cost_rate of 0.05, over product_qty 1 -> 500.
    stock_targets = [(10, "Widget", 1, 0, 0)]
    ctx_cls = _make_fake_plan_context(stock_targets)
    real_init = ctx_cls.__init__

    def fake_init(self, cfg, extra_type_ids=()):
        real_init(self, cfg)
        self.adjusted_prices = {99: 1000.0}
    monkeypatch.setattr(ctx_cls, "__init__", fake_init)
    monkeypatch.setattr(engine, "_PlanContext", ctx_cls)
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Tech I", (110, 1, 1.0)))
    monkeypatch.setattr(storage, "get_blueprint_materials", lambda blueprint_id, activity_id: [(99, 10.0)])
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 100.0)
    monkeypatch.setattr(engine, "_current_stock", lambda *a, **k: 0.0)
    monkeypatch.setattr(engine, "_buy_or_build_decision", lambda *a, **k: "Build")
    monkeypatch.setattr(engine, "_build_margin", lambda *a, **k: 1.0)
    monkeypatch.setattr(engine, "_job_cost_rate", lambda *a, **k: 0.05)

    cfg = ProductionConfig(min_margin=0.0)
    result = engine.plan_production(cfg)

    build_by_id = {row.type_id: row for row in result["build_list"]}
    assert build_by_id[10].job_cost == pytest.approx(500.0)


@pg_helpers.postgres_required()
def test_plan_production_build_list_handles_tech_ii_item_via_t2_memo(monkeypatch, tenant):
    """Regression test for a real production outage (2026-08-30, commit
    846eef4): _tech_ii_mods' memo cache was widened from a 3-tuple to a
    4-tuple (business-logic audit's Tech III relic fix, commit d6af047), but
    two sites read t2_memo[...] directly - bypassing the _tech_ii_mods(...)
    call itself, so grepping for that call site never caught them - and
    still unpacked it as a 3-tuple, raising "ValueError: too many values to
    unpack (expected 3)" in production. Every existing plan_production test
    before this one mocked classify_activity to always return "Tech I",
    which never exercises the `product_activity == "Tech II" and
    product_type_id in t2_memo` branch at all - confirmed the actual gap
    that let this ship. _tech_ii_mods is deliberately NOT mocked here (only
    classify_activity is) so it runs for real and genuinely populates
    t2_memo via its own fallback path (no invention recipe exists for this
    fake type_id), matching exactly how the live crash happened."""
    stock_targets = [(10, "T2 Widget", 1, 0, 0)]
    monkeypatch.setattr(engine, "_PlanContext", _make_fake_plan_context(stock_targets))
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Tech II", (110, 1, 1.0)))
    monkeypatch.setattr(storage, "get_blueprint_materials", lambda blueprint_id, activity_id: [])
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 100.0)
    monkeypatch.setattr(engine, "_current_stock", lambda *a, **k: 0.0)
    monkeypatch.setattr(engine, "_buy_or_build_decision", lambda *a, **k: "Build")
    monkeypatch.setattr(engine, "_build_margin", lambda *a, **k: 1.0)
    monkeypatch.setattr(engine, "margin_home", lambda type_id, *a, **k: 0.9 if type_id == 10 else None)

    cfg = ProductionConfig(min_margin=0.0)
    result = engine.plan_production(cfg)  # must not raise ValueError

    assert {row.type_id for row in result["build_list"]} == {10}
    # activity is the EVE job type; tech_level is what the Tech Level filter groups on
    assert [(row.activity, row.tech_level) for row in result["build_list"]] == [("Manufacturing", "Tech II")]


@pg_helpers.postgres_required()
def test_plan_production_invention_list_nets_off_owned_bpc_runs(monkeypatch, tenant):
    """Real bug reported live, 2026-08-30: recommended_invention_runs stayed
    positive even when stockpile_pct already showed full BPC coverage,
    because bpcs_needed/recommended_invention_runs were derived from
    runs_needed alone - t2_bpc_owned (runs remaining on owned-but-not-yet-
    built T2 BPCs) was never subtracted first. Two stock targets: one where
    owned BPC runs fully cover the shortfall (must recommend 0 further
    invention attempts), one where they only partially cover it (must
    recommend invention for exactly the remainder, not the full shortfall)."""
    stock_targets = [
        (10, "FullyCoveredByOwnedBpc", 10, 0, 0),
        (20, "PartiallyCoveredByOwnedBpc", 10, 0, 0),
    ]
    monkeypatch.setattr(engine, "_PlanContext", _make_fake_plan_context(stock_targets))
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Tech II", (100 + type_id, 1, 1.0)))
    monkeypatch.setattr(storage, "get_blueprint_materials", lambda blueprint_id, activity_id: [])
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 100.0)
    monkeypatch.setattr(engine, "_current_stock", lambda *a, **k: 0.0)
    monkeypatch.setattr(engine, "_buy_or_build_decision", lambda *a, **k: "Build")
    monkeypatch.setattr(engine, "_build_margin", lambda *a, **k: 1.0)
    monkeypatch.setattr(engine, "margin_home", lambda *a, **k: 0.9)

    def fake_chosen(blueprint_id):
        return InventionResult(
            t1_blueprint_type_id=1000 + blueprint_id, t1_blueprint_name="Fake T1 BPO",
            product_type_id=blueprint_id, product_name="Fake T2 Product", decryptor="None",
            probability=1.0, output_runs=5.0, datacore_cost=0.0, decryptor_cost=0.0, relic_cost=0.0,
            total_attempt_cost=0.0, expected_cost_per_success=0.0, expected_cost_per_run=0.0,
            me=10, te=20, material_savings_per_run=0.0, net_cost_per_run=0.0,
        )
    monkeypatch.setattr(engine, "_tech_ii_mods",
                         lambda type_id, blueprint_id, *a, **k: (1.0, 1.0, "None", fake_chosen(blueprint_id)))
    # 110 = FullyCoveredByOwnedBpc's blueprint_id (100 + type_id 10), owns
    # all 10 runs it needs; 120 = PartiallyCoveredByOwnedBpc's, owns 4 of 10.
    owned = {110: 10, 120: 4}
    monkeypatch.setattr(engine, "_available_blueprint_copies", lambda blueprint_id, loc, **kwargs: owned[blueprint_id])

    # 1x buffer isolates owned-BPC netting against the manufacturing
    # shortfall (the bug this test documents). The 4x stockpile-buffer
    # tests live in test_invention_need_row_bpc_buffer_*.
    cfg = ProductionConfig(min_margin=0.0, bpc_inventory=1.0)
    result = engine.plan_production(cfg)

    by_type = {row.type_id: row for row in result["invention_list"]}
    assert by_type[10].t2_bpc_owned == 10
    assert by_type[10].bpcs_needed == 0
    assert by_type[10].recommended_invention_runs == 0
    assert by_type[10].stockpile_pct == 100.0

    assert by_type[20].t2_bpc_owned == 4
    assert by_type[20].bpcs_needed == 2  # ceil((10 - 4) / 5) - only the remainder, not the full 10
    assert by_type[20].recommended_invention_runs == 2
    assert by_type[20].stockpile_pct == 40.0


@pg_helpers.postgres_required()
def test_plan_production_invention_stockpile_pct_counts_market_targets_too(monkeypatch, tenant):
    """Real bug reported live, 2026-08-31: stockpile_pct's target was
    computed from backup_stock alone, while runs_needed/bpcs_needed on the
    very same row are computed from the full target (backup_stock plus
    home/Jita market-listing targets, via _total_missing). A stock target
    with backup_stock=0 but a real Jita market target forced the
    stockpile_pct target to 0, which forced stockpile_pct itself to a
    hardcoded 0% no matter how many BPC runs were actually owned - even
    while bpcs_needed on the same row correctly showed 0 (fully covered)."""
    stock_targets = [(10, "MarketOnlyStockTarget", 0, 0, 10)]
    monkeypatch.setattr(engine, "_PlanContext", _make_fake_plan_context(stock_targets))
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Tech II", (100 + type_id, 1, 1.0)))
    monkeypatch.setattr(storage, "get_blueprint_materials", lambda blueprint_id, activity_id: [])
    monkeypatch.setattr(storage, "sell_order_qty_in_region", lambda *a, **k: 0.0)
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 100.0)
    monkeypatch.setattr(engine, "_current_stock", lambda *a, **k: 0.0)
    monkeypatch.setattr(engine, "_buy_or_build_decision", lambda *a, **k: "Build")
    monkeypatch.setattr(engine, "_build_margin", lambda *a, **k: 1.0)
    monkeypatch.setattr(engine, "margin_home", lambda *a, **k: 0.9)

    def fake_chosen(blueprint_id):
        return InventionResult(
            t1_blueprint_type_id=1000 + blueprint_id, t1_blueprint_name="Fake T1 BPO",
            product_type_id=blueprint_id, product_name="Fake T2 Product", decryptor="None",
            probability=1.0, output_runs=5.0, datacore_cost=0.0, decryptor_cost=0.0, relic_cost=0.0,
            total_attempt_cost=0.0, expected_cost_per_success=0.0, expected_cost_per_run=0.0,
            me=10, te=20, material_savings_per_run=0.0, net_cost_per_run=0.0,
        )
    monkeypatch.setattr(engine, "_tech_ii_mods",
                         lambda type_id, blueprint_id, *a, **k: (1.0, 1.0, "None", fake_chosen(blueprint_id)))
    # 110 = MarketOnlyStockTarget's blueprint_id (100 + type_id 10), owns 10
    # of the 10 runs its Jita market target needs.
    monkeypatch.setattr(engine, "_available_blueprint_copies", lambda blueprint_id, loc, **kwargs: 10)

    # 1x buffer: owned runs fully covering the Jita market target must still
    # show bpcs_needed=0. Default 4x would keep inventing a BPC buffer.
    cfg = ProductionConfig(min_margin=0.0, bpc_inventory=1.0)
    result = engine.plan_production(cfg)

    row = next(r for r in result["invention_list"] if r.type_id == 10)
    assert row.t2_bpc_owned == 10
    assert row.bpcs_needed == 0
    assert row.stockpile_pct == 100.0


@pg_helpers.postgres_required()
def test_plan_production_invention_stockpile_pct_uncapped_above_100(monkeypatch, tenant):
    """Confirmed with the user, 2026-08-31: owning more T2 BPC runs than the
    fixed target calls for is a real, useful signal ("you're over-invented
    on this one"), not something to flatten to the same 100% a
    right-on-target row would also show."""
    stock_targets = [(10, "OverInventedStockTarget", 10, 0, 0)]
    monkeypatch.setattr(engine, "_PlanContext", _make_fake_plan_context(stock_targets))
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Tech II", (100 + type_id, 1, 1.0)))
    monkeypatch.setattr(storage, "get_blueprint_materials", lambda blueprint_id, activity_id: [])
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 100.0)
    monkeypatch.setattr(engine, "_current_stock", lambda *a, **k: 0.0)
    monkeypatch.setattr(engine, "_buy_or_build_decision", lambda *a, **k: "Build")
    monkeypatch.setattr(engine, "_build_margin", lambda *a, **k: 1.0)
    monkeypatch.setattr(engine, "margin_home", lambda *a, **k: 0.9)

    def fake_chosen(blueprint_id):
        return InventionResult(
            t1_blueprint_type_id=1000 + blueprint_id, t1_blueprint_name="Fake T1 BPO",
            product_type_id=blueprint_id, product_name="Fake T2 Product", decryptor="None",
            probability=1.0, output_runs=5.0, datacore_cost=0.0, decryptor_cost=0.0, relic_cost=0.0,
            total_attempt_cost=0.0, expected_cost_per_success=0.0, expected_cost_per_run=0.0,
            me=10, te=20, material_savings_per_run=0.0, net_cost_per_run=0.0,
        )
    monkeypatch.setattr(engine, "_tech_ii_mods",
                         lambda type_id, blueprint_id, *a, **k: (1.0, 1.0, "None", fake_chosen(blueprint_id)))
    # 110 = OverInventedStockTarget's blueprint_id (100 + type_id 10), owns
    # 30 runs against a backup_stock target of only 10 - 3x over target.
    monkeypatch.setattr(engine, "_available_blueprint_copies", lambda blueprint_id, loc, **kwargs: 30)

    # 1x buffer: the target is the 10 backup runs themselves.
    cfg = ProductionConfig(min_margin=0.0, bpc_inventory=1.0)
    result = engine.plan_production(cfg)

    row = next(r for r in result["invention_list"] if r.type_id == 10)
    assert row.t2_bpc_owned == 30
    assert row.stockpile_pct == pytest.approx(300.0)


@pg_helpers.postgres_required()
def test_plan_production_invention_stockpile_pct_owned_bpcs_not_zero_when_target_is_zero(monkeypatch, tenant):
    """Live report: Equite II (and similar) showed 0% stockpile despite
    owned T2 BPC runs, because a configured Tech II stock target with
    backup+home+Jita all 0 forced target_stock_runs to 0, which hardcoded
    stockpile_pct to 0% no matter how many BPC runs were actually owned.
    Same class of bug as test_plan_production_invention_stockpile_pct_
    counts_market_targets_too (2026-08-31), just the remaining 'no target
    at all' branch. Owning copies against a nothing-to-cover target is
    covered, not empty."""
    stock_targets = [(10, "ZeroTargetWithOwnedBpcs", 0, 0, 0)]
    monkeypatch.setattr(engine, "_PlanContext", _make_fake_plan_context(stock_targets))
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Tech II", (100 + type_id, 1, 1.0)))
    monkeypatch.setattr(storage, "get_blueprint_materials", lambda blueprint_id, activity_id: [])
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 100.0)
    monkeypatch.setattr(engine, "_current_stock", lambda *a, **k: 0.0)
    monkeypatch.setattr(engine, "_buy_or_build_decision", lambda *a, **k: "Build")
    monkeypatch.setattr(engine, "_build_margin", lambda *a, **k: 1.0)
    monkeypatch.setattr(engine, "margin_home", lambda *a, **k: 0.9)

    def fake_chosen(blueprint_id):
        return InventionResult(
            t1_blueprint_type_id=1000 + blueprint_id, t1_blueprint_name="Fake T1 BPO",
            product_type_id=blueprint_id, product_name="Fake T2 Product", decryptor="None",
            probability=1.0, output_runs=5.0, datacore_cost=0.0, decryptor_cost=0.0, relic_cost=0.0,
            total_attempt_cost=0.0, expected_cost_per_success=0.0, expected_cost_per_run=0.0,
            me=10, te=20, material_savings_per_run=0.0, net_cost_per_run=0.0,
        )
    monkeypatch.setattr(engine, "_tech_ii_mods",
                         lambda type_id, blueprint_id, *a, **k: (1.0, 1.0, "None", fake_chosen(blueprint_id)))
    monkeypatch.setattr(engine, "_available_blueprint_copies", lambda blueprint_id, loc, **kwargs: 140)

    cfg = ProductionConfig(min_margin=0.0)
    result = engine.plan_production(cfg)

    row = next(r for r in result["invention_list"] if r.type_id == 10)
    assert row.t2_bpc_owned == 140
    assert row.stockpile_pct == 100.0


@pg_helpers.postgres_required()
def test_plan_production_invention_t2_bpc_owned_does_not_share_sibling_t2(monkeypatch, tenant):
    """Live report after the Equite II stockpile fix: Crow and Raptor both
    showed 507 T2 BPC runs. Condor Blueprint invents into *both* Crow and
    Raptor; get_invention_recipe's unfiltered fetchone() returns one sibling
    as chosen.product_type_id, so looking T2 BPCs up through that field
    counted the same copies on every row that shares the T1. t2_bpc_owned
    must use this item's own manufacturing blueprint instead."""
    stock_targets = [
        (10, "Crow", 10, 0, 0),
        (20, "Raptor", 10, 0, 0),
    ]
    monkeypatch.setattr(engine, "_PlanContext", _make_fake_plan_context(stock_targets))
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Tech II", (100 + type_id, 1, 1.0)))
    monkeypatch.setattr(storage, "get_blueprint_materials", lambda blueprint_id, activity_id: [])
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 100.0)
    monkeypatch.setattr(engine, "_current_stock", lambda *a, **k: 0.0)
    monkeypatch.setattr(engine, "_buy_or_build_decision", lambda *a, **k: "Build")
    monkeypatch.setattr(engine, "_build_margin", lambda *a, **k: 1.0)
    monkeypatch.setattr(engine, "margin_home", lambda *a, **k: 0.9)

    def fake_chosen(blueprint_id):
        return InventionResult(
            t1_blueprint_type_id=684, t1_blueprint_name="Condor Blueprint",
            # Same arbitrary sibling for both rows - the pre-fix recipe lookup.
            product_type_id=110, product_name="Crow Blueprint", decryptor="None",
            probability=1.0, output_runs=1.0, datacore_cost=0.0, decryptor_cost=0.0, relic_cost=0.0,
            total_attempt_cost=0.0, expected_cost_per_success=0.0, expected_cost_per_run=0.0,
            me=2, te=4, material_savings_per_run=0.0, net_cost_per_run=0.0,
        )
    monkeypatch.setattr(engine, "_tech_ii_mods",
                         lambda type_id, blueprint_id, *a, **k: (1.0, 1.0, "None", fake_chosen(blueprint_id)))
    owned = {110: 507, 120: 12}
    monkeypatch.setattr(engine, "_available_blueprint_copies", lambda blueprint_id, loc, **kwargs: owned.get(blueprint_id, 0))

    cfg = ProductionConfig(min_margin=0.0)
    result = engine.plan_production(cfg)

    by_type = {row.type_id: row for row in result["invention_list"]}
    assert by_type[10].t2_bpc_owned == 507
    assert by_type[20].t2_bpc_owned == 12


@pg_helpers.postgres_required()
def test_plan_production_invention_buffer_applies_when_item_is_fully_stocked(monkeypatch, tenant):
    """Decision 2: bpc_inventory multiplies the stock-target quantity, not
    today's missing. A fully-stocked T2 item with 0 owned BPCs still builds
    a 4x BPC-on-hand buffer."""
    stock_targets = [(10, "FullyStockedT2", 10, 0, 0)]
    monkeypatch.setattr(engine, "_PlanContext", _make_fake_plan_context(stock_targets))
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Tech II", (110, 1, 1.0)))
    monkeypatch.setattr(storage, "get_blueprint_materials", lambda blueprint_id, activity_id: [])
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 100.0)
    monkeypatch.setattr(engine, "_current_stock", lambda *a, **k: 10.0)  # missing == 0
    monkeypatch.setattr(engine, "_buy_or_build_decision", lambda *a, **k: "Build")
    monkeypatch.setattr(engine, "_build_margin", lambda *a, **k: 1.0)
    monkeypatch.setattr(engine, "margin_home", lambda *a, **k: 0.9)

    def fake_chosen(blueprint_id):
        return InventionResult(
            t1_blueprint_type_id=200, t1_blueprint_name="Fake T1 BPO",
            product_type_id=blueprint_id, product_name="Fake T2 Product", decryptor="None",
            probability=1.0, output_runs=5.0, datacore_cost=0.0, decryptor_cost=0.0, relic_cost=0.0,
            total_attempt_cost=0.0, expected_cost_per_success=0.0, expected_cost_per_run=0.0,
            me=10, te=20, material_savings_per_run=0.0, net_cost_per_run=0.0,
        )
    monkeypatch.setattr(engine, "_tech_ii_mods",
                         lambda type_id, blueprint_id, *a, **k: (1.0, 1.0, "None", fake_chosen(blueprint_id)))
    monkeypatch.setattr(engine, "_available_blueprint_copies", lambda blueprint_id, loc, **kwargs: 0)

    cfg = ProductionConfig(min_margin=0.0, bpc_inventory=4.0)
    result = engine.plan_production(cfg)
    row = next(r for r in result["invention_list"] if r.type_id == 10)
    assert row.bpc_target_runs == 40  # 4 * ceil(10 / 1)
    assert row.runs_needed == 40  # one demand: buffer target net of 0 owned
    assert row.bpcs_needed == 8  # ceil(40 / 5)
    assert row.recommended_invention_runs == 8
    assert row.t1_bpc_target_runs == 8  # 4 * ceil(ceil(10/5) / 1)


@pg_helpers.postgres_required()
def test_plan_special_order_invention_ignores_bpc_inventory_buffer(monkeypatch, tenant):
    """A one-off order invents exactly the ordered quantity even when
    cfg.bpc_inventory is the default 4.0."""
    monkeypatch.setattr(engine, "_PlanContext", _make_fake_special_order_context())
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Tech II", (110, 1, 1.0)))
    monkeypatch.setattr(storage, "get_blueprint_materials", lambda blueprint_id, activity_id: [])
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 100.0)
    monkeypatch.setattr(engine, "_current_stock", lambda *a, **k: 0.0)
    monkeypatch.setattr(engine, "_buy_or_build_decision", lambda *a, **k: "Build")

    def fake_chosen(blueprint_id):
        return InventionResult(
            t1_blueprint_type_id=200, t1_blueprint_name="Fake T1 BPO",
            product_type_id=blueprint_id, product_name="Fake T2 Product", decryptor="None",
            probability=1.0, output_runs=5.0, datacore_cost=0.0, decryptor_cost=0.0, relic_cost=0.0,
            total_attempt_cost=0.0, expected_cost_per_success=0.0, expected_cost_per_run=0.0,
            me=10, te=20, material_savings_per_run=0.0, net_cost_per_run=0.0,
        )
    monkeypatch.setattr(engine, "_tech_ii_mods",
                         lambda type_id, blueprint_id, *a, **k: (1.0, 1.0, "None", fake_chosen(blueprint_id)))
    monkeypatch.setattr(engine, "_available_blueprint_copies", lambda blueprint_id, loc, **kwargs: 0)

    items = [(10, "OneOffT2", 10.0)]
    result = engine.plan_special_order(
        items, ProductionConfig(bpc_inventory=4.0, min_margin=0.0), net_against_stock=False)
    row = next(r for r in result["invention_list"] if r.type_id == 10)
    assert row.runs_needed == 10
    assert row.bpc_target_runs == 10  # not 40
    assert row.bpcs_needed == 2  # ceil(10 / 5), today's formula
    assert row.recommended_invention_runs == 2


@pg_helpers.postgres_required()
def test_plan_production_manual_override_bypasses_the_margin_gate(monkeypatch, tenant):
    # A manual Build/Buy override (storage.manual_build_buy) is an explicit
    # user decision - the margin gate must not second-guess it.
    stock_targets = [(20, "BadMarginButOverridden", 1, 0, 0)]
    ctx_cls = _make_fake_plan_context(stock_targets)

    class _FakeCtxWithOverride(ctx_cls):
        def __init__(self, cfg, extra_type_ids=()):
            super().__init__(cfg)
            self.manual_overrides = {20: "Build"}

    monkeypatch.setattr(engine, "_PlanContext", _FakeCtxWithOverride)
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Tech I", (100 + type_id, 1, 1.0)))
    monkeypatch.setattr(storage, "get_blueprint_materials", lambda blueprint_id, activity_id: [])
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 100.0)
    monkeypatch.setattr(engine, "_current_stock", lambda *a, **k: 0.0)
    monkeypatch.setattr(engine, "_buy_or_build_decision", lambda *a, **k: "Build")
    monkeypatch.setattr(engine, "_build_margin", lambda *a, **k: 0.01)  # far below min_margin

    cfg = ProductionConfig(min_margin=0.15)
    result = engine.plan_production(cfg)

    assert {row.type_id for row in result["build_list"]} == {20}


@pg_helpers.postgres_required()
def test_plan_production_buy_list_on_hand_pct_for_a_top_level_raw_material_target(monkeypatch, tenant):
    # Real feature request: the Buy List should show what % of an item's
    # total demand is already on hand, not just the net quantity left to buy.
    stock_targets = [(30, "PartiallyStocked", 100, 0, 0)]  # backup_stock=100
    monkeypatch.setattr(engine, "_PlanContext", _make_fake_plan_context(stock_targets))
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Input", None))  # raw material, always "Buy"
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 100.0)
    monkeypatch.setattr(engine, "_current_stock", lambda *a, **k: 30.0)  # 30 of the 100 target already on hand
    monkeypatch.setattr(engine.pricing, "buy_price", lambda *a, **k: 10.0)
    monkeypatch.setattr(engine.pricing, "buy_source", lambda *a, **k: "Jita")
    monkeypatch.setattr(engine, "_haul_volume", lambda *a, **k: 1.0)

    cfg = ProductionConfig()
    result = engine.plan_production(cfg)

    row = next(r for r in result["buy_list"] if r.type_id == 30)
    assert row.quantity == 70.0  # 100 target - 30 on hand
    assert round(row.on_hand_pct, 1) == 30.0  # 30 of 100 = 30% already on hand


@pg_helpers.postgres_required()
def test_plan_production_buy_list_on_hand_pct_for_a_recursively_reached_material(monkeypatch, tenant):
    # Same "on hand %" column, but for an item reached only as a shared
    # material (not itself a stock target) - gross_demand must be tracked
    # inside _expand_all's netting step too, not just for top-level targets.
    stock_targets = [(1, "ItemA", 1, 0, 0)]
    monkeypatch.setattr(engine, "_PlanContext", _make_fake_plan_context(stock_targets))

    def fake_classify(type_id):
        return ("Tech I", (101, 1, 1.0)) if type_id == 1 else ("Input", None)
    monkeypatch.setattr(engine, "classify_activity", fake_classify)
    monkeypatch.setattr(storage, "get_blueprint_materials", lambda blueprint_id, activity_id: [(2, 10)])  # ItemA needs 10x Mineral
    monkeypatch.setattr(engine, "_activity_mods", lambda *a, **k: (1.0, 1.0, 0.0))
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 100.0)
    monkeypatch.setattr(engine, "_buy_or_build_decision", lambda type_id, *a, **k: "Build" if type_id == 1 else "Buy")
    monkeypatch.setattr(engine, "_build_margin", lambda *a, **k: 0.5)

    def fake_current_stock(type_id, manual_stock, cfg, bp):
        return 4.0 if type_id == 2 else 0.0  # 4 of the 10 needed Mineral already on hand
    monkeypatch.setattr(engine, "_current_stock", fake_current_stock)
    monkeypatch.setattr(engine.pricing, "buy_price", lambda *a, **k: 10.0)
    monkeypatch.setattr(engine.pricing, "buy_source", lambda *a, **k: "Jita")
    monkeypatch.setattr(engine, "_haul_volume", lambda *a, **k: 1.0)

    cfg = ProductionConfig(component_overbuild=0.0, min_margin=0.15)
    result = engine.plan_production(cfg)

    row = next(r for r in result["buy_list"] if r.type_id == 2)
    assert row.quantity == 6.0  # 10 gross - 4 on hand
    assert round(row.on_hand_pct, 1) == 40.0  # 4 of 10 = 40%


@pg_helpers.postgres_required()
def test_plan_production_persists_buy_list_via_save_latest_buy_list(monkeypatch, tenant):
    saved = []
    monkeypatch.setattr(storage, "save_latest_buy_list", lambda rows: saved.append(list(rows)))
    stock_targets = [(34, "Tritanium", 1, 0, 0)]
    monkeypatch.setattr(engine, "_PlanContext", _make_fake_plan_context(stock_targets))
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Input", None))
    monkeypatch.setattr(engine, "_current_stock", lambda *a, **k: 0.0)
    monkeypatch.setattr(engine, "_buy_or_build_decision", lambda *a, **k: "Buy")
    monkeypatch.setattr(storage, "get_type_category", lambda type_id: 4)
    monkeypatch.setattr(storage, "load_sde_category_names", lambda: {4: "Material"})

    result = engine.plan_production(ProductionConfig())

    assert len(saved) == 1
    assert saved[0] == [(e.type_id, e.quantity) for e in result["buy_list"]]
    assert saved[0] == [(34, 1.0)]


@pg_helpers.postgres_required()
def test_plan_special_order_does_not_persist_buy_list(monkeypatch, tenant):
    saved = []
    monkeypatch.setattr(storage, "save_latest_buy_list", lambda rows: saved.append(list(rows)))
    items = [(34, "Tritanium", 1.0)]
    monkeypatch.setattr(engine, "_PlanContext", _make_fake_special_order_context())
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Input", None))
    monkeypatch.setattr(engine, "_current_stock", lambda *a, **k: 0.0)
    monkeypatch.setattr(engine, "_buy_or_build_decision", lambda *a, **k: "Buy")
    monkeypatch.setattr(storage, "get_type_category", lambda type_id: 4)
    monkeypatch.setattr(storage, "load_sde_category_names", lambda: {4: "Material"})
    monkeypatch.setattr(storage, "load_stock_targets", lambda: [])

    engine.plan_special_order(items, ProductionConfig(), net_against_stock=False)

    assert saved == []


@pg_helpers.postgres_required()
def test_plan_production_persisted_buy_list_ignores_sorting_intake_stash(monkeypatch, tenant):
    # Combined path for the live Platinum/Mexallon report: a huge stack in a
    # configured Wareneingang must not count as Production Ist, or
    # plan_production omits/shrinks that type on the buy list and Sorting
    # (which now reads the persisted list) still shows unclaimed.
    home = 1000000000001
    docs = Path(__file__).resolve().parent.parent / "docs"
    with psycopg.connect(pg_helpers.OWNER_DSN, autocommit=True) as conn:
        conn.execute((docs / "sorting_schema.sql").read_text(encoding="utf-8"))
        conn.execute((docs / "production_buy_list_schema.sql").read_text(encoding="utf-8"))
    pg_helpers.wipe_tables("character_assets", "sorting_intake_sources", "production_buy_list")
    storage.replace_assets("character_assets", [
        (9201, 36, home, "Hangar", 1_135_000, 0, "examplepilot5"),
    ])
    storage.add_sorting_intake_source("character", "Hangar", owner_name="examplepilot5")
    monkeypatch.setattr(storage, "save_latest_buy_list", _save_latest_buy_list_impl)
    monkeypatch.setattr(storage, "esi_incoming_industry_qty", lambda type_id, **_kwargs: {"runs": 0, "jobs": 0})

    stock_targets = [(1, "Widget", 1, 0, 0)]
    monkeypatch.setattr(engine, "_PlanContext", _make_fake_plan_context(stock_targets))

    def fake_classify(type_id):
        return ("Tech I", (101, 1, 1.0)) if type_id == 1 else ("Input", None)
    monkeypatch.setattr(engine, "classify_activity", fake_classify)
    monkeypatch.setattr(storage, "get_blueprint_materials", lambda blueprint_id, activity_id: [(36, 10)])
    monkeypatch.setattr(engine, "_activity_mods", lambda *a, **k: (1.0, 1.0, 0.0))
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 100.0)
    monkeypatch.setattr(engine, "_buy_or_build_decision",
                         lambda type_id, *a, **k: "Build" if type_id == 1 else "Buy")
    monkeypatch.setattr(engine, "_build_margin", lambda *a, **k: 0.5)
    monkeypatch.setattr(engine.pricing, "buy_price", lambda *a, **k: 10.0)
    monkeypatch.setattr(engine.pricing, "buy_source", lambda *a, **k: "Jita")
    monkeypatch.setattr(engine, "_haul_volume", lambda *a, **k: 1.0)
    monkeypatch.setattr(storage, "get_sde_type",
                         lambda type_id: (type_id, 1, {1: "Widget", 36: "Mexallon"}.get(type_id, str(type_id)),
                                          0.01, 1, 1, 0, None))
    monkeypatch.setattr(storage, "get_type_category", lambda type_id: 4 if type_id == 36 else 6)
    monkeypatch.setattr(storage, "load_sde_category_names", lambda: {4: "Material", 6: "Ship"})

    cfg = ProductionConfig(home_location_id=home, component_overbuild=0.0, min_margin=0.15)

    assert storage.esi_stock_at_location(36, None) == 1_135_000.0
    assert engine._current_stock(36, {}, cfg, None) == 0.0

    result = engine.plan_production(cfg)

    mex = next(row for row in result["buy_list"] if row.type_id == 36)
    assert mex.quantity == 10.0
    assert storage.load_latest_buy_list() == {36: 10.0}


# ---------------------------------------------------------------- logistics_status
def _pulls(row):
    return [(stop.location_id, stop.quantity) for stop in row.pull_from]


def _build_job(type_id=1, category="Advanced Components", job_runs=1, decryptor=None):
    from eve_trader.production.models import BuildJobEntry
    return BuildJobEntry(type_id=type_id, type_name=f"Item{type_id}", blueprint_type_id=type_id + 100,
                          activity="Manufacturing", quantity=job_runs, job_runs=job_runs, job_time_seconds=100.0,
                          unit_build_cost=None, decryptor=decryptor, job_category=category)


def _stub_material_demand(monkeypatch, material_id=2, base_qty=10.0):
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Tech I", (type_id + 100, 1, 1.0)))
    monkeypatch.setattr(engine, "_direct_material_mult", lambda *a, **k: 1.0)
    monkeypatch.setattr(storage, "get_blueprint_materials", lambda blueprint_id, activity_id: [(material_id, base_qty)])
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: (type_id, 1, f"Item{type_id}", 1.0, 1, 1, 0, None))


def test_logistics_status_nets_needed_against_available_at_assigned_location(monkeypatch):
    monkeypatch.setattr(storage, "load_category_locations", lambda: {"Advanced Components": 1001})
    _stub_material_demand(monkeypatch)
    monkeypatch.setattr(storage, "esi_stock_at_location", lambda type_id, location_id, **kwargs: 3.0)

    rows = engine.logistics_status([_build_job()])

    assert len(rows) == 1
    row = rows[0]
    assert row.needed == 10.0
    assert row.available == 3.0
    assert row.missing == 7.0
    assert row.location_id == 1001


def _asset_job(type_id=1, category="Advanced Components", job_runs=5, runs_ready_now=2, recommended_slots=None,
               runs_per_slot=None):
    from eve_trader.production.models import AssetPlanJob
    return AssetPlanJob(type_id=type_id, type_name=f"Item{type_id}", blueprint_type_id=type_id + 100,
                        activity="Manufacturing", quantity=job_runs, job_runs=job_runs,
                        runs_ready_now=runs_ready_now, job_time_seconds=100.0, unit_build_cost=None,
                        job_category=category, recommended_slots=recommended_slots, runs_per_slot=runs_per_slot)


def test_asset_plan_ready_jobs_uses_runs_ready_now_and_drops_blocked_jobs():
    # LOGISTICS_SCOPE_TOGGLE_PLAN.md D2: every ready run counts, not capped
    # to the free-slot recommendation.
    jobs = [_asset_job(type_id=1, job_runs=10, runs_ready_now=8, recommended_slots=1, runs_per_slot=3),
            _asset_job(type_id=2, job_runs=4, runs_ready_now=0)]

    ready = engine.asset_plan_ready_jobs(jobs)

    assert [(j.type_id, j.job_runs) for j in ready] == [(1, 8)]
    assert jobs[0].job_runs == 10  # input left untouched


def test_logistics_status_with_asset_jobs_counts_only_ready_runs(monkeypatch):
    monkeypatch.setattr(storage, "load_category_locations", lambda: {"Advanced Components": 1001})
    _stub_material_demand(monkeypatch)
    monkeypatch.setattr(storage, "esi_stock_at_location", lambda type_id, location_id, **kwargs: 3.0)

    rows = engine.logistics_status(engine.asset_plan_ready_jobs([_asset_job(job_runs=5, runs_ready_now=2)]))

    assert [(r.needed, r.available, r.missing) for r in rows] == [(20.0, 3.0, 17.0)]


def test_logistics_status_skips_categories_with_no_assigned_location(monkeypatch):
    monkeypatch.setattr(storage, "load_category_locations", lambda: {})
    _stub_material_demand(monkeypatch)

    rows = engine.logistics_status([_build_job()])

    assert rows == []


def test_logistics_status_pull_from_hint_picks_richest_surplus_when_no_warehouse(monkeypatch):
    cfg = ProductionConfig(distribution_source_location_id=None, home_location_id=None)
    monkeypatch.setattr(storage, "load_category_locations", lambda: {
        "Advanced Components": 1001, "Capital Components": 1002, "Equipment": 1003,
    })
    _stub_material_demand(monkeypatch)

    def fake_stock(type_id, location_id, **kwargs):
        return {1001: 3.0, 1002: 20.0, 1003: 5.0}[location_id]
    monkeypatch.setattr(storage, "esi_stock_at_location", fake_stock)

    rows = engine.logistics_status([_build_job()], cfg)

    row = rows[0]
    assert row.missing == 7.0
    # 20 covers the shortfall, so the chain stops there and does not also list the 5.
    assert _pulls(row) == [(1002, 7.0)]


def test_logistics_status_prefers_warehouse_over_surplus(monkeypatch):
    cfg = ProductionConfig(distribution_source_location_id=None, home_location_id=9000)
    monkeypatch.setattr(storage, "load_category_locations", lambda: {
        "Advanced Components": 1001, "Capital Components": 1002,
    })
    _stub_material_demand(monkeypatch)

    def fake_stock(type_id, location_id, **kwargs):
        return {1001: 3.0, 1002: 20.0, 9000: 6.0}[location_id]
    monkeypatch.setattr(storage, "esi_stock_at_location", fake_stock)

    rows = engine.logistics_status([_build_job()], cfg)

    row = rows[0]
    assert row.missing == 7.0
    # Warehouse first, then the surplus station for the one unit it cannot cover.
    assert _pulls(row) == [(9000, 6.0), (1002, 1.0)]


def test_logistics_status_falls_back_to_surplus_when_warehouse_empty(monkeypatch):
    cfg = ProductionConfig(distribution_source_location_id=None, home_location_id=9000)
    monkeypatch.setattr(storage, "load_category_locations", lambda: {
        "Advanced Components": 1001, "Capital Components": 1002,
    })
    _stub_material_demand(monkeypatch)

    def fake_stock(type_id, location_id, **kwargs):
        return {1001: 3.0, 1002: 20.0, 9000: 0.0}[location_id]
    monkeypatch.setattr(storage, "esi_stock_at_location", fake_stock)

    rows = engine.logistics_status([_build_job()], cfg)

    row = rows[0]
    assert _pulls(row) == [(1002, 7.0)]


def test_logistics_status_pull_from_hint_nets_other_locations_own_demand(monkeypatch):
    # Capital Components has more raw stock (20) than Equipment (5), but
    # Capital Components' own demand (18) eats almost all of it - Equipment's
    # smaller surplus (5, no demand of its own here) should win instead.
    cfg = ProductionConfig(distribution_source_location_id=None, home_location_id=None)
    monkeypatch.setattr(storage, "load_category_locations", lambda: {
        "Advanced Components": 1001, "Capital Components": 1002, "Equipment": 1003,
    })
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Tech I", (type_id + 100, 1, 1.0)))
    monkeypatch.setattr(engine, "_direct_material_mult", lambda *a, **k: 1.0)
    monkeypatch.setattr(storage, "get_blueprint_materials", lambda blueprint_id, activity_id: [(2, 10.0)])
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: (type_id, 1, f"Item{type_id}", 1.0, 1, 1, 0, None))

    def fake_stock(type_id, location_id, **kwargs):
        return {1001: 3.0, 1002: 20.0, 1003: 5.0}[location_id]
    monkeypatch.setattr(storage, "esi_stock_at_location", fake_stock)

    rows = engine.logistics_status(
        [_build_job(category="Advanced Components"), _build_job(category="Capital Components", job_runs=1.8)],
        cfg)

    row = next(r for r in rows if r.category == "Advanced Components")
    # Equipment's surplus is 5; Capital Components has 2 left after its own demand.
    # Together they cover the 7, largest surplus first.
    assert _pulls(row) == [(1003, 5.0), (1002, 2.0)]


def test_logistics_status_no_pull_from_hint_when_nothing_missing(monkeypatch):
    cfg = ProductionConfig(distribution_source_location_id=None, home_location_id=None)
    monkeypatch.setattr(storage, "load_category_locations", lambda: {
        "Advanced Components": 1001, "Capital Components": 1002,
    })
    _stub_material_demand(monkeypatch)
    monkeypatch.setattr(storage, "esi_stock_at_location", lambda type_id, location_id, **kwargs: 100.0)  # plenty everywhere

    rows = engine.logistics_status([_build_job()], cfg)

    assert rows[0].missing == 0.0
    assert rows[0].pull_from == []


def test_logistics_status_pull_chain_does_not_hand_the_same_units_out_twice(monkeypatch):
    # Both categories are short 10. Equipment has 12 spare and nothing else does.
    # Equal shortfalls are filled in category-name order, so Advanced Components
    # takes 10 and Capital Components the remaining 2.
    cfg = ProductionConfig(distribution_source_location_id=None, home_location_id=None)
    monkeypatch.setattr(storage, "load_category_locations", lambda: {
        "Advanced Components": 1001, "Capital Components": 1002, "Equipment": 1003,
    })
    _stub_material_demand(monkeypatch)
    monkeypatch.setattr(storage, "esi_stock_at_location", lambda type_id, location_id, **kwargs: {
        1001: 0.0, 1002: 0.0, 1003: 12.0,
    }[location_id])

    rows = engine.logistics_status(
        [_build_job(category="Advanced Components"), _build_job(category="Capital Components")], cfg)

    by_category = {row.category: row for row in rows}
    assert _pulls(by_category["Advanced Components"]) == [(1003, 10.0)]
    assert _pulls(by_category["Capital Components"]) == [(1003, 2.0)]


def test_logistics_status_uses_the_material_multiplier_stored_on_the_job(monkeypatch):
    # The plan froze ME 9 (0.91). Recomputing would assume ME 10 (0.90) and
    # ask for 720 instead of 728 of a base-800 material.
    monkeypatch.setattr(storage, "load_category_locations", lambda: {"Super Capital Ship": 1001})
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Tech I", (23920, 1, 1.0)))
    monkeypatch.setattr(engine, "_direct_material_mult", lambda *a, **k: 0.90)
    monkeypatch.setattr(storage, "get_blueprint_materials", lambda blueprint_id, activity_id: [(21017, 800.0)])
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: (type_id, 1, f"Item{type_id}", 1.0, 1, 1, 0, None))
    monkeypatch.setattr(storage, "esi_stock_at_location", lambda *a, **k: 0.0)
    job = _build_job(type_id=23919, category="Super Capital Ship")
    job.material_mult = 0.91

    rows = engine.logistics_status([job])

    assert rows[0].needed == 728.0


def test_build_build_list_stores_the_material_multiplier(monkeypatch):
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: (type_id, 1, "Aeon", 1.0, 1, 1, 0, None))
    monkeypatch.setattr(storage, "get_blueprint_time", lambda *a, **k: 100.0)
    monkeypatch.setattr(storage, "get_blueprint_for_product", lambda type_id: (23920, 1, 1.0))
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Tech I", (23920, 1, 1.0)))
    monkeypatch.setattr(engine, "_activity_mods", lambda *a, **k: (0.91, 0.8, 0.05))
    monkeypatch.setattr(storage, "get_blueprint_materials", lambda *a, **k: [])
    monkeypatch.setattr(engine, "job_category", lambda type_id: "Super Capital Ship")
    monkeypatch.setattr(engine, "margin_home", lambda *a, **k: None)
    monkeypatch.setattr(engine, "home_sell_and_profit", lambda *a, **k: (None, None))

    rows = engine._build_build_list({(23920, 1, 23919): 1}, {}, {}, ProductionConfig(), {}, {}, {})

    assert len(rows) == 1
    assert rows[0].material_mult == 0.91


# ------------------------------------------------------- distribution_recommendations
def test_distribution_recommendations_moves_from_source_to_shortest_category(monkeypatch):
    cfg = ProductionConfig(distribution_source_location_id=2000)
    monkeypatch.setattr(storage, "load_category_locations", lambda: {"Advanced Components": 1001})
    _stub_material_demand(monkeypatch)

    def fake_stock(type_id, location_id, **kwargs):
        return {1001: 3.0, 2000: 50.0}[location_id]
    monkeypatch.setattr(storage, "esi_stock_at_location", fake_stock)

    rows = engine.distribution_recommendations([_build_job()], cfg)

    assert len(rows) == 1
    row = rows[0]
    assert row.type_id == 2
    assert row.from_location_id == 2000
    assert row.to_category == "Advanced Components"
    assert row.to_location_id == 1001
    assert row.quantity == 7.0  # 10 needed - 3 on hand


def test_distribution_recommendations_falls_back_to_home_location(monkeypatch):
    cfg = ProductionConfig(distribution_source_location_id=None, home_location_id=3000)
    monkeypatch.setattr(storage, "load_category_locations", lambda: {"Advanced Components": 1001})
    _stub_material_demand(monkeypatch)
    monkeypatch.setattr(storage, "esi_stock_at_location", lambda type_id, location_id, **kwargs: {1001: 0.0, 3000: 50.0}[location_id])

    rows = engine.distribution_recommendations([_build_job()], cfg)

    assert rows[0].from_location_id == 3000


def test_distribution_recommendations_empty_without_any_source_configured(monkeypatch):
    cfg = ProductionConfig(distribution_source_location_id=None, home_location_id=None)
    monkeypatch.setattr(storage, "load_category_locations", lambda: {"Advanced Components": 1001})

    assert engine.distribution_recommendations([_build_job()], cfg) == []


def test_distribution_recommendations_covers_largest_shortfall_first_when_source_limited(monkeypatch):
    cfg = ProductionConfig(distribution_source_location_id=2000)
    monkeypatch.setattr(storage, "load_category_locations", lambda: {
        "Advanced Components": 1001, "Capital Components": 1002,
    })
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Tech I", (type_id + 100, 1, 1.0)))
    monkeypatch.setattr(engine, "_direct_material_mult", lambda *a, **k: 1.0)
    monkeypatch.setattr(storage, "get_blueprint_materials", lambda blueprint_id, activity_id: [(2, 10.0)])
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: (type_id, 1, f"Item{type_id}", 1.0, 1, 1, 0, None))

    def fake_stock(type_id, location_id, **kwargs):
        # Advanced Components short by 8, Capital Components short by 3 - only 5 available at source, not enough for both
        return {1001: 2.0, 1002: 7.0, 2000: 5.0}[location_id]
    monkeypatch.setattr(storage, "esi_stock_at_location", fake_stock)

    rows = engine.distribution_recommendations(
        [_build_job(category="Advanced Components"), _build_job(category="Capital Components")], cfg)

    assert len(rows) == 1  # only enough source stock for the larger shortfall
    assert rows[0].to_category == "Advanced Components"
    assert rows[0].quantity == 5.0


def test_distribution_recommendations_falls_back_to_surplus_when_warehouse_exhausted(monkeypatch):
    # Advanced Components needs 8, Capital Components needs 3, warehouse only has 5
    # (covers Advanced Components' larger shortfall in full) - the leftover 3 for
    # Capital Components should come from Equipment's surplus (stock beyond its
    # own demand), not go unfulfilled the way it used to before GitHub issue #4's
    # "also try surplus locations" follow-up.
    cfg = ProductionConfig(distribution_source_location_id=2000)
    monkeypatch.setattr(storage, "load_category_locations", lambda: {
        "Advanced Components": 1001, "Capital Components": 1002, "Equipment": 1003,
    })
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Tech I", (type_id + 100, 1, 1.0)))
    monkeypatch.setattr(engine, "_direct_material_mult", lambda *a, **k: 1.0)
    monkeypatch.setattr(storage, "get_blueprint_materials", lambda blueprint_id, activity_id: [(2, 8.0)])
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: (type_id, 1, f"Item{type_id}", 1.0, 1, 1, 0, None))

    def fake_stock(type_id, location_id, **kwargs):
        return {1001: 0.0, 1002: 5.0, 1003: 20.0, 2000: 8.0}[location_id]
    monkeypatch.setattr(storage, "esi_stock_at_location", fake_stock)

    rows = engine.distribution_recommendations(
        [_build_job(category="Advanced Components"), _build_job(category="Capital Components")], cfg)

    warehouse_row = next(r for r in rows if r.from_location_id == 2000)
    assert warehouse_row.to_category == "Advanced Components"
    assert warehouse_row.quantity == 8.0
    surplus_row = next(r for r in rows if r.from_location_id == 1003)
    assert surplus_row.to_category == "Capital Components"
    assert surplus_row.quantity == 3.0


def test_distribution_recommendations_never_double_books_a_surplus_location(monkeypatch):
    # Two categories (Advanced Components, Capital Components) are both short
    # 10 of the same material with no warehouse configured. The only surplus
    # location (Equipment) has just 12 spare - not enough for both shortfalls
    # in full. Recomputing "surplus" independently per category (the bug an
    # earlier attempt at this shipped with) would recommend pulling up to 10
    # from Equipment for *each* category, 20 total, more than the 12 actually
    # sitting there. The combined recommended quantity out of Equipment must
    # never exceed its real surplus.
    cfg = ProductionConfig(distribution_source_location_id=None, home_location_id=None)
    monkeypatch.setattr(storage, "load_category_locations", lambda: {
        "Advanced Components": 1001, "Capital Components": 1002, "Equipment": 1003,
    })
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Tech I", (type_id + 100, 1, 1.0)))
    monkeypatch.setattr(engine, "_direct_material_mult", lambda *a, **k: 1.0)
    monkeypatch.setattr(storage, "get_blueprint_materials", lambda blueprint_id, activity_id: [(2, 10.0)])
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: (type_id, 1, f"Item{type_id}", 1.0, 1, 1, 0, None))

    def fake_stock(type_id, location_id, **kwargs):
        return {1001: 0.0, 1002: 0.0, 1003: 12.0}[location_id]
    monkeypatch.setattr(storage, "esi_stock_at_location", fake_stock)

    rows = engine.distribution_recommendations(
        [_build_job(category="Advanced Components"), _build_job(category="Capital Components")], cfg)

    from_equipment = [r for r in rows if r.from_location_id == 1003]
    assert sum(r.quantity for r in from_equipment) <= 12.0


# ------------------------------------------------- logistics_status: orphaned former locations
def test_logistics_status_pull_from_hint_uses_orphaned_former_location(monkeypatch):
    # Reactions moved from 1001 (M3) to 1002 (6-L) - 1001 is no longer any
    # category's current location, but is still in the category's own
    # location-options history, so it should surface as a pull-from hint.
    cfg = ProductionConfig(distribution_source_location_id=None, home_location_id=None)
    monkeypatch.setattr(storage, "load_category_locations", lambda: {"Reactions": 1002})
    monkeypatch.setattr(storage, "load_category_location_options", lambda: {"Reactions": [1001, 1002]})
    _stub_material_demand(monkeypatch)

    def fake_stock(type_id, location_id, **kwargs):
        return {1001: 20.0, 1002: 3.0}[location_id]
    monkeypatch.setattr(storage, "esi_stock_at_location", fake_stock)

    rows = engine.logistics_status([_build_job(category="Reactions")], cfg)

    assert len(rows) == 1
    row = rows[0]
    assert row.missing == 7.0  # 10 needed - 3 already at the new location
    assert _pulls(row) == [(1001, 7.0)]


def test_logistics_status_no_orphaned_hint_when_no_former_location(monkeypatch):
    cfg = ProductionConfig(distribution_source_location_id=None, home_location_id=None)
    monkeypatch.setattr(storage, "load_category_locations", lambda: {"Reactions": 1002})
    monkeypatch.setattr(storage, "load_category_location_options", lambda: {"Reactions": [1002]})
    _stub_material_demand(monkeypatch)
    monkeypatch.setattr(storage, "esi_stock_at_location", lambda type_id, location_id, **kwargs: 0.0)

    rows = engine.logistics_status([_build_job(category="Reactions")], cfg)

    assert rows[0].pull_from == []


def test_logistics_status_ignores_orphaned_location_still_active_for_another_category(monkeypatch):
    # 1001 shows up in Reactions' own location-options history, but it's
    # still Equipment's current location today - not orphaned, so it's
    # covered by the existing "other configured category" surplus path
    # instead (netted against Equipment's own demand, here zero).
    cfg = ProductionConfig(distribution_source_location_id=None, home_location_id=None)
    monkeypatch.setattr(storage, "load_category_locations", lambda: {"Reactions": 1002, "Equipment": 1001})
    monkeypatch.setattr(storage, "load_category_location_options", lambda: {"Reactions": [1001, 1002]})
    _stub_material_demand(monkeypatch)
    monkeypatch.setattr(
        storage, "esi_stock_at_location",
        lambda type_id, location_id, **kwargs: {1001: 20.0, 1002: 0.0}[location_id])

    rows = engine.logistics_status([_build_job(category="Reactions")], cfg)

    reactions_row = next(r for r in rows if r.category == "Reactions")
    # 1001 is Equipment's station, so this is surplus, and only the 10 that are missing move.
    assert _pulls(reactions_row) == [(1001, 10.0)]


def test_logistics_status_ignores_orphaned_location_configured_as_warehouse(monkeypatch):
    # A former category location that's since become the distribution
    # warehouse is already covered by the warehouse-first check above -
    # don't also offer it a second time via the orphaned-location path.
    cfg = ProductionConfig(distribution_source_location_id=1001, home_location_id=None)
    monkeypatch.setattr(storage, "load_category_locations", lambda: {"Reactions": 1002})
    monkeypatch.setattr(storage, "load_category_location_options", lambda: {"Reactions": [1001, 1002]})
    _stub_material_demand(monkeypatch)
    monkeypatch.setattr(
        storage, "esi_stock_at_location",
        lambda type_id, location_id, **kwargs: {1001: 20.0, 1002: 0.0}[location_id])

    rows = engine.logistics_status([_build_job(category="Reactions")], cfg)

    assert _pulls(rows[0]) == [(1001, 10.0)]


def test_logistics_status_picks_richest_orphaned_location_first(monkeypatch):
    cfg = ProductionConfig(distribution_source_location_id=None, home_location_id=None)
    monkeypatch.setattr(storage, "load_category_locations", lambda: {"Reactions": 1003})
    monkeypatch.setattr(storage, "load_category_location_options", lambda: {"Reactions": [1001, 1002, 1003]})
    _stub_material_demand(monkeypatch)

    def fake_stock(type_id, location_id, **kwargs):
        return {1001: 4.0, 1002: 9.0, 1003: 0.0}[location_id]
    monkeypatch.setattr(storage, "esi_stock_at_location", fake_stock)

    rows = engine.logistics_status([_build_job(category="Reactions")], cfg)

    # 9 at 1002, then 1 of the 4 at 1001, covers the 10 that are missing.
    assert _pulls(rows[0]) == [(1002, 9.0), (1001, 1.0)]


def _stub_holders(monkeypatch, esi_by_location, manual_by_location=None):
    calls = []

    def fake_by_location(type_ids, **kwargs):
        calls.append((list(type_ids), kwargs))
        return {tid: dict(esi_by_location.get(tid, {})) for tid in type_ids}

    monkeypatch.setattr(storage, "esi_stock_by_location_bulk", fake_by_location)
    monkeypatch.setattr(storage, "manual_stock_by_location_bulk",
                        lambda type_ids: {tid: dict((manual_by_location or {}).get(tid, {})) for tid in type_ids})
    return calls


def test_logistics_status_pulls_from_another_categorys_former_station(monkeypatch):
    # Live 2026-12-19: 23 Gravimetric-FTL Interlink Communicators sat at a
    # former Large Ships station; the Capital Ship row named no source.
    cfg = ProductionConfig(distribution_source_location_id=None, home_location_id=None)
    monkeypatch.setattr(storage, "load_category_locations",
                        lambda: {"Capital Ship": 2002, "Large Ships": 1003})
    monkeypatch.setattr(storage, "load_category_location_options",
                        lambda: {"Capital Ship": [2002], "Large Ships": [1001, 1003]})
    _stub_material_demand(monkeypatch)
    monkeypatch.setattr(storage, "esi_stock_at_location",
                        lambda type_id, location_id, **kwargs: {1001: 23.0}.get(location_id, 0.0))
    _stub_holders(monkeypatch, {2: {1001: 23.0}})

    rows = engine.logistics_status([_build_job(category="Capital Ship")], cfg)

    assert _pulls(rows[0]) == [(1001, 10.0)]


def test_logistics_status_pulls_from_a_never_assigned_location_last(monkeypatch):
    # Own former station first, then anywhere else (largest first); the
    # category stations themselves are never offered twice.
    cfg = ProductionConfig(distribution_source_location_id=None, home_location_id=None)
    monkeypatch.setattr(storage, "load_category_locations", lambda: {"Reactions": 1002})
    monkeypatch.setattr(storage, "load_category_location_options", lambda: {"Reactions": [1001, 1002]})
    _stub_material_demand(monkeypatch)
    stock = {1001: 3.0, 1002: 0.0, 5001: 2.0, 5002: 4.0}
    monkeypatch.setattr(storage, "esi_stock_at_location",
                        lambda type_id, location_id, **kwargs: stock.get(location_id, 0.0))
    _stub_holders(monkeypatch, {2: {1001: 3.0, 1002: 0.0, 5001: 2.0, 5002: 4.0}})

    rows = engine.logistics_status([_build_job(category="Reactions")], cfg)

    assert _pulls(rows[0]) == [(1001, 3.0), (5002, 4.0), (5001, 2.0)]


def test_logistics_status_anywhere_else_units_go_out_once(monkeypatch):
    # 1001 is Reactions' former station and "anywhere else" for Equipment:
    # its 12 units cover the larger shortfall first and the rest after.
    cfg = ProductionConfig(distribution_source_location_id=None, home_location_id=None)
    monkeypatch.setattr(storage, "load_category_locations", lambda: {"Reactions": 1002, "Equipment": 1003})
    monkeypatch.setattr(storage, "load_category_location_options", lambda: {"Reactions": [1001, 1002]})
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Tech I", (type_id + 100, 1, 1.0)))
    monkeypatch.setattr(engine, "_direct_material_mult", lambda *a, **k: 1.0)
    monkeypatch.setattr(storage, "get_blueprint_materials",
                        lambda blueprint_id, activity_id: [(2, 10.0 if blueprint_id == 101 else 5.0)])
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: (type_id, 1, f"Item{type_id}", 1.0, 1, 1, 0, None))
    monkeypatch.setattr(storage, "esi_stock_at_location",
                        lambda type_id, location_id, **kwargs: {1001: 12.0}.get(location_id, 0.0))
    _stub_holders(monkeypatch, {2: {1001: 12.0}})

    rows = engine.logistics_status(
        [_build_job(type_id=1, category="Reactions"), _build_job(type_id=2, category="Equipment")], cfg)

    by_category = {row.category: _pulls(row) for row in rows}
    assert by_category == {"Reactions": [(1001, 10.0)], "Equipment": [(1001, 2.0)]}


def test_logistics_status_anywhere_else_uses_located_manual_stock_and_filters(monkeypatch):
    cfg = ProductionConfig(distribution_source_location_id=None, home_location_id=None)
    monkeypatch.setattr(storage, "load_category_locations", lambda: {"Reactions": 1002})
    monkeypatch.setattr(storage, "load_category_location_options", lambda: {"Reactions": [1002]})
    _stub_material_demand(monkeypatch)
    monkeypatch.setattr(engine, "production_excluded_location_ids", lambda *a, **k: [6006])
    monkeypatch.setattr(storage, "esi_stock_at_location", lambda type_id, location_id, **kwargs: 0.0)
    monkeypatch.setattr(storage, "manual_stock_at_location",
                        lambda type_id, location_id: {6001: 4.0, 6006: 9.0}.get(location_id, 0.0))
    monkeypatch.setattr(storage, "manual_stock_at_location_bulk",
                        lambda type_ids, location_id: {tid: {6001: 4.0, 6006: 9.0}.get(location_id, 0.0)
                                                       for tid in type_ids})
    calls = _stub_holders(monkeypatch, {}, {2: {0: 50.0, 6001: 4.0, 6006: 9.0}})

    rows = engine.logistics_status([_build_job(category="Reactions")], cfg)

    # Location 0 (unknown) and the excluded system's 6006 are no source.
    assert _pulls(rows[0]) == [(6001, 4.0)]
    assert calls[0][1]["exclude_location_ids"] == [6006]


def test_logistics_status_reads_no_holders_when_nothing_is_missing(monkeypatch):
    cfg = ProductionConfig(distribution_source_location_id=None, home_location_id=None)
    monkeypatch.setattr(storage, "load_category_locations", lambda: {"Reactions": 1002})
    monkeypatch.setattr(storage, "load_category_location_options", lambda: {"Reactions": [1002]})
    _stub_material_demand(monkeypatch)
    monkeypatch.setattr(storage, "esi_stock_at_location", lambda type_id, location_id, **kwargs: 50.0)
    calls = _stub_holders(monkeypatch, {2: {9009: 99.0}})

    rows = engine.logistics_status([_build_job(category="Reactions")], cfg)

    assert rows[0].pull_from == [] and calls == []


def test_logistics_status_volume_m3_is_missing_times_unit_volume(monkeypatch):
    cfg = ProductionConfig(distribution_source_location_id=None, home_location_id=None)
    monkeypatch.setattr(storage, "load_category_locations", lambda: {"Reactions": 1002})
    monkeypatch.setattr(engine, "_haul_volume", lambda *a, **k: 2.0)
    _stub_material_demand(monkeypatch)
    monkeypatch.setattr(storage, "esi_stock_at_location", lambda type_id, location_id, **kwargs: 3.0)

    rows = engine.logistics_status([_build_job(category="Reactions")], cfg)

    assert rows[0].missing == 7.0
    assert rows[0].volume_m3 == 14.0  # 7 units * 2.0 m3/unit


def test_distribution_recommendations_volume_m3_is_quantity_times_unit_volume(monkeypatch):
    cfg = ProductionConfig(distribution_source_location_id=2000)
    monkeypatch.setattr(storage, "load_category_locations", lambda: {"Advanced Components": 1001})
    monkeypatch.setattr(engine, "_haul_volume", lambda *a, **k: 0.5)
    _stub_material_demand(monkeypatch)
    monkeypatch.setattr(
        storage, "esi_stock_at_location",
        lambda type_id, location_id, **kwargs: {1001: 3.0, 2000: 50.0}[location_id])

    rows = engine.distribution_recommendations([_build_job()], cfg)

    assert rows[0].quantity == 7.0
    assert rows[0].volume_m3 == 3.5  # 7 units * 0.5 m3/unit


# ------------------------------------- logistics/distribution: stock queries do not grow per material
def _stub_many_materials(monkeypatch, count):
    material_ids = list(range(1000, 1000 + count))
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Tech I", (type_id + 100, 1, 1.0)))
    monkeypatch.setattr(engine, "_direct_material_mult", lambda *a, **k: 1.0)
    monkeypatch.setattr(storage, "get_blueprint_materials",
                        lambda blueprint_id, activity_id: [(m, 10.0) for m in material_ids])
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: (type_id, 1, f"Item{type_id}", 1.0, 1, 1, 0, None))
    return material_ids


def _count_stock_queries(monkeypatch):
    """Replaces every stock reader with a counting fake: 2 units per type at every
    location, 1 manual unit. Returns the call counters."""
    calls = {"esi_bulk": [], "manual_bulk": 0, "esi_single": 0, "manual_single": 0, "holders": []}

    def holders_esi(type_ids, **kwargs):
        calls["holders"].append((len(list(type_ids)), kwargs))
        return {t: {} for t in type_ids}

    def holders_manual(type_ids):
        return {t: {} for t in type_ids}

    monkeypatch.setattr(storage, "esi_stock_by_location_bulk", holders_esi)
    monkeypatch.setattr(storage, "manual_stock_by_location_bulk", holders_manual)

    def esi_bulk(type_ids, location_id, **kwargs):
        calls["esi_bulk"].append((location_id, len(list(type_ids)), kwargs))
        return {t: 2.0 for t in type_ids}

    def manual_bulk(type_ids, location_id):
        calls["manual_bulk"] += 1
        return {t: 1.0 for t in type_ids}

    def esi_single(*a, **k):
        calls["esi_single"] += 1
        return 0.0

    def manual_single(*a, **k):
        calls["manual_single"] += 1
        return 0.0

    monkeypatch.setattr(storage, "esi_stock_at_location_bulk", esi_bulk)
    monkeypatch.setattr(storage, "manual_stock_at_location_bulk", manual_bulk)
    monkeypatch.setattr(storage, "esi_stock_at_location", esi_single)
    monkeypatch.setattr(storage, "manual_stock_at_location", manual_single)
    return calls


def _run_logistics_with_materials(monkeypatch, count):
    cfg = ProductionConfig(distribution_source_location_id=9000, home_location_id=8000)
    monkeypatch.setattr(storage, "load_category_locations", lambda: {
        "Advanced Components": 1001, "Capital Components": 1002, "Reactions": 1003})
    monkeypatch.setattr(storage, "load_category_location_options", lambda: {"Reactions": [1003, 1004]})
    _stub_many_materials(monkeypatch, count)
    calls = _count_stock_queries(monkeypatch)
    rows = engine.logistics_status([
        _build_job(category="Advanced Components"), _build_job(category="Capital Components"),
        _build_job(category="Reactions")], cfg)
    return rows, calls


def _run_distribution_with_materials(monkeypatch, count):
    cfg = ProductionConfig(distribution_source_location_id=9000, home_location_id=8000)
    monkeypatch.setattr(storage, "load_category_locations", lambda: {
        "Advanced Components": 1001, "Capital Components": 1002, "Reactions": 1003})
    _stub_many_materials(monkeypatch, count)
    calls = _count_stock_queries(monkeypatch)
    rows = engine.distribution_recommendations([
        _build_job(category="Advanced Components"), _build_job(category="Capital Components"),
        _build_job(category="Reactions")], cfg)
    return rows, calls


def test_logistics_status_stock_queries_do_not_grow_with_material_count(monkeypatch):
    rows_small, small = _run_logistics_with_materials(monkeypatch, 5)
    rows_large, large = _run_logistics_with_materials(monkeypatch, 50)

    assert len(rows_small) == 15 and len(rows_large) == 150
    assert small["esi_single"] == large["esi_single"] == 0
    assert small["manual_single"] == large["manual_single"] == 0
    assert len(small["esi_bulk"]) == len(large["esi_bulk"]) > 0
    assert small["manual_bulk"] == large["manual_bulk"] == len(large["esi_bulk"])
    # one bulk read per distinct location, each covering every material
    locations = [loc for loc, _, _ in large["esi_bulk"]]
    assert len(locations) == len(set(locations))
    assert all(n == 50 for _, n, _ in large["esi_bulk"])
    # 2 ESI + 1 manual per location = 3 > needed 10? no: 3 < 10, so still missing; hint resolved from stock
    assert all(r.available == 3.0 for r in rows_large)
    # The "anywhere else" stop: one by-location read for every short material.
    assert [n for n, _ in small["holders"]] == [5] and [n for n, _ in large["holders"]] == [50]


def test_distribution_recommendations_stock_queries_do_not_grow_with_material_count(monkeypatch):
    rows_small, small = _run_distribution_with_materials(monkeypatch, 5)
    rows_large, large = _run_distribution_with_materials(monkeypatch, 50)

    assert rows_small and rows_large
    assert small["esi_single"] == large["esi_single"] == 0
    assert small["manual_single"] == large["manual_single"] == 0
    assert len(small["esi_bulk"]) == len(large["esi_bulk"]) > 0
    assert small["manual_bulk"] == large["manual_bulk"] == len(large["esi_bulk"])
    locations = [loc for loc, _, _ in large["esi_bulk"]]
    assert len(locations) == len(set(locations))
    assert all(n == 50 for _, n, _ in large["esi_bulk"])


def test_logistics_and_distribution_bulk_reads_pass_every_filter(monkeypatch):
    sentinel_hangar = object()
    monkeypatch.setattr(engine, "shared_production_owner_ids", lambda data_kind: ([1], [2]))
    monkeypatch.setattr(engine, "production_excluded_location_ids", lambda *a, **k: [77])
    monkeypatch.setattr(engine, "production_excluded_hangar", lambda: sentinel_hangar)
    _, logistics_calls = _run_logistics_with_materials(monkeypatch, 3)
    _, distribution_calls = _run_distribution_with_materials(monkeypatch, 3)

    for calls in (logistics_calls, distribution_calls):
        assert calls["esi_bulk"]
        for _, _, kwargs in calls["esi_bulk"]:
            assert kwargs == {
                "exclude_intake_at_location_id": 8000, "owner_character_ids": [1], "owner_corporation_ids": [2],
                "exclude_location_ids": [77], "exclude_hangar": sentinel_hangar}
    assert logistics_calls["holders"]
    for _, kwargs in logistics_calls["holders"]:
        assert kwargs == {"owner_character_ids": [1], "owner_corporation_ids": [2],
                          "exclude_location_ids": [77], "exclude_hangar": sentinel_hangar}


def test_logistics_status_with_nothing_to_show_reads_no_stock(monkeypatch):
    monkeypatch.setattr(storage, "load_category_locations", lambda: {})
    calls = _count_stock_queries(monkeypatch)

    assert engine.logistics_status([_build_job()], ProductionConfig()) == []
    assert calls["esi_bulk"] == [] and calls["manual_bulk"] == 0


# ------------------------------------------------------------- _invention_need_row BPC buffer
def _patch_invention_need_row(monkeypatch, owned=0, probability=1.0, output_runs=1.0,
                              invention_successes=0.0):
    chosen = InventionResult(
        t1_blueprint_type_id=200, t1_blueprint_name="Widget Blueprint",
        product_type_id=110, product_name="T2 Widget", decryptor="None",
        probability=probability, output_runs=output_runs,
        datacore_cost=0.0, decryptor_cost=0.0, relic_cost=0.0,
        total_attempt_cost=0.0, expected_cost_per_success=0.0, expected_cost_per_run=0.0,
        me=2, te=4, material_savings_per_run=0.0, net_cost_per_run=0.0,
    )
    monkeypatch.setattr(engine, "_tech_ii_mods", lambda *a, **k: (1.0, 1.0, "None", chosen))
    monkeypatch.setattr(engine, "_available_blueprint_copies", lambda *a, **k: owned)
    monkeypatch.setattr(storage, "esi_expected_invention_successes", lambda *a, **k: invention_successes)
    return chosen


def _call_invention_need_row(missing, stockpile, multiplier, product_qty=1.0):
    return engine._invention_need_row(
        10, "T2 Widget", "Tech II", (110, 1, product_qty),
        missing, stockpile, ProductionConfig(),
        {}, {}, {}, {},
        bpc_buffer_multiplier=multiplier,
    )


def test_invention_need_row_bpc_buffer_4x_with_zero_owned(monkeypatch):
    _patch_invention_need_row(monkeypatch, owned=0, probability=0.5, output_runs=5.0)
    row = _call_invention_need_row(missing=10, stockpile=10, multiplier=4.0)
    assert row.runs_needed == 40
    assert row.bpc_target_runs == 40  # 4 * ceil(10 / 1)
    assert row.bpcs_needed == 8  # ceil(40 / 5)
    assert row.recommended_invention_runs == 16  # ceil(8 / 0.5)
    assert row.t1_bpc_target_runs == 16  # 4 * ceil(ceil(10/5) / 0.5) = 4 * 4
    assert row.t2_bpc_owned == 0
    assert row.stockpile_pct == 0.0


def test_invention_need_row_bpc_buffer_applies_when_missing_is_zero(monkeypatch):
    """Decision 2: fully-stocked finished item still builds a BPC buffer."""
    _patch_invention_need_row(monkeypatch, owned=0, probability=0.5, output_runs=5.0)
    row = _call_invention_need_row(missing=0, stockpile=10, multiplier=4.0)
    assert row.runs_needed == 40  # same demand as with missing=10, not 0
    assert row.bpc_target_runs == 40
    assert row.bpcs_needed == 8
    assert row.recommended_invention_runs == 16
    assert row.t1_bpc_target_runs == 16


def test_invention_need_row_target_never_below_shortfall(monkeypatch):
    """bpc_inventory may be 0 (or < 1): the combined target still covers
    today's actual shortfall, it just adds no buffer on top."""
    _patch_invention_need_row(monkeypatch, owned=0, probability=0.5, output_runs=5.0)
    row = _call_invention_need_row(missing=10, stockpile=10, multiplier=0.0)
    assert row.bpc_target_runs == 10
    assert row.runs_needed == 10
    assert row.bpcs_needed == 2
    assert row.recommended_invention_runs == 4


def test_invention_need_row_running_invention_counts_like_owned_runs(monkeypatch):
    """Running invention jobs: 6 expected successes x 5 runs per BPC = 30
    expected BPC runs, netted against the 40-run target like owned runs."""
    _patch_invention_need_row(monkeypatch, owned=4, probability=0.5, output_runs=5.0,
                              invention_successes=6.0)
    row = _call_invention_need_row(missing=10, stockpile=10, multiplier=4.0)
    assert row.t2_bpc_in_progress == 30
    assert row.runs_needed == 6  # 40 - 4 owned - 30 in invention
    assert row.bpcs_needed == 2  # ceil(6 / 5)
    assert row.recommended_invention_runs == 4  # ceil(2 / 0.5)
    assert row.stockpile_pct == pytest.approx(85.0)  # (4 + 30) / 40
    assert row.t1_bpc_target_runs == 16  # T1 buffer stays independent


def test_invention_need_row_running_invention_over_target_needs_nothing(monkeypatch):
    _patch_invention_need_row(monkeypatch, owned=0, probability=0.5, output_runs=5.0,
                              invention_successes=10.0)
    row = _call_invention_need_row(missing=0, stockpile=10, multiplier=4.0)
    assert row.t2_bpc_in_progress == 50
    assert row.runs_needed == 0
    assert row.recommended_invention_runs == 0
    assert row.stockpile_pct == pytest.approx(125.0)


def test_invention_need_row_owned_t2_nets_t2_target_not_t1_buffer(monkeypatch):
    """Owned T2 BPC runs reduce inventions queued now, but the T1 forward
    buffer is independent of how many T2 BPCs are currently owned (Decision 3).
    Must not compound: t1_bpc_target_runs is 4x the BASE T1 runs, never 4x
    recommended_invention_runs."""
    _patch_invention_need_row(monkeypatch, owned=20, probability=0.5, output_runs=5.0)
    row = _call_invention_need_row(missing=10, stockpile=10, multiplier=4.0)
    assert row.bpc_target_runs == 40
    assert row.t2_bpc_owned == 20
    assert row.runs_needed == 20  # 40 - 20
    assert row.stockpile_pct == 50.0  # 20 / 40
    assert row.bpcs_needed == 4  # ceil((40 - 20) / 5)
    assert row.recommended_invention_runs == 8  # ceil(4 / 0.5)
    assert row.t1_bpc_target_runs == 16  # still 4x base (4), not 8 and not 4*8=32


def test_invention_need_row_special_order_path(monkeypatch):
    """bpc_buffer_multiplier=1.0 and stockpile_quantity==missing: the T2
    target is the order's own manufacturing runs, net of owned BPC runs."""
    owned = 6
    _patch_invention_need_row(monkeypatch, owned=owned, probability=0.5, output_runs=5.0)
    missing = 10
    row = _call_invention_need_row(missing=missing, stockpile=missing, multiplier=1.0)
    target_runs = 10  # ceil(10 / 1)
    bpcs_needed = 1  # ceil((10 - 6) / 5)
    recommended = 2  # ceil(1 / 0.5)
    assert row.runs_needed == target_runs - owned
    assert row.bpc_target_runs == target_runs
    assert row.bpcs_needed == bpcs_needed
    assert row.recommended_invention_runs == recommended


# ------------------------------------------------------------- invention_logistics
def test_invention_logistics_needs_bpcs_decryptors_and_datacores(monkeypatch):
    from eve_trader.production.models import InventionNeedRow
    cfg = ProductionConfig(invention_location_id=5000)
    monkeypatch.setattr(storage, "get_blueprint_for_product", lambda type_id: None)
    need = InventionNeedRow(type_id=10, type_name="T2 Widget", t1_blueprint_type_id=200,
                             t1_blueprint_name="Widget Blueprint", decryptor="Parity", probability=0.5,
                             output_runs=2, runs_needed=10, bpcs_needed=5, recommended_invention_runs=6,
                             t1_bpc_target_runs=6)
    monkeypatch.setattr(storage, "get_invention_recipe", lambda t1_id, product_type_id=None: {"datacores": [(300, 2), (301, 2)]})
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: (type_id, 1, f"Item{type_id}", 1.0, 1, 1, 0, None))
    monkeypatch.setattr(storage, "get_type_category", lambda type_id: 9)  # real T1 blueprint, not a relic
    monkeypatch.setattr(storage, "esi_stock_at_location", lambda type_id, location_id, **kwargs: 0.0)
    monkeypatch.setattr(storage, "available_blueprint_copies", lambda type_id, location_id, **kwargs: 0.0)

    rows = engine.invention_logistics([need], cfg)

    by_type = {r.type_id: r for r in rows}
    # T1 "needed" is t1_bpc_target_runs (set equal to recommended here).
    # Datacore/decryptor demand still tracks recommended_invention_runs
    # (GitHub issue #14: every attempt consumes one T1 run AND one of each
    # datacore/decryptor, including failed attempts).
    assert by_type[200].needed == 6.0
    from eve_trader.production.constants import DECRYPTORS
    parity_type_id = DECRYPTORS["Parity"].type_id
    assert by_type[parity_type_id].needed == 6.0  # one decryptor per attempt
    assert by_type[300].needed == 12.0  # 2 per attempt * 6 attempts
    assert by_type[301].needed == 12.0


def test_invention_logistics_t1_blueprint_availability_uses_copy_count_not_generic_stock(monkeypatch):
    # GitHub issue #14: a T1 blueprint's BPO and BPC share the same type_id -
    # the T1 blueprint row must go through available_blueprint_copies (which
    # excludes BPOs), never the generic esi_stock_at_location every other
    # row uses, or an owned BPO would be miscounted as an available invention
    # input.
    from eve_trader.production.models import InventionNeedRow
    cfg = ProductionConfig(invention_location_id=5000)
    monkeypatch.setattr(storage, "get_blueprint_for_product", lambda type_id: None)
    need = InventionNeedRow(type_id=10, type_name="T2 Widget", t1_blueprint_type_id=200,
                             t1_blueprint_name="Widget Blueprint", decryptor="Parity", probability=0.5,
                             output_runs=2, runs_needed=10, bpcs_needed=5, recommended_invention_runs=6,
                             t1_bpc_target_runs=6)
    monkeypatch.setattr(storage, "get_invention_recipe", lambda t1_id, product_type_id=None: {"datacores": []})
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: (type_id, 1, f"Item{type_id}", 1.0, 1, 1, 0, None))
    monkeypatch.setattr(storage, "get_type_category", lambda type_id: 9)  # real T1 blueprint, not a relic

    def _esi_stock_at_location(type_id, location_id, **kwargs):
        assert type_id != 200, "must not call esi_stock_at_location for a T1 blueprint type_id"
        return 0.0
    monkeypatch.setattr(storage, "esi_stock_at_location", _esi_stock_at_location)
    monkeypatch.setattr(storage, "available_blueprint_copies", lambda type_id, location_id, **kwargs: 4.0)

    rows = engine.invention_logistics([need], cfg)

    by_type = {r.type_id: r for r in rows}
    assert by_type[200].available == 4.0
    assert by_type[200].missing == 2.0  # 6 needed - 4 available copies


def test_invention_logistics_relic_availability_uses_generic_stock_not_copy_count(monkeypatch):
    """Mirrors the real-T1-blueprint test above in the opposite direction -
    confirmed real bug, reported by a user, 2026-08-30: a Tech III relic
    (t1_blueprint_type_id here is the relic's own type_id, e.g. "Intact
    Power Cores") is a plain purchasable/lootable item, never owned as a
    blueprint copy - it must go through esi_stock_at_location (character_
    assets/corp_assets), never available_blueprint_copies (character_
    blueprints/corp_blueprints), which would always return 0 for it since a
    relic type_id never has a row there at all."""
    from eve_trader.production.models import InventionNeedRow
    cfg = ProductionConfig(invention_location_id=5000)
    monkeypatch.setattr(storage, "get_blueprint_for_product", lambda type_id: None)
    need = InventionNeedRow(type_id=10, type_name="T3 Widget", t1_blueprint_type_id=302,
                             t1_blueprint_name="Intact Power Cores", decryptor="Parity", probability=0.26,
                             output_runs=20, runs_needed=10, bpcs_needed=5, recommended_invention_runs=6,
                             t1_bpc_target_runs=6)
    monkeypatch.setattr(storage, "get_invention_recipe", lambda t1_id, product_type_id=None: {"datacores": []})
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: (type_id, 1, f"Item{type_id}", 1.0, 1, 1, 0, None))
    monkeypatch.setattr(storage, "get_type_category", lambda type_id: ANCIENT_RELIC_CATEGORY_ID)  # a relic

    def _available_blueprint_copies(type_id, location_id, **kwargs):
        raise AssertionError("must not call available_blueprint_copies for a Tech III relic type_id")
    monkeypatch.setattr(storage, "available_blueprint_copies", _available_blueprint_copies)
    monkeypatch.setattr(storage, "esi_stock_at_location", lambda type_id, location_id, **kwargs: 4.0)

    rows = engine.invention_logistics([need], cfg)

    by_type = {r.type_id: r for r in rows}
    assert by_type[302].available == 4.0
    assert by_type[302].missing == 2.0  # 6 needed - 4 available units


def test_invention_logistics_none_decryptor_does_not_demand_type_zero(monkeypatch):
    # GitHub issue #13: DECRYPTORS["None"].type_id is 0 (no real decryptor
    # used) - SDE type_id 0 happens to be named "#System", so a need with no
    # decryptor selected must never add a demand row for type_id 0.
    from eve_trader.production.models import InventionNeedRow
    cfg = ProductionConfig(invention_location_id=5000)
    monkeypatch.setattr(storage, "get_blueprint_for_product", lambda type_id: None)
    need = InventionNeedRow(type_id=10, type_name="T2 Widget", t1_blueprint_type_id=200,
                             t1_blueprint_name="Widget Blueprint", decryptor="None", probability=0.5,
                             output_runs=2, runs_needed=10, bpcs_needed=5, recommended_invention_runs=6,
                             t1_bpc_target_runs=6)
    monkeypatch.setattr(storage, "get_invention_recipe", lambda t1_id, product_type_id=None: {"datacores": []})
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: (type_id, 1, f"Item{type_id}", 1.0, 1, 1, 0, None))
    monkeypatch.setattr(storage, "get_type_category", lambda type_id: 9)  # real T1 blueprint, not a relic
    monkeypatch.setattr(storage, "esi_stock_at_location", lambda type_id, location_id, **kwargs: 0.0)
    monkeypatch.setattr(storage, "available_blueprint_copies", lambda type_id, location_id, **kwargs: 0.0)

    rows = engine.invention_logistics([need], cfg)

    assert 0 not in {r.type_id for r in rows}


def test_invention_logistics_empty_without_location_configured(monkeypatch):
    from eve_trader.production.models import InventionNeedRow
    cfg = ProductionConfig(invention_location_id=None)
    need = InventionNeedRow(type_id=10, type_name="T2 Widget", t1_blueprint_type_id=200,
                             t1_blueprint_name="Widget Blueprint", decryptor="Parity", probability=0.5,
                             output_runs=2, runs_needed=10, bpcs_needed=5, recommended_invention_runs=6,
                             t1_bpc_target_runs=6)

    assert engine.invention_logistics([need], cfg) == []


def test_invention_logistics_skips_rows_with_no_runs_needed(monkeypatch):
    from eve_trader.production.models import InventionNeedRow
    cfg = ProductionConfig(invention_location_id=5000)
    need = InventionNeedRow(type_id=10, type_name="T2 Widget", t1_blueprint_type_id=200,
                             t1_blueprint_name="Widget Blueprint", decryptor="Parity", probability=0.5,
                             output_runs=2, runs_needed=0, bpcs_needed=0, recommended_invention_runs=0)

    assert engine.invention_logistics([need], cfg) == []


def test_invention_logistics_t1_needed_uses_t1_bpc_target_runs_not_recommended(monkeypatch):
    """Standing-target path: T1 stock is the independent forward buffer
    (t1_bpc_target_runs), while datacores/decryptors still scale with the
    inventions you actually queue now (recommended_invention_runs)."""
    from eve_trader.production.models import InventionNeedRow
    cfg = ProductionConfig(invention_location_id=5000)
    monkeypatch.setattr(storage, "get_blueprint_for_product", lambda type_id: None)
    need = InventionNeedRow(
        type_id=10, type_name="T2 Widget", t1_blueprint_type_id=200,
        t1_blueprint_name="Widget Blueprint", decryptor="Parity", probability=0.5,
        output_runs=5, runs_needed=0, bpcs_needed=4, recommended_invention_runs=8,
        t1_bpc_target_runs=16, bpc_target_runs=40,
    )
    monkeypatch.setattr(storage, "get_invention_recipe", lambda t1_id, product_type_id=None: {"datacores": [(300, 2)]})
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: (type_id, 1, f"Item{type_id}", 1.0, 1, 1, 0, None))
    monkeypatch.setattr(storage, "get_type_category", lambda type_id: 9)
    monkeypatch.setattr(storage, "esi_stock_at_location", lambda type_id, location_id, **kwargs: 0.0)
    monkeypatch.setattr(storage, "available_blueprint_copies", lambda type_id, location_id, **kwargs: 0.0)

    rows = engine.invention_logistics([need], cfg)
    by_type = {r.type_id: r for r in rows}
    assert by_type[200].needed == 16.0  # t1_bpc_target_runs, not recommended (8)
    from eve_trader.production.constants import DECRYPTORS
    parity_type_id = DECRYPTORS["Parity"].type_id
    assert by_type[parity_type_id].needed == 8.0  # recommended_invention_runs
    assert by_type[300].needed == 16.0  # 2 per attempt * 8 attempts, not 2*16


def test_invention_logistics_t1_buffer_still_demanded_when_no_inventions_queued(monkeypatch):
    """Fully-stocked T2 BPC buffer still keeps the independent T1 buffer;
    datacores/decryptors are not demanded when nothing is being invented."""
    from eve_trader.production.models import InventionNeedRow
    cfg = ProductionConfig(invention_location_id=5000)
    need = InventionNeedRow(
        type_id=10, type_name="T2 Widget", t1_blueprint_type_id=200,
        t1_blueprint_name="Widget Blueprint", decryptor="Parity", probability=0.5,
        output_runs=5, runs_needed=0, bpcs_needed=0, recommended_invention_runs=0,
        t1_bpc_target_runs=16, bpc_target_runs=40, t2_bpc_owned=40,
    )
    monkeypatch.setattr(storage, "get_invention_recipe", lambda t1_id, product_type_id=None: {"datacores": [(300, 2)]})
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: (type_id, 1, f"Item{type_id}", 1.0, 1, 1, 0, None))
    monkeypatch.setattr(storage, "get_type_category", lambda type_id: 9)
    monkeypatch.setattr(storage, "esi_stock_at_location", lambda type_id, location_id, **kwargs: 0.0)
    monkeypatch.setattr(storage, "available_blueprint_copies", lambda type_id, location_id, **kwargs: 0.0)

    rows = engine.invention_logistics([need], cfg)
    by_type = {r.type_id: r for r in rows}
    assert set(by_type) == {200}
    assert by_type[200].needed == 16.0


def _fake_invention_result(t1_blueprint_type_id, decryptor="Parity", probability=1.0, output_runs=1.0):
    return InventionResult(
        t1_blueprint_type_id=t1_blueprint_type_id, t1_blueprint_name=f"Input{t1_blueprint_type_id}",
        product_type_id=1, product_name="Product", decryptor=decryptor,
        probability=probability, output_runs=output_runs, datacore_cost=0.0, decryptor_cost=0.0,
        relic_cost=0.0, total_attempt_cost=0.0, expected_cost_per_success=0.0,
        expected_cost_per_run=0.0, me=2, te=4, material_savings_per_run=0.0, net_cost_per_run=0.0,
    )


def _install_invention_buy_list_plan(monkeypatch, stock_targets, *, blueprint_for, chosen_for,
                                      materials, datacores, station_stock, categories,
                                      current_stock=None, manual_stock=None):
    """Shared plan_production monkeypatches for the invention-on-buy-list
    tests. The Buy List always nets against _current_stock. `current_stock=
    None` leaves the real function in place."""
    monkeypatch.setattr(engine, "_PlanContext", _make_fake_plan_context(stock_targets, manual_stock))
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: blueprint_for(type_id))
    monkeypatch.setattr(storage, "get_blueprint_materials",
                         lambda blueprint_id, activity_id: materials(blueprint_id, activity_id))
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 100.0)
    monkeypatch.setattr(engine, "_buy_or_build_decision", lambda *a, **k: "Build")
    monkeypatch.setattr(engine, "_build_margin", lambda type_id, *a, **k: 1.0)
    monkeypatch.setattr(engine, "margin_home", lambda *a, **k: 0.9)

    def fake_mods(type_id, blueprint_id, *a, **k):
        chosen = chosen_for(type_id)
        return (1.0, 1.0, chosen.decryptor, chosen)
    monkeypatch.setattr(engine, "_tech_ii_mods", fake_mods)
    monkeypatch.setattr(storage, "get_invention_recipe",
                         lambda t1_id, product_type_id=None: {"datacores": datacores(t1_id)})
    monkeypatch.setattr(storage, "available_blueprint_copies", lambda *a, **k: 0.0)
    monkeypatch.setattr(storage, "esi_stock_at_location",
                         lambda type_id, location_id, **kwargs: station_stock(type_id, location_id))
    monkeypatch.setattr(storage, "get_type_category", categories)
    monkeypatch.setattr(storage, "get_sde_type",
                         lambda type_id: (type_id, 1, f"Item{type_id}", 1.0, 1, 1, 0, None))
    monkeypatch.setattr(storage, "load_sde_category_names",
                         lambda: {4: "Material", 9: "Blueprint", 34: "Ancient Relics"})
    if current_stock is not None:
        monkeypatch.setattr(engine, "_current_stock", current_stock)


# ------------------------------------ invention inputs on the Buy List
@pg_helpers.postgres_required()
def test_plan_production_buy_list_includes_missing_datacores_and_decryptor(monkeypatch, tenant):
    """A Tech II stock target's buffered invention demand (bpc_inventory x
    the stock target) lands on the Buy List. With zero stock everywhere,
    that quantity matches the Logistics Invention table's missing, and
    needed is the same gross figure on both. Confirmed with the user
    2026-10-08."""
    from eve_trader.production.constants import DECRYPTORS
    saved = []
    monkeypatch.setattr(storage, "save_latest_buy_list", lambda rows: saved.append(list(rows)))
    stock_targets = [(10, "T2 Widget", 10, 0, 0)]
    _install_invention_buy_list_plan(
        monkeypatch, stock_targets,
        blueprint_for=lambda type_id: ("Tech II", (110, 1, 1.0)),
        chosen_for=lambda type_id: _fake_invention_result(200, decryptor="Parity"),
        materials=lambda blueprint_id, activity_id: [],
        datacores=lambda t1_id: [(300, 2), (301, 3)],
        station_stock=lambda type_id, location_id: 0.0,
        categories=lambda type_id: 9,
        current_stock=lambda *a, **k: 0.0,
    )
    cfg = ProductionConfig(invention_location_id=5000, bpc_inventory=4.0, min_margin=0.0)
    result = engine.plan_production(cfg)

    # 4 x ceil(10) attempts, output_runs=1, probability=1 -> 40 attempts.
    parity = DECRYPTORS["Parity"].type_id
    logistics = {row.type_id: row for row in engine.invention_logistics(result["invention_list"], cfg)}
    demand, _t1_ids = engine._invention_input_demand(result["invention_list"])
    buy = {row.type_id: row.quantity for row in result["buy_list"]}
    assert logistics[300].needed == pytest.approx(80.0)  # 2 datacores x 40 attempts
    assert logistics[301].needed == pytest.approx(120.0)  # 3 datacores x 40 attempts
    assert logistics[parity].needed == pytest.approx(40.0)  # one decryptor per attempt
    assert demand[300] == pytest.approx(logistics[300].needed)
    assert demand[301] == pytest.approx(logistics[301].needed)
    assert demand[parity] == pytest.approx(logistics[parity].needed)
    # Zero stock at the station and corp-wide, so missing matches the Buy List.
    assert logistics[300].missing == pytest.approx(logistics[300].needed)
    assert buy[300] == pytest.approx(logistics[300].missing)
    assert buy[301] == pytest.approx(logistics[301].missing)
    assert buy[parity] == pytest.approx(logistics[parity].missing)
    # Sorting's material pot is the Buy List after this merge.
    assert saved[0] == [(row.type_id, row.quantity) for row in result["buy_list"]]
    assert {300, 301, parity} <= {type_id for type_id, _qty in saved[0]}


@pg_helpers.postgres_required()
def test_plan_production_buy_list_nets_invention_inputs_against_all_locations(monkeypatch, tenant):
    """The Buy List subtracts stock at every location. The Logistics
    Invention table still subtracts only what is already at the invention
    station. needed stays the same gross figure on both. Confirmed with
    the user 2026-10-08."""
    stock_targets = [(10, "T2 Widget", 10, 0, 0)]

    def station_stock(type_id, location_id):
        return 30.0 if type_id == 300 else 0.0

    def current_stock(type_id, manual_stock, cfg, bp):
        # 50 owned corp-wide, of which the station mock above accounts for
        # 30. The finished hull itself has none.
        return 50.0 if type_id == 300 else 0.0

    _install_invention_buy_list_plan(
        monkeypatch, stock_targets,
        blueprint_for=lambda type_id: ("Tech II", (110, 1, 1.0)),
        chosen_for=lambda type_id: _fake_invention_result(200, decryptor="None"),
        materials=lambda blueprint_id, activity_id: [],
        datacores=lambda t1_id: [(300, 2)],
        station_stock=station_stock,
        categories=lambda type_id: 9,
        current_stock=current_stock,
    )
    cfg = ProductionConfig(invention_location_id=5000, bpc_inventory=4.0, min_margin=0.0)
    result = engine.plan_production(cfg)

    logistics = {row.type_id: row for row in engine.invention_logistics(result["invention_list"], cfg)}
    demand, _t1_ids = engine._invention_input_demand(result["invention_list"])
    row = next(entry for entry in result["buy_list"] if entry.type_id == 300)
    assert demand[300] == pytest.approx(80.0)
    assert logistics[300].needed == pytest.approx(demand[300])
    assert logistics[300].missing == pytest.approx(50.0)  # 80 - 30 at the station
    assert row.quantity == pytest.approx(30.0)  # 80 - 50 corp-wide
    assert row.on_hand_pct == pytest.approx(50.0 / 80.0 * 100)


@pg_helpers.postgres_required()
def test_plan_production_buy_list_skips_invention_inputs_stocked_away_from_the_station(monkeypatch, tenant):
    """Datacores owned somewhere other than the invention station are not
    bought. Logistics still shows them missing at the station, because that
    table is the haul list."""
    stock_targets = [(10, "T2 Widget", 10, 0, 0)]

    def current_stock(type_id, manual_stock, cfg, bp):
        return 80.0 if type_id == 300 else 0.0

    _install_invention_buy_list_plan(
        monkeypatch, stock_targets,
        blueprint_for=lambda type_id: ("Tech II", (110, 1, 1.0)),
        chosen_for=lambda type_id: _fake_invention_result(200, decryptor="None"),
        materials=lambda blueprint_id, activity_id: [],
        datacores=lambda t1_id: [(300, 2)],
        station_stock=lambda type_id, location_id: 0.0,
        categories=lambda type_id: 9,
        current_stock=current_stock,
    )
    cfg = ProductionConfig(invention_location_id=5000, bpc_inventory=4.0, min_margin=0.0)
    result = engine.plan_production(cfg)

    assert 300 not in {row.type_id for row in result["buy_list"]}
    logistics = {row.type_id: row for row in engine.invention_logistics(result["invention_list"], cfg)}
    assert logistics[300].needed == pytest.approx(80.0)
    assert logistics[300].available == pytest.approx(0.0)
    assert logistics[300].missing == pytest.approx(80.0)


@pg_helpers.postgres_required()
def test_plan_production_buy_list_keeps_invention_inputs_below_min_margin(monkeypatch, tenant):
    """The margin gate drops the hull from the build chain. Its datacores
    still go on the Buy List: invention demand is the full buffer for
    every Tech II stock target, confirmed with the user 2026-10-08."""
    stock_targets = [(10, "Unprofitable T2", 10, 0, 0)]
    _install_invention_buy_list_plan(
        monkeypatch, stock_targets,
        blueprint_for=lambda type_id: ("Tech II", (110, 1, 1.0)),
        chosen_for=lambda type_id: _fake_invention_result(200, decryptor="None"),
        materials=lambda blueprint_id, activity_id: [(999, 5.0)],
        datacores=lambda t1_id: [(300, 2)],
        station_stock=lambda type_id, location_id: 0.0,
        categories=lambda type_id: 9,
        current_stock=lambda *a, **k: 0.0,
    )
    monkeypatch.setattr(engine, "_build_margin", lambda type_id, *a, **k: 0.01)
    cfg = ProductionConfig(invention_location_id=5000, bpc_inventory=4.0, min_margin=0.15)
    result = engine.plan_production(cfg)

    assert {row.type_id for row in result["build_list"]} == set()
    assert {row.type_id for row in result["buy_list"]} == {300}
    assert result["buy_list"][0].quantity == pytest.approx(80.0)
    logistics = {row.type_id: row.missing for row in engine.invention_logistics(result["invention_list"], cfg)}
    assert logistics[300] == pytest.approx(80.0)
    inventory = {row.type_id: row for row in result["inventory"]}
    assert inventory[10].total_missing == pytest.approx(10.0)


@pg_helpers.postgres_required()
def test_plan_production_buy_list_skips_t1_blueprints_and_includes_relics(monkeypatch, tenant):
    """T1 BPC runs are copied from an owned BPO, so they stay off the Buy
    List. A Tech III relic is bought against corp-wide stock. Station stock
    only changes the Logistics haul figure."""
    stock_targets = [
        (10, "T2 Widget", 6, 0, 0),
        (20, "T3 Widget", 6, 0, 0),
    ]

    def blueprint_for(type_id):
        blueprint_id = 110 if type_id == 10 else 120
        return ("Tech II", (blueprint_id, 1, 1.0))

    def chosen_for(type_id):
        t1 = 200 if type_id == 10 else 302
        return _fake_invention_result(t1, decryptor="None")

    def categories(type_id):
        return ANCIENT_RELIC_CATEGORY_ID if type_id == 302 else 9

    _install_invention_buy_list_plan(
        monkeypatch, stock_targets,
        blueprint_for=blueprint_for,
        chosen_for=chosen_for,
        materials=lambda blueprint_id, activity_id: [],
        datacores=lambda t1_id: [],
        station_stock=lambda type_id, location_id: 4.0 if type_id == 302 else 0.0,
        categories=categories,
        current_stock=lambda *a, **k: 0.0,
    )
    cfg = ProductionConfig(invention_location_id=5000, bpc_inventory=1.0, min_margin=0.0)
    result = engine.plan_production(cfg)

    buy = {row.type_id: row.quantity for row in result["buy_list"]}
    logistics = {row.type_id: row for row in engine.invention_logistics(result["invention_list"], cfg)}
    assert 200 not in buy
    assert logistics[200].needed == pytest.approx(6.0)  # T1 runs are still shown on the Invention table
    assert logistics[200].missing == pytest.approx(6.0)
    assert logistics[302].needed == pytest.approx(6.0)
    assert logistics[302].missing == pytest.approx(2.0)  # 6 relic units - 4 at the station
    # Corp-wide stock of the relic is 0, so the Buy List buys the full demand.
    assert buy[302] == pytest.approx(logistics[302].needed)


@pg_helpers.postgres_required()
def test_plan_production_buy_list_nets_invention_against_current_stock_without_station(monkeypatch, tenant):
    """No invention station: invention_logistics is empty. The Buy List
    still takes the demand and nets it against _current_stock (every
    location, manual stock included), the same pool it uses when a station
    is configured."""
    stock_targets = [(10, "T2 Widget", 10, 0, 0)]
    from eve_trader.production.constants import DECRYPTORS

    def station_stock(type_id, location_id):
        # _current_stock scans location_id=None. A located pile of 100 must
        # not be what this path nets against, and the decryptor has no
        # corp-wide stock.
        if location_id is not None:
            return 100.0
        return 3.0 if type_id == 300 else 0.0

    _install_invention_buy_list_plan(
        monkeypatch, stock_targets,
        blueprint_for=lambda type_id: ("Tech II", (110, 1, 1.0)),
        chosen_for=lambda type_id: _fake_invention_result(200, decryptor="Parity"),
        materials=lambda blueprint_id, activity_id: [],
        datacores=lambda t1_id: [(300, 2)],
        station_stock=station_stock,
        categories=lambda type_id: 9,
        manual_stock={300: 7.0},
    )
    monkeypatch.setattr(storage, "esi_incoming_industry_qty", lambda type_id, **kwargs: {"runs": 0, "jobs": 0})
    cfg = ProductionConfig(invention_location_id=None, bpc_inventory=1.0, min_margin=0.0)
    result = engine.plan_production(cfg)

    assert engine.invention_logistics(result["invention_list"], cfg) == []
    buy = {row.type_id: row.quantity for row in result["buy_list"]}
    parity = DECRYPTORS["Parity"].type_id
    # 10 attempts x 2 datacores = 20, minus manual 7 + corp-wide ESI 3.
    assert buy[300] == pytest.approx(10.0)
    assert buy[parity] == pytest.approx(10.0)
    assert 200 not in buy


@pg_helpers.postgres_required()
def test_plan_production_buy_list_does_not_double_count_stock_shared_with_manufacturing(monkeypatch, tenant):
    """Type 300 is both a manufacturing material and an invention datacore.
    Manufacturing already consumed 5 of the 5 on hand (buy 3 of its 8).
    Invention's own 8 must not treat those 5 as free again, and must add
    onto the manufacturing quantity rather than replacing it."""
    stock_targets = [(10, "T2 Widget", 1, 0, 0)]

    def blueprint_for(type_id):
        if type_id == 10:
            return ("Tech II", (110, 1, 1.0))
        return ("Input", None)

    def current_stock(type_id, manual_stock, cfg, bp):
        return 5.0 if type_id == 300 else 0.0

    _install_invention_buy_list_plan(
        monkeypatch, stock_targets,
        blueprint_for=blueprint_for,
        chosen_for=lambda type_id: _fake_invention_result(200, decryptor="None"),
        materials=lambda blueprint_id, activity_id: [(300, 8.0)] if blueprint_id == 110 else [],
        datacores=lambda t1_id: [(300, 8)],
        # A large station pile must not be reused. Availability is corp-wide
        # _current_stock, and manufacturing already consumed that 5.
        station_stock=lambda type_id, location_id: 100.0 if type_id == 300 else 0.0,
        categories=lambda type_id: 9,
        current_stock=current_stock,
    )
    cfg = ProductionConfig(
        invention_location_id=5000, bpc_inventory=1.0, min_margin=0.0, component_overbuild=0.0,
    )
    result = engine.plan_production(cfg)

    buy = {row.type_id: row.quantity for row in result["buy_list"]}
    # 3 (manufacturing shortfall) + 8 (invention; the 5 corp-wide units are
    # already on the stock_used ledger). Ignoring the ledger would buy
    # 3 + (8 - 5) = 6. Overwriting would buy 8. Netting against the station's
    # 100 would buy only the manufacturing 3.
    assert buy == {300: pytest.approx(11.0)}
    row = result["buy_list"][0]
    assert row.on_hand_pct == pytest.approx(5.0 / 16.0 * 100)


# ------------------------------------------------------------- t1_bpc_invention_needs
def test_t1_bpc_invention_needs_reports_missing_copies_and_bpo_presence(monkeypatch):
    # GitHub issue #114: the T1-blueprint-only slice of invention_logistics'
    # combined demand, plus a BPO-on-site check.
    from eve_trader.production.models import InventionNeedRow
    cfg = ProductionConfig(invention_location_id=5000)
    need = InventionNeedRow(type_id=10, type_name="T2 Widget", t1_blueprint_type_id=200,
                             t1_blueprint_name="Widget Blueprint", decryptor="Parity", probability=0.5,
                             output_runs=2, runs_needed=10, bpcs_needed=5, recommended_invention_runs=6,
                             t1_bpc_target_runs=6)
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: (type_id, 1, f"Item{type_id}", 1.0, 1, 1, 0, None))
    monkeypatch.setattr(storage, "get_type_category", lambda type_id: 9)  # real T1 blueprint, not a relic
    monkeypatch.setattr(storage, "available_blueprint_copies", lambda type_id, location_id, **kwargs: 4.0)
    monkeypatch.setattr(storage, "has_bpo_at_location", lambda type_id, location_id, **kwargs: True)

    rows = engine.t1_bpc_invention_needs([need], cfg)

    assert len(rows) == 1
    row = rows[0]
    assert row.type_id == 200
    assert row.needed == 6
    assert row.available == 4
    assert row.missing == 2  # 6 needed - 4 available copies
    assert row.bpo_present is True
    assert row.stockpile_pct == pytest.approx(4 / 6 * 100)


def test_t1_bpc_invention_needs_relic_uses_generic_stock_and_never_shows_a_bpo(monkeypatch):
    """Same relic-routing fix as invention_logistics' own mirrored test -
    confirmed real bug, reported by a user, 2026-08-30."""
    from eve_trader.production.models import InventionNeedRow
    cfg = ProductionConfig(invention_location_id=5000)
    need = InventionNeedRow(type_id=10, type_name="T3 Widget", t1_blueprint_type_id=302,
                             t1_blueprint_name="Intact Power Cores", decryptor="Parity", probability=0.26,
                             output_runs=20, runs_needed=10, bpcs_needed=5, recommended_invention_runs=6,
                             t1_bpc_target_runs=6)
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: (type_id, 1, f"Item{type_id}", 1.0, 1, 1, 0, None))
    monkeypatch.setattr(storage, "get_type_category", lambda type_id: ANCIENT_RELIC_CATEGORY_ID)  # a relic

    def _available_blueprint_copies(type_id, location_id, **kwargs):
        raise AssertionError("must not call available_blueprint_copies for a Tech III relic type_id")
    monkeypatch.setattr(storage, "available_blueprint_copies", _available_blueprint_copies)
    monkeypatch.setattr(storage, "esi_stock_at_location", lambda type_id, location_id, **kwargs: 4.0)
    # A relic type_id genuinely never has a quantity==-1 row in the
    # blueprint tables (it was never a blueprint) - has_bpo_at_location
    # naturally returns False for it with no special-casing needed, so this
    # is left un-mocked/real here to prove that (storage.connect() isn't
    # reached in this monkeypatched-everything-else test, so a real call
    # would raise "no current tenant set" if this ever stopped being true).
    monkeypatch.setattr(storage, "has_bpo_at_location", lambda type_id, location_id, **kwargs: False)

    rows = engine.t1_bpc_invention_needs([need], cfg)

    assert len(rows) == 1
    row = rows[0]
    assert row.type_id == 302
    assert row.available == 4
    assert row.missing == 2  # 6 needed - 4 available units
    assert row.bpo_present is False


def test_t1_bpc_invention_needs_aggregates_across_stock_targets_sharing_a_t1_blueprint(monkeypatch):
    from eve_trader.production.models import InventionNeedRow
    cfg = ProductionConfig(invention_location_id=5000)
    need_a = InventionNeedRow(type_id=10, type_name="T2 Widget A", t1_blueprint_type_id=200,
                               t1_blueprint_name="Widget Blueprint", decryptor="Parity", probability=0.5,
                               output_runs=2, runs_needed=10, bpcs_needed=5, recommended_invention_runs=6,
                             t1_bpc_target_runs=6)
    need_b = InventionNeedRow(type_id=11, type_name="T2 Widget B", t1_blueprint_type_id=200,
                               t1_blueprint_name="Widget Blueprint", decryptor="Attainment", probability=0.4,
                               output_runs=1, runs_needed=4, bpcs_needed=4, recommended_invention_runs=10,
                               t1_bpc_target_runs=10)
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: (type_id, 1, f"Item{type_id}", 1.0, 1, 1, 0, None))
    monkeypatch.setattr(storage, "get_type_category", lambda type_id: 9)  # real T1 blueprint, not a relic
    monkeypatch.setattr(storage, "available_blueprint_copies", lambda type_id, location_id, **kwargs: 0.0)
    monkeypatch.setattr(storage, "has_bpo_at_location", lambda type_id, location_id, **kwargs: False)

    rows = engine.t1_bpc_invention_needs([need_a, need_b], cfg)

    assert len(rows) == 1
    assert rows[0].needed == 16  # 6 + 10 t1_bpc_target_runs, both needing the same T1 blueprint


def test_t1_bpc_invention_needs_stockpile_pct_uncapped_above_100(monkeypatch):
    """Confirmed with the user, 2026-08-31: owning more T1 BPC runs than
    currently needed is a real, useful signal, not something to flatten to
    the same 100% a right-on-target row would also show."""
    from eve_trader.production.models import InventionNeedRow
    cfg = ProductionConfig(invention_location_id=5000)
    need = InventionNeedRow(type_id=10, type_name="T2 Widget", t1_blueprint_type_id=200,
                             t1_blueprint_name="Widget Blueprint", decryptor="Parity", probability=0.5,
                             output_runs=2, runs_needed=10, bpcs_needed=5, recommended_invention_runs=6,
                             t1_bpc_target_runs=6)
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: (type_id, 1, f"Item{type_id}", 1.0, 1, 1, 0, None))
    monkeypatch.setattr(storage, "get_type_category", lambda type_id: 9)  # real T1 blueprint, not a relic
    monkeypatch.setattr(storage, "available_blueprint_copies", lambda type_id, location_id, **kwargs: 18.0)  # 3x needed (6)
    monkeypatch.setattr(storage, "has_bpo_at_location", lambda type_id, location_id, **kwargs: True)

    rows = engine.t1_bpc_invention_needs([need], cfg)

    assert len(rows) == 1
    assert rows[0].needed == 6
    assert rows[0].available == 18
    assert rows[0].missing == 0
    assert rows[0].stockpile_pct == pytest.approx(300.0)


def test_t1_bpc_invention_needs_empty_without_location_configured(monkeypatch):
    from eve_trader.production.models import InventionNeedRow
    cfg = ProductionConfig(invention_location_id=None)
    need = InventionNeedRow(type_id=10, type_name="T2 Widget", t1_blueprint_type_id=200,
                             t1_blueprint_name="Widget Blueprint", decryptor="Parity", probability=0.5,
                             output_runs=2, runs_needed=10, bpcs_needed=5, recommended_invention_runs=6,
                             t1_bpc_target_runs=6)

    assert engine.t1_bpc_invention_needs([need], cfg) == []


def test_t1_bpc_invention_needs_skips_rows_with_no_runs_needed(monkeypatch):
    from eve_trader.production.models import InventionNeedRow
    cfg = ProductionConfig(invention_location_id=5000)
    need = InventionNeedRow(type_id=10, type_name="T2 Widget", t1_blueprint_type_id=200,
                             t1_blueprint_name="Widget Blueprint", decryptor="Parity", probability=0.5,
                             output_runs=2, runs_needed=0, bpcs_needed=0, recommended_invention_runs=0)

    assert engine.t1_bpc_invention_needs([need], cfg) == []


def test_t1_bpc_invention_needs_sums_t1_bpc_target_runs_not_recommended(monkeypatch):
    """plan_production path: T1 'needed' is the independent forward buffer,
    summed per T1 blueprint, not recommended_invention_runs (which nets
    owned T2 BPCs and would compound if used as the T1 target)."""
    from eve_trader.production.models import InventionNeedRow
    cfg = ProductionConfig(invention_location_id=5000)
    need_a = InventionNeedRow(
        type_id=10, type_name="T2 Widget A", t1_blueprint_type_id=200,
        t1_blueprint_name="Widget Blueprint", decryptor="Parity", probability=0.5,
        output_runs=5, runs_needed=0, bpcs_needed=4, recommended_invention_runs=8,
        t1_bpc_target_runs=16,
    )
    need_b = InventionNeedRow(
        type_id=11, type_name="T2 Widget B", t1_blueprint_type_id=200,
        t1_blueprint_name="Widget Blueprint", decryptor="Parity", probability=0.5,
        output_runs=5, runs_needed=0, bpcs_needed=0, recommended_invention_runs=0,
        t1_bpc_target_runs=8,
    )
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: (type_id, 1, f"Item{type_id}", 1.0, 1, 1, 0, None))
    monkeypatch.setattr(storage, "get_type_category", lambda type_id: 9)
    monkeypatch.setattr(storage, "available_blueprint_copies", lambda type_id, location_id, **kwargs: 0.0)
    monkeypatch.setattr(storage, "has_bpo_at_location", lambda type_id, location_id, **kwargs: False)

    rows = engine.t1_bpc_invention_needs([need_a, need_b], cfg)
    assert len(rows) == 1
    assert rows[0].needed == 24  # 16 + 8 t1_bpc_target_runs, ignoring recommended 8 + 0


# --------------------------------------------------------------------- Alchemy
# Informational normal-vs-alchemy ISK/hour comparison. Caesarium Cadmide
# numbers below are the confirmed fixture from the feature spec:
#   normal: 100 Cadmium + 100 Caesium + 5 Oxygen Fuel Block -> 200 Caesarium, 3h
#   alchemy: 100 Cadmium + 100 Scandium + 5 Hydrogen Fuel Block -> 1 Unrefined, 6h
#   reprocess (100% base): 164 Cadmium + 36 Caesarium Cadmide
#   at 55% scrapmetal yield: floor(164*0.55)=90 Cadmium, floor(36*0.55)=19 Caesarium
_CAESARIUM = 16675
_UNREFINED = 32824
_NORMAL_BP = 46166
_ALCHEMY_BP = 46190
_CADMIUM = 16643
_CAESIUM = 16647
_SCANDIUM = 16639
_OXYGEN_FB = 4312
_HYDROGEN_FB = 4246


def _alchemy_names(type_id):
    return {
        _CAESARIUM: "Caesarium Cadmide",
        _UNREFINED: "Unrefined Caesarium Cadmide",
        _CADMIUM: "Cadmium",
        _CAESIUM: "Caesium",
        _SCANDIUM: "Scandium",
        _OXYGEN_FB: "Oxygen Fuel Block",
        _HYDROGEN_FB: "Hydrogen Fuel Block",
    }.get(type_id)


def _alchemy_sde_type(type_id):
    name = _alchemy_names(type_id)
    if name is None:
        return None
    return (type_id, 0, name, 0.01, 1, None, None, None)


def _install_caesarium_alchemy_sde(monkeypatch):
    """Minimal SDE fixture for the Caesarium Cadmide / Unrefined pair."""
    def fake_bp(product_type_id):
        if product_type_id == _CAESARIUM:
            return (_NORMAL_BP, 11, 200.0)
        if product_type_id == _UNREFINED:
            return (_ALCHEMY_BP, 11, 1.0)
        return None

    def fake_materials(blueprint_type_id, activity_id):
        if blueprint_type_id == _NORMAL_BP:
            return [(_CADMIUM, 100.0), (_CAESIUM, 100.0), (_OXYGEN_FB, 5.0)]
        if blueprint_type_id == _ALCHEMY_BP:
            return [(_CADMIUM, 100.0), (_SCANDIUM, 100.0), (_HYDROGEN_FB, 5.0)]
        return []

    def fake_time(blueprint_type_id, activity_id):
        if blueprint_type_id == _NORMAL_BP:
            return 3 * 3600
        if blueprint_type_id == _ALCHEMY_BP:
            return 6 * 3600
        return None

    def fake_unrefined():
        return {"unrefined caesarium cadmide": _UNREFINED}

    monkeypatch.setattr(storage, "get_blueprint_for_product", fake_bp)
    monkeypatch.setattr(storage, "get_sde_type", _alchemy_sde_type)
    monkeypatch.setattr(storage, "unrefined_type_ids", fake_unrefined)
    monkeypatch.setattr(storage, "get_blueprint_materials", fake_materials)
    monkeypatch.setattr(storage, "get_blueprint_time", fake_time)
    monkeypatch.setattr(storage, "get_type_materials",
                         lambda type_id: [(_CADMIUM, 164.0), (_CAESARIUM, 36.0)] if type_id == _UNREFINED else [])
    monkeypatch.setattr(storage, "get_portion_size", lambda type_id: 1 if type_id == _UNREFINED else None)
    monkeypatch.setattr(engine, "_haul_volume", lambda type_id, cfg: 0.0)


def test_compare_alchemy_disabled_does_not_touch_storage_or_refining(monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("disabled alchemy path must not touch storage/refining")

    monkeypatch.setattr(storage, "get_blueprint_for_product", boom)
    monkeypatch.setattr(storage, "unrefined_type_ids", boom)
    monkeypatch.setattr(storage, "get_sde_type", boom)
    monkeypatch.setattr(storage, "get_type_materials", boom)
    monkeypatch.setattr(engine, "find_alchemy_alternative", boom)
    monkeypatch.setattr(engine, "scrapmetal_yield", boom)
    monkeypatch.setattr(engine, "apply_reprocessing_yield", boom)

    assert compare_alchemy_profitability(_CAESARIUM, ProductionConfig(alchemy_reactions_enabled=False)) is None


def test_find_alchemy_alternative_returns_none_for_non_reaction(monkeypatch):
    monkeypatch.setattr(storage, "get_blueprint_for_product", lambda type_id: (999, 1, 1.0))  # manufacturing
    assert find_alchemy_alternative(_CAESARIUM) is None


def test_find_alchemy_alternative_returns_none_without_unrefined_counterpart(monkeypatch):
    monkeypatch.setattr(storage, "get_blueprint_for_product",
                         lambda type_id: (_NORMAL_BP, 11, 200.0) if type_id == _CAESARIUM else None)
    monkeypatch.setattr(storage, "get_sde_type", _alchemy_sde_type)
    monkeypatch.setattr(storage, "unrefined_type_ids", lambda: {})
    assert find_alchemy_alternative(_CAESARIUM) is None


def test_find_alchemy_alternative_returns_none_when_unrefined_has_no_recipe(monkeypatch):
    monkeypatch.setattr(storage, "get_blueprint_for_product",
                         lambda type_id: (_NORMAL_BP, 11, 200.0) if type_id == _CAESARIUM else None)
    monkeypatch.setattr(storage, "get_sde_type", _alchemy_sde_type)
    monkeypatch.setattr(storage, "unrefined_type_ids",
                         lambda: {"unrefined caesarium cadmide": _UNREFINED})
    assert find_alchemy_alternative(_CAESARIUM) is None


def test_find_alchemy_alternative_returns_none_when_unrefined_has_no_materials(monkeypatch):
    _install_caesarium_alchemy_sde(monkeypatch)
    monkeypatch.setattr(storage, "get_type_materials", lambda type_id: [])
    assert find_alchemy_alternative(_CAESARIUM) is None


def test_find_alchemy_alternative_returns_known_caesarium_pair(monkeypatch):
    _install_caesarium_alchemy_sde(monkeypatch)
    alt = find_alchemy_alternative(_CAESARIUM)
    assert alt is not None
    alchemy_recipe, unrefined_type_id, reprocess_materials = alt
    assert alchemy_recipe == (_ALCHEMY_BP, 11, 1.0)
    assert unrefined_type_id == _UNREFINED
    assert reprocess_materials == [(_CADMIUM, 164.0), (_CAESARIUM, 36.0)]


def test_compare_alchemy_returns_none_when_no_unrefined_pair(monkeypatch):
    monkeypatch.setattr(storage, "get_blueprint_for_product",
                         lambda type_id: (_NORMAL_BP, 11, 200.0) if type_id == _CAESARIUM else None)
    monkeypatch.setattr(storage, "get_sde_type", _alchemy_sde_type)
    monkeypatch.setattr(storage, "unrefined_type_ids", lambda: {})
    cfg = ProductionConfig(alchemy_reactions_enabled=True)
    assert compare_alchemy_profitability(_CAESARIUM, cfg) is None


def test_compare_alchemy_profitability_caesarium_isk_per_hour(monkeypatch):
    from eve_trader.refining.config import RefiningConfig

    _install_caesarium_alchemy_sde(monkeypatch)
    cfg = ProductionConfig(
        alchemy_reactions_enabled=True,
        haul_cost_per_m3=0.0,
        market_fees=0.0,  # isolated quantity/time fixture; fee-netting has its own test
        reactions_skill_level=0,  # isolates this from the (unrelated) job-time skill bonus
    )
    result = compare_alchemy_profitability(
        _CAESARIUM, cfg, home=_caesarium_home_quotes(), jita={}, cost_indices={}, adjusted_prices={},
        refining_cfg=RefiningConfig(scrapmetal_processing_skill_level=5),
    )
    assert result is not None
    assert result.product_type_id == _CAESARIUM
    assert result.product_type_name == "Caesarium Cadmide"
    assert result.alchemy_unrefined_type_id == _UNREFINED
    assert result.alchemy_unrefined_type_name == "Unrefined Caesarium Cadmide"
    assert result.scrapmetal_yield_pct == pytest.approx(0.55)
    # normal: (200*5000 - (100*1000 + 100*2000 + 5*20000)) / 3 = 200000
    # alchemy: ((90*1000 + 19*5000) - (100*1000 + 100*100 + 5*10000)) / 6 = 4166.666...
    assert result.normal_isk_per_hour == pytest.approx(200_000.0)
    assert result.alchemy_isk_per_hour == pytest.approx(25_000.0 / 6.0)


def _caesarium_home_quotes():
    sells = {
        _CADMIUM: 1000.0,
        _CAESIUM: 2000.0,
        _SCANDIUM: 100.0,
        _OXYGEN_FB: 20000.0,
        _HYDROGEN_FB: 10000.0,
        _CAESARIUM: 5000.0,
    }
    return {
        tid: CurrentPrice(type_id=tid, updated="", buy=price * 0.9, sell=price)
        for tid, price in sells.items()
    }


def test_compare_alchemy_nets_market_fees_like_margin_home(monkeypatch):
    """Output value (normal product and alchemy reprocess yields) must use
    the same (1 - market_fees) factor as margin_home - otherwise the ISK/h
    note sits ~5% too high next to potential_daily_profit on the same row."""
    from eve_trader.refining.config import RefiningConfig

    _install_caesarium_alchemy_sde(monkeypatch)
    cfg = ProductionConfig(
        alchemy_reactions_enabled=True,
        haul_cost_per_m3=0.0,
        market_fees=0.05,
        reactions_skill_level=0,  # isolates this from the (unrelated) job-time skill bonus
    )
    result = compare_alchemy_profitability(
        _CAESARIUM, cfg, home=_caesarium_home_quotes(), jita={},
        cost_indices={}, adjusted_prices={},
        refining_cfg=RefiningConfig(scrapmetal_processing_skill_level=5),
    )
    assert result is not None
    # normal: (200*5000*0.95 - 400000) / 3 = 183333.333...
    # alchemy: ((90*1000 + 19*5000)*0.95 - 160000) / 6 = 2625
    assert result.normal_isk_per_hour == pytest.approx((200 * 5000 * 0.95 - 400_000) / 3)
    assert result.alchemy_isk_per_hour == pytest.approx((185_000 * 0.95 - 160_000) / 6)


def test_compare_alchemy_reprocesses_full_recipe_output_qty(monkeypatch):
    """Alchemy reprocess input is the recipe's own product qty, not a
    hardcoded 1 - a formula that produced 2 Unrefined per run would
    otherwise understate yield by half."""
    from eve_trader.refining.config import RefiningConfig

    _install_caesarium_alchemy_sde(monkeypatch)

    def fake_bp(product_type_id):
        if product_type_id == _CAESARIUM:
            return (_NORMAL_BP, 11, 200.0)
        if product_type_id == _UNREFINED:
            return (_ALCHEMY_BP, 11, 2.0)
        return None

    monkeypatch.setattr(storage, "get_blueprint_for_product", fake_bp)
    cfg = ProductionConfig(
        alchemy_reactions_enabled=True,
        haul_cost_per_m3=0.0,
        market_fees=0.0,
        reactions_skill_level=0,  # isolates this from the (unrelated) job-time skill bonus
    )
    result = compare_alchemy_profitability(
        _CAESARIUM, cfg, home=_caesarium_home_quotes(), jita={},
        cost_indices={}, adjusted_prices={},
        refining_cfg=RefiningConfig(scrapmetal_processing_skill_level=5),
    )
    assert result is not None
    # 2 Unrefined @ 55%: floor(2*164*0.55)=180 Cadmium, floor(2*36*0.55)=39 Caesarium
    # value 180*1000 + 39*5000 = 375000; cost still 160000; / 6h
    assert result.alchemy_isk_per_hour == pytest.approx((375_000 - 160_000) / 6)


@pg_helpers.postgres_required()
def test_discover_build_candidates_skips_alchemy_lookups_when_disabled(monkeypatch, tenant):
    monkeypatch.setattr(engine, "_PlanContext", _FakePlanContext)
    monkeypatch.setattr(storage, "load_sde_types_with_market_group", lambda: [
        (2, "Caesarium Cadmide", 1.0, 100, None, 4),
    ])
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Reaction", (_NORMAL_BP, 11, 200.0)))
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 100.0)
    monkeypatch.setattr(engine, "_build_margin", lambda *a, **k: 0.5)
    monkeypatch.setattr(engine, "find_alchemy_alternative",
                         lambda *a, **k: (_ for _ in ()).throw(AssertionError("alchemy must not be looked up")))

    results = engine.discover_build_candidates(
        ProductionConfig(min_margin=0.15, alchemy_reactions_enabled=False),
        client=_FakeGmClient(),
    )

    assert [r["type_id"] for r in results] == [2]
    assert "alchemy_comparison" not in results[0]


@pg_helpers.postgres_required()
def test_discover_build_candidates_attaches_alchemy_comparison_when_enabled(monkeypatch, tenant):
    fake = AlchemyComparison(
        product_type_id=2, product_type_name="Caesarium Cadmide",
        normal_isk_per_hour=200000.0, alchemy_isk_per_hour=4166.67,
        alchemy_unrefined_type_id=_UNREFINED,
        alchemy_unrefined_type_name="Unrefined Caesarium Cadmide",
        scrapmetal_yield_pct=0.55,
    )
    monkeypatch.setattr(engine, "_PlanContext", _FakePlanContext)
    monkeypatch.setattr(storage, "load_sde_types_with_market_group", lambda: [
        (2, "Caesarium Cadmide", 1.0, 100, None, 4),
    ])
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Reaction", (_NORMAL_BP, 11, 200.0)))
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 100.0)
    monkeypatch.setattr(engine, "_build_margin", lambda *a, **k: 0.5)
    monkeypatch.setattr(engine, "find_alchemy_alternative", lambda type_id: None)
    monkeypatch.setattr(engine, "compare_alchemy_profitability", lambda *a, **k: fake)

    results = engine.discover_build_candidates(
        ProductionConfig(min_margin=0.15, alchemy_reactions_enabled=True),
        client=_FakeGmClient(),
    )

    assert results[0]["alchemy_comparison"] == fake


# ------------------------------------------- Alchemy as a real recipe choice
# The same Caesarium Cadmide fixture as above, now driving the *real*
# buy-vs-build engine rather than the informational ISK/hour column:
#   normal:  100 Cadmium + 100 Caesium + 5 Oxygen Fuel Block -> 200 Caesarium
#   alchemy: 100 Cadmium + 100 Scandium + 5 Hydrogen Fuel Block -> 1 Unrefined
#   reprocessing 1 Unrefined at 55%: 90 Cadmium + 19 Caesarium
# So one alchemy run recovers 19 Caesarium and drops 90 Cadmium as a
# byproduct - both numbers every expectation below is built from.
_ALCHEMY_BASE_SELLS = {
    _CADMIUM: 1000.0,
    _CAESIUM: 2000.0,
    _SCANDIUM: 100.0,
    _OXYGEN_FB: 20000.0,
    _HYDROGEN_FB: 10000.0,
    _CAESARIUM: 5000.0,
}
# A second, unrelated stock target sharing the alchemy byproduct (Cadmium) -
# the "does a byproduct actually reduce demand elsewhere in the same plan"
# shape plan_production's two-pass call exists for.
_WIDGET = 90001
_WIDGET_BP = 90002


def _boom_alchemy(*args, **kwargs):
    raise AssertionError("disabled alchemy path must not run")


def _install_alchemy_recipe_engine(monkeypatch):
    """Caesarium fixture + the flat ME/TE, no-facility-fee, skill-5
    reprocessing context every recipe-choice test below shares, so expected
    costs are exact arithmetic rather than structure/rig-dependent."""
    from eve_trader.refining.config import RefiningConfig

    _install_caesarium_alchemy_sde(monkeypatch)
    monkeypatch.setattr(storage, "get_manual_blueprint_copy_cost_per_run", lambda type_id: None)
    monkeypatch.setattr(storage, "find_invention_recipe_candidates_by_product_type_id", lambda blueprint_id: ())
    monkeypatch.setattr(engine, "_activity_mods",
                         lambda activity, type_id, cfg, cost_indices, blueprint_id=None: (1.0, 1.0, 0.0))
    monkeypatch.setattr(engine, "REFINING_CONFIG", RefiningConfig(scrapmetal_processing_skill_level=5))


def _alchemy_home(**overrides):
    sells = dict(_ALCHEMY_BASE_SELLS)
    sells.update({int(tid): price for tid, price in overrides.items()})
    return {tid: CurrentPrice(type_id=tid, updated="", buy=price * 0.9, sell=price)
            for tid, price in sells.items()}


def _alchemy_cost_indices():
    return {f"alchemy:{_CAESARIUM}": find_alchemy_alternative(_CAESARIUM)}


def test_unit_cost_picks_alchemy_when_cheaper(monkeypatch):
    # Caesium priced at 20,000 makes the normal recipe far more expensive
    # than the alchemy path, so _unit_cost must switch recipes on its own -
    # the same "price every candidate, keep the cheapest, record which won"
    # shape _tech_ii_mods already uses across decryptors.
    _install_alchemy_recipe_engine(monkeypatch)
    cfg = ProductionConfig(alchemy_reactions_enabled=True, haul_cost_per_m3=0.0)
    alchemy_memo = {}

    cost = engine._unit_cost(_CAESARIUM, cfg, _alchemy_home(**{str(_CAESIUM): 20_000.0}), {}, {}, {}, {},
                             _alchemy_cost_indices(), {}, 0, alchemy_memo)

    # normal: (100*1000 + 100*20000 + 5*20000) / 200 = 11,000 per unit
    # alchemy: (100*1000 + 100*100 + 5*10000 - 90*1000 byproduct credit) / 19
    assert cost == pytest.approx(70_000.0 / 19.0)
    assert alchemy_memo[_CAESARIUM] is True


def test_unit_cost_picks_normal_reaction_when_cheaper(monkeypatch):
    # The other direction (same pair as the decryptor tests' own "cheapest
    # wins" + "sanity check the other way" shape): at the base prices the
    # normal recipe is cheaper, so nothing about the plan may change.
    _install_alchemy_recipe_engine(monkeypatch)
    cfg = ProductionConfig(alchemy_reactions_enabled=True, haul_cost_per_m3=0.0)
    alchemy_memo = {}

    cost = engine._unit_cost(_CAESARIUM, cfg, _alchemy_home(), {}, {}, {}, {},
                             _alchemy_cost_indices(), {}, 0, alchemy_memo)

    # normal: (100*1000 + 100*2000 + 5*20000) / 200 = 2,000 per unit, well
    # under the alchemy path's 70,000/19 = ~3,684.
    assert cost == pytest.approx(2_000.0)
    assert alchemy_memo[_CAESARIUM] is False


def test_unit_cost_ignores_alchemy_when_feature_flag_is_off(monkeypatch):
    # The flag has to gate the *cost* engine too, not just the display
    # column - otherwise turning it off would leave build costs alchemy-
    # priced while the Bauliste queued the normal recipe.
    _install_alchemy_recipe_engine(monkeypatch)
    monkeypatch.setattr(engine, "_alchemy_unit_cost", _boom_alchemy)
    cfg = ProductionConfig(alchemy_reactions_enabled=False, haul_cost_per_m3=0.0)
    alchemy_memo = {}

    cost = engine._unit_cost(_CAESARIUM, cfg, _alchemy_home(**{str(_CAESIUM): 20_000.0}), {}, {}, {}, {},
                             _alchemy_cost_indices(), {}, 0, alchemy_memo)

    assert cost == pytest.approx(5_000.0)  # min(buy 5,000, normal build 11,000) - never the 3,684 alchemy path
    assert alchemy_memo[_CAESARIUM] is False


def test_expand_all_alchemy_build_run_uses_unrefined_blueprint(monkeypatch):
    # classify_activity/storage.get_blueprint_for_product always return the
    # *normal* recipe, so the substitution can only happen inside
    # _expand_all - and the run count has to be sized off how much Caesarium
    # one run actually recovers (19), not off the normal recipe's 200/run.
    _install_alchemy_recipe_engine(monkeypatch)
    monkeypatch.setattr(engine, "_buy_or_build_decision",
                         lambda type_id, cfg, home, jita, manual_overrides, cost_memo, bp, depth: "Buy" if bp is None else "Build")
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 0.0)
    monkeypatch.setattr(engine, "_current_stock", lambda *a, **k: 0.0)
    cfg = ProductionConfig(component_overbuild=0.0)
    cost_indices = _alchemy_cost_indices()

    normal_buy, normal_runs = engine._expand_all(
        {_CAESARIUM: 38.0}, cfg, {}, {}, {}, {}, {}, {}, {}, {}, {}, cost_indices=cost_indices)
    alchemy_buy, alchemy_runs = engine._expand_all(
        {_CAESARIUM: 38.0}, cfg, {}, {}, {}, {}, {}, {}, {}, {}, {}, cost_indices=cost_indices,
        alchemy_memo={_CAESARIUM: True})

    assert normal_runs == {(_NORMAL_BP, ACTIVITY_REACTION, _CAESARIUM): 1}  # ceil(38/200)
    assert normal_buy == {_CADMIUM: 100, _CAESIUM: 100, _OXYGEN_FB: 5}
    assert alchemy_runs == {(_ALCHEMY_BP, ACTIVITY_REACTION, _UNREFINED): 2}  # ceil(38/19)
    assert alchemy_buy == {_CADMIUM: 200, _SCANDIUM: 200, _HYDROGEN_FB: 10}


def test_expand_all_byproduct_stock_nets_against_material_demand(monkeypatch):
    # The overlay half of the two-pass mechanism, in isolation: byproduct
    # stock offsets a material's demand exactly like real on-hand stock.
    _install_alchemy_recipe_engine(monkeypatch)
    monkeypatch.setattr(engine, "_buy_or_build_decision",
                         lambda type_id, cfg, home, jita, manual_overrides, cost_memo, bp, depth: "Buy" if bp is None else "Build")
    monkeypatch.setattr(engine, "_unit_cost", lambda *a, **k: 0.0)
    monkeypatch.setattr(engine, "_current_stock", lambda *a, **k: 0.0)
    cfg = ProductionConfig(component_overbuild=0.0)

    buy_totals, _ = engine._expand_all(
        {_CAESARIUM: 38.0}, cfg, {}, {}, {}, {}, {}, {}, {}, {}, {},
        cost_indices=_alchemy_cost_indices(), alchemy_memo={_CAESARIUM: True},
        byproduct_stock={_CADMIUM: 180.0})

    # 2 alchemy runs need 200 Cadmium; their own 2 x 90 byproduct covers 180.
    assert buy_totals[_CADMIUM] == 20


def _install_alchemy_plan_sde(monkeypatch):
    """_install_alchemy_recipe_engine plus a plain Tech I "Widget" stock
    target whose own recipe consumes 1,000 Cadmium."""
    _install_alchemy_recipe_engine(monkeypatch)
    base_bp = storage.get_blueprint_for_product
    base_materials = storage.get_blueprint_materials
    base_sde_type = storage.get_sde_type

    monkeypatch.setattr(storage, "get_blueprint_for_product", lambda type_id: (
        (_WIDGET_BP, ACTIVITY_MANUFACTURING, 1.0) if type_id == _WIDGET else base_bp(type_id)))
    monkeypatch.setattr(storage, "get_blueprint_materials", lambda blueprint_id, activity_id: (
        [(_CADMIUM, 1000.0)] if blueprint_id == _WIDGET_BP else base_materials(blueprint_id, activity_id)))
    monkeypatch.setattr(storage, "get_sde_type", lambda type_id: (
        (type_id, 0, "Widget", 0.01, 1, None, None, None) if type_id == _WIDGET else base_sde_type(type_id)))
    monkeypatch.setattr(storage, "get_blueprint_time", lambda blueprint_id, activity_id: 3600)
    monkeypatch.setattr(storage, "load_sde_category_names", lambda: {})
    monkeypatch.setattr(storage, "get_type_category", lambda type_id: None)
    monkeypatch.setattr(engine, "job_category", lambda type_id: None)
    monkeypatch.setattr(engine, "_current_stock", lambda *a, **k: 0.0)
    monkeypatch.setattr(engine, "_build_margin", lambda *a, **k: 1.0)  # clears the min_margin gate


def _install_alchemy_plan_context(monkeypatch, home, cost_indices):
    class _FakeCtx:
        def __init__(self, cfg, extra_type_ids=()):
            self.stock_targets = [
                (_CAESARIUM, "Caesarium Cadmide", 38, 0, 0),
                (_WIDGET, "Widget", 1, 0, 0),
            ]
            self.manual_stock = {}
            self.manual_overrides = {}
            self.selected_decryptors = {}
            self.home = home
            self.jita = {}
            self.cost_indices = cost_indices
            self.adjusted_prices = {}
            self.adjusted_prices_available = True
    monkeypatch.setattr(engine, "_PlanContext", _FakeCtx)


@pg_helpers.postgres_required()
def test_plan_production_byproduct_credits_other_demand(monkeypatch, tenant):
    # Confirmed with the user during planning: an alchemy byproduct is real
    # physical stock that offsets demand elsewhere in the same plan, not a
    # cash credit. Caesarium's alchemy path drops 90 Cadmium per run, and
    # Widget (a completely separate stock target) needs 1,000 Cadmium - the
    # second _expand_all pass has to net the one against the other.
    _install_alchemy_plan_sde(monkeypatch)
    _install_alchemy_plan_context(monkeypatch, _alchemy_home(**{str(_CAESIUM): 20_000.0}), _alchemy_cost_indices())
    cfg = ProductionConfig(alchemy_reactions_enabled=True, component_overbuild=0.0, min_margin=0.0,
                            haul_cost_per_m3=0.0)

    result = engine.plan_production(cfg)

    build_by_id = {row.type_id: row for row in result["build_list"]}
    assert build_by_id[_UNREFINED].blueprint_type_id == _ALCHEMY_BP
    assert build_by_id[_UNREFINED].job_runs == 2  # ceil(38 Caesarium / 19 recovered per run)
    assert build_by_id[_UNREFINED].recipe_source == "alchemy"
    assert build_by_id[_WIDGET].recipe_source is None
    assert _CAESARIUM not in build_by_id  # the normal recipe is not queued alongside it

    buy_by_id = {row.type_id: row.quantity for row in result["buy_list"]}
    # Gross Cadmium demand is 2 x 100 (alchemy inputs) + 1,000 (Widget) =
    # 1,200; the 2 x 90 byproduct the alchemy runs themselves produce covers
    # 180 of it.
    assert buy_by_id[_CADMIUM] == 1020


def test_build_build_list_alchemy_row_has_unit_cost_and_margin(monkeypatch):
    # Gap 4 (docs/REACTION_CAPACITY_PLAN.md): cost_memo is keyed by the
    # *target* Reaction product, so an alchemy Build List row keyed by
    # "Unrefined X" used to show no unit_build_cost and no margin. The per-
    # Unrefined-X cost is the target's alchemy unit cost times how many
    # target units one Unrefined batch recovers (19 Caesarium from 1
    # Unrefined at 55% scrapmetal). Does not change any build/buy decision.
    _install_alchemy_recipe_engine(monkeypatch)
    monkeypatch.setattr(engine, "classify_activity",
                         lambda type_id: ("Reaction", (_ALCHEMY_BP, 11, 1.0))
                         if type_id == _UNREFINED else ("Reaction", None))
    monkeypatch.setattr(engine, "job_category", lambda type_id: "Reactions")
    monkeypatch.setattr(engine, "_activity_mods",
                         lambda *a, **k: (1.0, 1.0, 0.0))
    alchemy_unit = 70_000.0 / 19.0  # same figure as test_unit_cost_picks_alchemy_when_cheaper
    cost_memo = {_CAESARIUM: alchemy_unit}
    cost_indices = _alchemy_cost_indices()
    # One Unrefined X at home sell 80k -> margin vs 70k cost = (80k - 70k) / 70k
    home = _alchemy_home(**{str(_UNREFINED): 80_000.0})
    cfg = ProductionConfig(alchemy_reactions_enabled=True, market_fees=0.0)

    rows = engine._build_build_list(
        {(_ALCHEMY_BP, ACTIVITY_REACTION, _UNREFINED): 2},
        cost_memo, {}, cfg, home, cost_indices, {},
    )

    assert len(rows) == 1
    row = rows[0]
    assert row.recipe_source == "alchemy"
    assert row.type_id == _UNREFINED
    assert row.unit_build_cost == pytest.approx(70_000.0)  # alchemy_unit * 19 / 1
    assert row.margin == pytest.approx((80_000.0 - 70_000.0) / 70_000.0)


@pg_helpers.postgres_required()
def test_plan_production_alchemy_disabled_matches_pre_feature_behavior(monkeypatch, tenant):
    # Regression safety net, same short-circuit-proving shape as
    # test_compare_alchemy_disabled_does_not_touch_storage_or_refining: with
    # the flag off, none of the new code paths may run at all, and the plan
    # must be exactly the normal-recipe one this engine produced before the
    # feature existed.
    _install_alchemy_plan_sde(monkeypatch)
    _install_alchemy_plan_context(monkeypatch, _alchemy_home(), {})
    for name in ("_alchemy_unit_cost", "_alchemy_yield", "_alchemy_byproduct_stock",
                 "_alchemy_build_run_keys", "scrapmetal_yield", "apply_reprocessing_yield"):
        monkeypatch.setattr(engine, name, _boom_alchemy)
    cfg = ProductionConfig(alchemy_reactions_enabled=False, component_overbuild=0.0, min_margin=0.0,
                            haul_cost_per_m3=0.0)

    result = engine.plan_production(cfg)

    build_by_id = {row.type_id: row for row in result["build_list"]}
    assert set(build_by_id) == {_CAESARIUM, _WIDGET}
    assert build_by_id[_CAESARIUM].blueprint_type_id == _NORMAL_BP
    assert build_by_id[_CAESARIUM].job_runs == 1  # ceil(38 / 200 per normal run)
    assert all(row.recipe_source is None for row in result["build_list"])

    # 100 Cadmium for the one normal Caesarium run + 1,000 for Widget, with
    # no byproduct overlay netting anything off.
    assert {row.type_id: row.quantity for row in result["buy_list"]} == {
        _CADMIUM: 1100, _CAESIUM: 100, _OXYGEN_FB: 5}


def test_refining_settings_save_invalidates_production_build_cost_caches(monkeypatch):
    # scrapmetal_processing_skill_level now sets how much of an "Unrefined X"
    # batch reprocesses back into the target material, which feeds real
    # build costs/margins (engine._alchemy_unit_cost) - both Production
    # caches hold results computed from it, so a refining settings save has
    # to invalidate them, same as Production's own settings save does.
    from eve_trader.refining import actions as refining_actions
    from eve_trader.refining.config import RefiningConfig

    calls = []
    monkeypatch.setattr(refining_actions, "save_tenant_config_overrides", lambda *a, **k: None)
    monkeypatch.setattr(refining_actions, "invalidate_discover_cache", lambda: calls.append("discover"))
    monkeypatch.setattr(refining_actions, "invalidate_ship_margin_cache", lambda: calls.append("ship_margin"))

    refining_actions.do_update_settings({"scrapmetal_processing_skill_level": 4}, RefiningConfig())

    assert calls == ["discover", "ship_margin"]


# ------------------------------------ Alchemy in the Asset-Optimized Bauliste
# plan_asset_optimized doesn't call _expand_all - it's its own breadth-first
# walk with two parallel stock ledgers (stock_used for sizing, stock_used_
# on_hand for readiness). It also has no buy_list: unlike plan_production, a
# byproduct's effect on demand is only observable through a *downstream job's
# own job_runs*, so these fixtures give Cadmium a trivial recipe (1 Ore -> 1
# Cadmium) it doesn't have in the plan_production fixtures above.
_CADMIUM_BP = 90003
_ORE = 90004


def _install_alchemy_asset_plan_sde(monkeypatch, widget_cadmium_qty=1000.0):
    """_install_alchemy_plan_sde, plus Cadmium's own trivial 1 Ore -> 1
    Cadmium recipe. `widget_cadmium_qty` overrides the shared fixture's
    1,000 Cadmium/Widget ratio for tests that need a smaller, crisper claim
    (see the readiness test below) - a full replacement of get_blueprint_
    materials covering every known blueprint id, not a layered override, so
    the ratio is unambiguous at the call site rather than depending on
    monkeypatch application order."""
    _install_alchemy_plan_sde(monkeypatch)
    base_bp = storage.get_blueprint_for_product
    base_sde_type = storage.get_sde_type

    def fake_bp(type_id):
        if type_id == _CADMIUM:
            return (_CADMIUM_BP, ACTIVITY_MANUFACTURING, 1.0)
        return base_bp(type_id)

    def fake_materials(blueprint_id, activity_id):
        if blueprint_id == _CADMIUM_BP:
            return [(_ORE, 1.0)]
        if blueprint_id == _WIDGET_BP:
            return [(_CADMIUM, widget_cadmium_qty)]
        if blueprint_id == _NORMAL_BP:
            return [(_CADMIUM, 100.0), (_CAESIUM, 100.0), (_OXYGEN_FB, 5.0)]
        if blueprint_id == _ALCHEMY_BP:
            return [(_CADMIUM, 100.0), (_SCANDIUM, 100.0), (_HYDROGEN_FB, 5.0)]
        return []

    def fake_sde_type(type_id):
        if type_id == _ORE:
            return (type_id, 0, "Ore", 0.01, 1, None, None, None)
        return base_sde_type(type_id)

    monkeypatch.setattr(storage, "get_blueprint_for_product", fake_bp)
    monkeypatch.setattr(storage, "get_blueprint_materials", fake_materials)
    monkeypatch.setattr(storage, "get_sde_type", fake_sde_type)


@pg_helpers.postgres_required()
def test_plan_asset_optimized_uses_alchemy_recipe_when_cheaper(monkeypatch, tenant):
    # Same substitution _expand_all already makes for plan_production,
    # ported into plan_asset_optimized's own Phase A/C: the queued job is
    # keyed/named by the "Unrefined X" intermediate (the job actually
    # queued in EVE), sized off how much Caesarium one run recovers (19),
    # not the normal recipe's 200/run - and the normal recipe is not queued
    # alongside it.
    _install_alchemy_plan_sde(monkeypatch)
    _install_alchemy_plan_context(monkeypatch, _alchemy_home(**{str(_CAESIUM): 20_000.0}), _alchemy_cost_indices())
    cfg = ProductionConfig(alchemy_reactions_enabled=True, component_overbuild=0.0, min_margin=0.0,
                            haul_cost_per_m3=0.0)

    result = engine.plan_asset_optimized(cfg)

    jobs_by_id = {j.type_id: j for j in result["jobs"]}
    assert jobs_by_id[_UNREFINED].blueprint_type_id == _ALCHEMY_BP
    assert jobs_by_id[_UNREFINED].job_runs == 2  # ceil(38 Caesarium / 19 recovered per run)
    assert jobs_by_id[_UNREFINED].recipe_source == "alchemy"
    assert _CAESARIUM not in jobs_by_id


@pg_helpers.postgres_required()
def test_plan_asset_optimized_byproduct_credits_other_demand(monkeypatch, tenant):
    # Confirmed with the user: an alchemy byproduct is real physical stock
    # that offsets demand elsewhere in the same plan, not a cash credit -
    # same reasoning as plan_production's own version of this test.
    # plan_asset_optimized has no buy_list though, so the credit is observed
    # via Cadmium's own job_runs (see _install_alchemy_asset_plan_sde):
    # gross Cadmium demand is 2 alchemy runs x 100 + Widget's own 1,000 =
    # 1,200; the alchemy runs' own 2 x 90 byproduct covers 180 of it.
    _install_alchemy_asset_plan_sde(monkeypatch)
    _install_alchemy_plan_context(
        monkeypatch, _alchemy_home(**{str(_CAESIUM): 20_000.0, str(_ORE): 1.0}), _alchemy_cost_indices())
    cfg = ProductionConfig(alchemy_reactions_enabled=True, component_overbuild=0.0, min_margin=0.0,
                            haul_cost_per_m3=0.0)

    result = engine.plan_asset_optimized(cfg)

    jobs_by_id = {j.type_id: j for j in result["jobs"]}
    assert jobs_by_id[_UNREFINED].job_runs == 2
    assert jobs_by_id[_CADMIUM].job_runs == 1020
    assert jobs_by_id[_CADMIUM].recipe_source is None


@pg_helpers.postgres_required()
def test_plan_asset_optimized_byproduct_does_not_count_as_ready_now(monkeypatch, tenant):
    # The one genuinely new risk in this port: if the byproduct overlay
    # wrongly reached available_on_hand instead of just the sizing ledger,
    # Widget's whole 5-Cadmium claim would look fully covered by the
    # alchemy runs' 180 byproduct and its one job_run would show ready. It
    # must not - a byproduct this plan is merely proposing to produce is no
    # more physically on hand than an in-progress job's own output (see
    # plan_asset_optimized's own _current_stock/_stock_on_hand docstring,
    # the confirmed 2026-08-15 Sylramic Fibers bug this mirrors).
    _install_alchemy_asset_plan_sde(monkeypatch, widget_cadmium_qty=5.0)
    _install_alchemy_plan_context(
        monkeypatch, _alchemy_home(**{str(_CAESIUM): 20_000.0, str(_ORE): 1.0}), _alchemy_cost_indices())
    cfg = ProductionConfig(alchemy_reactions_enabled=True, component_overbuild=0.0, min_margin=0.0,
                            haul_cost_per_m3=0.0)

    result = engine.plan_asset_optimized(cfg)

    jobs_by_id = {j.type_id: j for j in result["jobs"]}
    assert jobs_by_id[_WIDGET].job_runs == 1
    assert jobs_by_id[_WIDGET].runs_ready_now == 0


@pg_helpers.postgres_required()
def test_plan_asset_optimized_alchemy_disabled_matches_pre_feature_behavior(monkeypatch, tenant):
    # Regression safety net, same short-circuit-proving shape as the
    # plan_production version: with the flag off, none of the new code
    # paths may run at all, and the plan must be exactly the normal-recipe
    # one this engine produced before the feature existed.
    _install_alchemy_plan_sde(monkeypatch)
    _install_alchemy_plan_context(monkeypatch, _alchemy_home(), {})
    for name in ("_alchemy_unit_cost", "_alchemy_yield", "_alchemy_byproduct_stock",
                 "_alchemy_build_run_keys", "scrapmetal_yield", "apply_reprocessing_yield"):
        monkeypatch.setattr(engine, name, _boom_alchemy)
    cfg = ProductionConfig(alchemy_reactions_enabled=False, component_overbuild=0.0, min_margin=0.0,
                            haul_cost_per_m3=0.0)

    result = engine.plan_asset_optimized(cfg)

    jobs_by_id = {j.type_id: j for j in result["jobs"]}
    assert set(jobs_by_id) == {_CAESARIUM, _WIDGET}
    assert jobs_by_id[_CAESARIUM].blueprint_type_id == _NORMAL_BP
    assert jobs_by_id[_CAESARIUM].job_runs == 1  # ceil(38 / 200 per normal run)
    assert all(j.recipe_source is None for j in result["jobs"])


def test_market_status_and_total_missing_count_listings_in_the_production_hub(monkeypatch):
    # #222: Production's Jita-side listed quantity follows ProductionConfig.hub_region_id,
    # never TradingConfig.jita_region_id.
    from eve_trader.config import TRADING_CONFIG
    monkeypatch.setattr(TRADING_CONFIG, "jita_region_id", 10000043)
    cfg = ProductionConfig(home_location_id=1000000000001, hub_region_id=10000032)
    regions = []
    monkeypatch.setattr(storage, "sell_order_qty_at_location", lambda type_id, location_id, **kwargs: 0.0)
    monkeypatch.setattr(storage, "sell_order_qty_in_region",
                        lambda type_id, region_id, **kwargs: regions.append(region_id) or 0.0)
    monkeypatch.setattr(storage, "manual_listed_stock_qty", lambda type_id, market: 0.0)
    monkeypatch.setattr(storage, "load_manual_stock", lambda: {})
    monkeypatch.setattr(storage, "esi_stock_at_location", lambda type_id, location_id, allowed_flags=None, exclude_intake_at_location_id=None, **kwargs: 0.0)
    monkeypatch.setattr(storage, "esi_incoming_industry_qty", lambda type_id, **_kwargs: {"runs": 0, "jobs": 0})
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Input", None))
    monkeypatch.setattr(storage, "load_stock_targets", lambda: [(1, "Item", 0.0, 20.0, 20.0)])

    engine.market_status(cfg)
    _total_missing(1, backup_stock=0.0, home_market_stock=0.0, jita_market_stock=20.0, current_stock=0.0, cfg=cfg)

    assert regions == [10000032, 10000032]


# ------------------------------------------------------- market_restock
HOME = 3000


def _stub_market_restock(monkeypatch, targets, esi, manual=None, listed=0.0, manual_listed=0.0,
                         esi_filtered=None, category_locations=None, location_options=None,
                         integrated_orders=None):
    """targets: [(type_id, name, backup, home_target, jita_target)];
    esi/esi_filtered/manual: {type_id: {location_id: qty}}. Pickup locations
    default to 1001/1002 as active category stations. integrated_orders:
    storage.list_integrated_special_order_items rows."""
    monkeypatch.setattr(storage, "load_stock_targets", lambda: targets)
    monkeypatch.setattr(storage, "list_integrated_special_order_items", lambda: list(integrated_orders or []))
    monkeypatch.setattr(storage, "load_category_locations",
                        lambda: {"Ships": 1001, "Modules": 1002} if category_locations is None else category_locations)
    monkeypatch.setattr(storage, "load_category_location_options", lambda: location_options or {})

    def fake_by_location(type_ids, allowed_flags=None, **kwargs):
        source = esi_filtered if (allowed_flags and esi_filtered is not None) else esi
        return {t: dict(source.get(t, {})) for t in type_ids}
    monkeypatch.setattr(storage, "esi_stock_by_location_bulk", fake_by_location)
    monkeypatch.setattr(storage, "manual_stock_by_location_bulk",
                        lambda type_ids: {t: dict((manual or {}).get(t, {})) for t in type_ids})
    monkeypatch.setattr(storage, "sell_order_qty_at_location", lambda type_id, location_id, **kwargs: listed)
    monkeypatch.setattr(
        storage, "manual_listed_stock_qty",
        lambda type_id, market: manual_listed.get(type_id, 0.0) if isinstance(manual_listed, dict) else manual_listed)
    monkeypatch.setattr(storage, "get_location_names", lambda ids: {i: f"Loc{i}" for i in ids})
    monkeypatch.setattr(engine, "_haul_volume", lambda type_id, cfg: 2.0)


def test_market_restock_pulls_shortfall_from_other_structure(monkeypatch):
    _stub_market_restock(monkeypatch, [(1, "Sabre", 0.0, 10.0, None)], {1: {HOME: 2.0, 1001: 20.0}}, listed=3.0)

    rows = engine.market_restock(ProductionConfig(home_location_id=HOME))

    assert len(rows) == 1
    row = rows[0]
    assert (row.from_location_id, row.from_location_name) == (1001, "Loc1001")
    assert row.quantity == 5.0  # 10 target - 3 listed - 2 unlisted at C-J
    assert row.volume_m3 == 10.0
    assert (row.home_listed, row.home_unlisted, row.home_short) == (3.0, 2.0, 5.0)


def test_market_restock_keeps_backup_reserve_outside_cj(monkeypatch):
    _stub_market_restock(monkeypatch, [(1, "Sabre", 15.0, 10.0, None)], {1: {1001: 20.0}})

    rows = engine.market_restock(ProductionConfig(home_location_id=HOME))

    assert [r.quantity for r in rows] == [5.0]  # 20 owned - 15 reserved


def test_market_restock_backup_spills_into_cj_stock(monkeypatch):
    # 5 elsewhere cover only part of an 8 backup; the other 3 come out of
    # C-J's 4, so only 1 C-J unit counts toward the market - nothing left to haul.
    _stub_market_restock(monkeypatch, [(1, "Sabre", 8.0, 10.0, None)], {1: {HOME: 4.0, 1001: 5.0}})

    assert engine.market_restock(ProductionConfig(home_location_id=HOME)) == []


def test_market_restock_reserves_from_smallest_stack_and_hauls_from_largest(monkeypatch):
    _stub_market_restock(monkeypatch, [(1, "Sabre", 3.0, 20.0, None)], {1: {1001: 4.0, 1002: 10.0}})

    rows = engine.market_restock(ProductionConfig(home_location_id=HOME))

    assert {r.from_location_id: r.quantity for r in rows} == {1001: 1.0, 1002: 10.0}


def test_market_restock_only_picks_up_at_category_and_former_stations(monkeypatch):
    # 1001 active, 1003 a former Ships station; 5555 (stray NPC station) and
    # manual stock without a location are never pickups.
    _stub_market_restock(monkeypatch, [(1, "Sabre", 0.0, 100.0, None)],
                         {1: {1001: 10.0, 1003: 4.0, 5555: 50.0}}, manual={1: {0: 5.0, HOME: 1.0}},
                         category_locations={"Ships": 1001}, location_options={"Ships": [1001, 1003, HOME]})

    rows = engine.market_restock(ProductionConfig(home_location_id=HOME))

    assert [(r.from_location_id, r.quantity) for r in rows] == [(1001, 10.0), (1003, 4.0)]
    assert rows[0].home_unlisted == 1.0


def test_market_restock_backup_reserved_from_non_pickup_stock_first(monkeypatch):
    _stub_market_restock(monkeypatch, [(1, "Sabre", 8.0, 100.0, None)],
                         {1: {1001: 10.0, 5555: 6.0}}, manual={1: {0: 1.0}})

    rows = engine.market_restock(ProductionConfig(home_location_id=HOME))

    assert [(r.from_location_id, r.quantity) for r in rows] == [(1001, 9.0)]  # 8 backup: 1 + 6 + 1 from 1001


def test_market_restock_keeps_units_of_integrated_orders(monkeypatch):
    # SPECIAL_ORDERS_INTEGRATION_PLAN.md D11: 20 Sabres at 1001, 6 ordered
    # by two integrated orders and 4 backup -> only 10 are left to haul.
    _stub_market_restock(monkeypatch, [(1, "Sabre", 4.0, 100.0, None)], {1: {1001: 20.0}},
                         integrated_orders=[("o1", None, 1, "Sabre", 2.0), ("o2", None, 1, "Sabre", 4.0),
                                            ("o2", None, 2, "Other", 50.0)])

    rows = engine.market_restock(ProductionConfig(home_location_id=HOME))

    assert [(r.from_location_id, r.quantity) for r in rows] == [(1001, 10.0)]


def test_market_restock_empty_without_category_stations(monkeypatch):
    _stub_market_restock(monkeypatch, [(1, "Sabre", 0.0, 10.0, None)], {1: {1001: 20.0}},
                         category_locations={"Ships": HOME})

    assert engine.market_restock(ProductionConfig(home_location_id=HOME)) == []


def test_market_restock_skips_targets_without_home_target_or_shortfall(monkeypatch):
    _stub_market_restock(monkeypatch, [
        (1, "BackupOnly", 5.0, None, None),
        (2, "JitaOnly", 0.0, 0.0, 10.0),
        (3, "Covered", 0.0, 5.0, None),
        (4, "NobodyHasIt", 0.0, 5.0, None),
    ], {1: {1001: 50.0}, 2: {1001: 50.0}, 3: {1001: 50.0}}, manual_listed={3: 5.0})
    assert engine.market_restock(ProductionConfig(home_location_id=HOME)) == []


def test_market_restock_elsewhere_honours_stock_hangar_flags(monkeypatch):
    _stub_market_restock(monkeypatch, [(1, "Sabre", 0.0, 10.0, None)],
                         esi={1: {HOME: 1.0, 1001: 20.0}}, esi_filtered={1: {HOME: 0.0, 1001: 4.0}})

    rows = engine.market_restock(ProductionConfig(home_location_id=HOME, stock_hangar_flags=("CorpSAG2",)))

    assert [r.quantity for r in rows] == [4.0]
    assert rows[0].home_unlisted == 1.0  # C-J counts every hangar


def test_market_restock_empty_without_home_location(monkeypatch):
    monkeypatch.setattr(storage, "load_stock_targets", lambda: pytest.fail("must not read targets"))
    assert engine.market_restock(ProductionConfig(home_location_id=None)) == []


def test_rounded_security_survives_float4_storage():
    """sde_solar_systems.security is REAL (float4): a true-sec of 0.45 comes
    back as 0.449999988 and must still count as high-sec (0.5)."""
    import struct
    from eve_trader.production.constants import _rounded_security, rig_security_multiplier
    stored = struct.unpack("f", struct.pack("f", 0.45))[0]
    assert stored < 0.45
    assert _rounded_security(stored) == 0.5
    assert rig_security_multiplier(stored) == 1.0


# ------------------------------------ stocked relics of other grades
def _install_relic_grades(monkeypatch, stock, grades):
    """Loki-like item 20 (blueprint 120) invented from relics 300 (Wrecked,
    the most profitable), 301 (Malfunctioning) and 302 (Intact).
    `grades`: {relic_id: (probability, output_runs, net_cost_per_run)}."""
    monkeypatch.setattr(storage, "get_type_category", lambda type_id: ANCIENT_RELIC_CATEGORY_ID)
    monkeypatch.setattr(engine, "classify_activity", lambda type_id: ("Tech II", (120, 1, 1.0)))
    monkeypatch.setattr(storage, "find_invention_recipe_candidates_by_product_type_id",
                        lambda bp_id: (302, 301, 300))
    monkeypatch.setattr(engine, "_current_stock", lambda type_id, *a, **k: stock.get(type_id, 0.0))
    monkeypatch.setattr(engine.invention, "reducible_material_cost", lambda *a, **k: 0.0)

    def compare(relic_id, *a, **k):
        probability, output_runs, net = grades[relic_id]
        result = _fake_invention_result(relic_id, decryptor="Process", probability=probability,
                                        output_runs=output_runs)
        result.net_cost_per_run = net
        return [result]
    monkeypatch.setattr(engine.invention, "compare_decryptors", compare)


def _relic_need(runs_needed, t1_target, probability=0.4, output_runs=10):
    from eve_trader.production.models import InventionNeedRow
    bpcs = math.ceil(runs_needed / output_runs)
    return InventionNeedRow(
        type_id=20, type_name="Loki", t1_blueprint_type_id=300, t1_blueprint_name="Wrecked",
        decryptor="Parity", probability=probability, output_runs=output_runs, runs_needed=runs_needed,
        bpcs_needed=bpcs, recommended_invention_runs=math.ceil(bpcs / probability),
        t2_bpc_owned=0, bpc_target_runs=runs_needed, t1_bpc_target_runs=t1_target)


def test_use_stocked_relics_invents_from_other_grades_in_stock_first(monkeypatch):
    # Need 40 T2 runs now, buffer 10 Wrecked attempts (10 x 0.4 x 10 = 40
    # expected runs). 2 Intact in stock (0.5 x 20 = 10 runs each) cover 20.
    _install_relic_grades(monkeypatch, {302: 2.0}, {302: (0.5, 20, 5.0), 301: (0.45, 10, 4.0)})
    rows = engine._use_stocked_relics([_relic_need(40, 10)], ProductionConfig(), {}, {}, {}, {})

    by_relic = {r.t1_blueprint_type_id: r for r in rows}
    assert set(by_relic) == {302, 300}
    intact = by_relic[302]
    assert intact.from_stock and intact.decryptor == "Process"
    assert intact.recommended_invention_runs == 2
    assert intact.t1_bpc_target_runs == 2  # never more than in stock: nothing to buy
    assert intact.runs_needed == 20
    wrecked = by_relic[300]
    assert not wrecked.from_stock
    assert wrecked.runs_needed == 20
    assert wrecked.recommended_invention_runs == 5  # 2 BPCs / 0.4
    assert wrecked.t1_bpc_target_runs == 5  # (40 - 20) / 4 expected runs per attempt


def test_use_stocked_relics_prefers_the_cheaper_stocked_grade_and_caps_at_demand(monkeypatch):
    _install_relic_grades(monkeypatch, {302: 50.0, 301: 50.0},
                          {302: (0.5, 20, 9.0), 301: (0.45, 10, 1.0)})
    rows = engine._use_stocked_relics([_relic_need(18, 5)], ProductionConfig(), {}, {}, {}, {})

    by_relic = {r.t1_blueprint_type_id: r for r in rows}
    # Malfunctioning (cheaper net cost) covers the whole 20-run buffer:
    # ceil(20 / 4.5) = 5 relics; Intact stays untouched.
    assert 302 not in by_relic
    assert by_relic[301].t1_bpc_target_runs == 5
    assert by_relic[301].recommended_invention_runs == 4  # ceil(18 / 4.5)
    assert by_relic[300].t1_bpc_target_runs == 0
    assert by_relic[300].recommended_invention_runs == 0


def test_use_stocked_relics_leaves_stock_claimed_by_a_best_grade_row(monkeypatch):
    # Item 20 picks Wrecked (300), but another row's best grade is Intact
    # (302) and claims all 3 Intact in stock - item 20 must not take them.
    from dataclasses import replace
    _install_relic_grades(monkeypatch, {302: 3.0}, {302: (0.5, 20, 5.0), 301: (0.45, 10, 4.0)})
    other = replace(_relic_need(10, 3), type_id=21, t1_blueprint_type_id=302)
    rows = engine._use_stocked_relics([_relic_need(40, 10), other], ProductionConfig(), {}, {}, {}, {})

    assert not any(r.from_stock for r in rows)
    assert len(rows) == 2


def test_use_stocked_relics_covers_every_row_now_before_any_buffer(monkeypatch):
    # 6 Malfunctioning (301, 4.5 runs each) in stock. Item 21 comes first in
    # the list, is well stocked and only wants a buffer; item 20 needs 18 runs
    # now. Item 20's current runs get the stock first: ceil(18 / 4.5) = 4,
    # the remaining 2 go to item 21's buffer.
    from dataclasses import replace
    _install_relic_grades(monkeypatch, {301: 6.0}, {301: (0.45, 10, 1.0)})
    buffered = replace(_relic_need(0, 20), type_id=21, stockpile_pct=90.0)
    urgent = replace(_relic_need(18, 4), stockpile_pct=0.0)
    rows = engine._use_stocked_relics([buffered, urgent], ProductionConfig(), {}, {}, {}, {})

    stocked = {r.type_id: r for r in rows if r.from_stock}
    assert stocked[20].recommended_invention_runs == 4
    assert stocked[20].t1_bpc_target_runs == 4
    assert stocked[21].recommended_invention_runs == 0
    assert stocked[21].t1_bpc_target_runs == 2
    wrecked_20 = next(r for r in rows if r.type_id == 20 and not r.from_stock)
    assert wrecked_20.recommended_invention_runs == 0


def test_use_stocked_relics_keeps_rows_unchanged_without_relics(monkeypatch):
    from eve_trader.production.models import InventionNeedRow
    monkeypatch.setattr(storage, "get_type_category", lambda type_id: 9)
    need = InventionNeedRow(type_id=10, type_name="T2", t1_blueprint_type_id=200, t1_blueprint_name="T1",
                            decryptor="None", probability=0.5, output_runs=10, runs_needed=10, bpcs_needed=1,
                            recommended_invention_runs=2, t2_bpc_owned=0)
    assert engine._use_stocked_relics([need], ProductionConfig(), {}, {}, {}, {}) == [need]


def test_planner_unit_values_takes_the_cheaper_of_buy_and_build(monkeypatch):
    """Realized profit's valuation (plan D5/D8) is the planner's own
    best-of-buy-or-build, labelled with where the value came from."""
    from types import SimpleNamespace

    from eve_trader.production import engine as eng

    ctx = SimpleNamespace(home={}, jita={}, selected_decryptors={}, cost_indices={}, adjusted_prices={})
    monkeypatch.setattr(eng, "_PlanContext", lambda cfg, extra_type_ids=(): ctx)
    unit = {34: 4.0, 35: 9.0, 36: 50.0, 37: None}
    monkeypatch.setattr(eng, "_unit_cost", lambda tid, *a, **k: unit[tid])
    monkeypatch.setattr(eng, "_haul_volume", lambda tid, cfg: 0.01)
    buy = {34: 4.0, 35: 9.0, 36: 80.0, 37: None}
    where = {34: "C-J", 35: "Jita", 36: "Jita", 37: None}
    monkeypatch.setattr(eng.pricing, "buy_price", lambda tid, *a, **k: buy[tid])
    monkeypatch.setattr(eng.pricing, "buy_source", lambda tid, *a, **k: where[tid])
    values = eng.planner_unit_values.__wrapped__([34, 35, 36, 37])
    assert values == {34: (4.0, "buy_home"), 35: (9.0, "buy_hub"), 36: (50.0, "build")}



def test_logistics_actions_take_exactly_one_job_source():
    from eve_trader.production import actions as production_actions
    with pytest.raises(production_actions.ActionError):
        production_actions.do_get_logistics_status()
    with pytest.raises(production_actions.ActionError):
        production_actions.do_get_distribution_recommendations(build_list=[], asset_jobs=[])


def _plan_context_with_adjusted_prices(monkeypatch, adjusted):
    from eve_trader import esi_client as esi_client_module
    from eve_trader.production import pricing as pricing_module

    monkeypatch.setattr(storage, "load_stock_targets", lambda: [(100, "Widget", 0, 1, 0)])
    monkeypatch.setattr(storage, "load_manual_stock", lambda: {})
    monkeypatch.setattr(storage, "load_manual_build_buy", lambda: {})
    monkeypatch.setattr(storage, "load_selected_decryptors", lambda: {})
    monkeypatch.setattr(storage, "load_category_system_ids", lambda: {})
    monkeypatch.setattr(storage, "load_category_cost_index_overrides", lambda: {})
    monkeypatch.setattr(storage, "load_manual_blueprint_me_te_overrides", lambda: [])
    monkeypatch.setattr(storage, "get_blueprint_for_product",
                        lambda tid: (900, 1, 1.0) if tid == 100 else None)
    monkeypatch.setattr(storage, "get_blueprint_materials",
                        lambda bp, act: [(34, 10.0), (35, 5.0), (36, 1.0)])
    monkeypatch.setattr(engine, "_structural_material_closure", lambda ids: [100, 34, 35, 36])
    monkeypatch.setattr(engine, "_prefetch_planner_reads", lambda ids, cfg: None)
    monkeypatch.setattr(pricing_module, "home_prices", lambda cfg, type_ids: {})
    monkeypatch.setattr(pricing_module, "jita_prices", lambda type_ids, *a, **k: {})
    monkeypatch.setattr(esi_client_module.ESIClient, "__init__", lambda self: None)
    monkeypatch.setattr(esi_client_module.ESIClient, "get_adjusted_prices", lambda self: adjusted)
    return engine._PlanContext(ProductionConfig(component_system_id=None, manufacturing_system_id=None))


def test_plan_context_lists_recipe_materials_without_an_adjusted_price(monkeypatch):
    adjusted = {34: 5.0, 35: 7.0, 100: 1000.0}
    ctx = _plan_context_with_adjusted_prices(monkeypatch, adjusted)
    assert ctx.adjusted_prices_missing == [36]
    assert engine._reliability_fields(ctx)["adjusted_prices_missing"] == [36]
    # Informational only: nothing about the reliability verdict or the prices moves.
    assert ctx.job_costs_reliable
    assert ctx.adjusted_prices == adjusted


def test_plan_context_missing_list_is_empty_when_adjusted_prices_are_unavailable(monkeypatch):
    from eve_trader import esi_client as esi_client_module

    def boom(self):
        raise esi_client_module.ESIError("down")

    ctx = _plan_context_with_adjusted_prices(monkeypatch, {})
    assert ctx.adjusted_prices_missing == [34, 35, 36]   # available but empty list
    monkeypatch.setattr(esi_client_module.ESIClient, "get_adjusted_prices", boom)
    ctx = engine._PlanContext(ProductionConfig(component_system_id=None, manufacturing_system_id=None))
    assert ctx.adjusted_prices_available is False
    assert ctx.adjusted_prices_missing == []
