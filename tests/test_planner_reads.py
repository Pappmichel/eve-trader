"""Per-run planner_reads memo: query count independent of type count, a
mutation between runs is visible, nested/tenant/thread behaviour, and the
stock filters still apply inside the scope."""
from __future__ import annotations

import contextvars
import threading

import pytest

from eve_trader import storage
from eve_trader.production import engine
from eve_trader.production.config import ProductionConfig

from . import pg_helpers
from .pg_helpers import tenant  # noqa: F401

psycopg = pytest.importorskip("psycopg")

pytestmark = pg_helpers.postgres_required()

MIN_A, MIN_B = 96001, 96002
BASE = 96100
LOCATION = 60003760
CHAR_ID = 42


def _type(type_id, name, published=1):
    return (type_id, 18, name, 1.0, published, None, 0, None, 1)


def _empty_sde(**kwargs):
    base = dict(types=[], groups=[], market_groups=[], blueprint_time=[],
                blueprint_materials=[], blueprint_products=[])
    base.update(kwargs)
    storage.replace_sde_data(**base)


def _seed_products(n: int) -> list[int]:
    types = [_type(MIN_A, "Mineral A"), _type(MIN_B, "Mineral B")]
    materials, products, times = [], [], []
    finished = []
    for i in range(n):
        prod = BASE + i * 10
        bp = BASE + i * 10 + 2
        finished.append(prod)
        types += [_type(prod, f"Product {i}"), _type(bp, f"Product {i} Blueprint")]
        materials += [(bp, 1, MIN_A, 5), (bp, 1, MIN_B, 3)]
        products += [(bp, 1, prod, 1.0)]
        times += [(bp, 1, 600.0)]
    _empty_sde(types=types, blueprint_materials=materials,
               blueprint_products=products, blueprint_time=times)
    return finished


@pytest.fixture(autouse=True)
def _clean(tenant, monkeypatch):
    _empty_sde()
    # Unfiltered owners so asset rows seeded without owner_character_id still
    # count (same convention as other engine stock tests).
    monkeypatch.setattr(engine, "shared_production_owner_ids",
                        lambda kind: (None, None))
    yield
    _empty_sde()
    engine.invalidate_excluded_locations_cache()
    engine.invalidate_asset_lag_cache(all_tenants=True)
    engine.invalidate_shared_production_owner_ids_cache(all_tenants=True)


@pytest.fixture
def query_counter(monkeypatch):
    counter = {"n": 0}
    real = storage.translate_placeholders

    def counting(sql):
        counter["n"] += 1
        return real(sql)

    monkeypatch.setattr(storage, "translate_placeholders", counting)
    return counter


@pytest.fixture
def cfg():
    return ProductionConfig(home_location_id=LOCATION)


def _touch_reads(products, cfg, query_counter):
    before = query_counter["n"]
    with engine.planner_reads():
        engine._prefetch_planner_reads(
            engine._structural_material_closure(products), cfg)
        manual = storage.load_manual_stock()
        for tid in list(products) + [MIN_A, MIN_B]:
            bp = storage.get_blueprint_for_product(tid)
            engine._current_stock(tid, manual, cfg, bp)
            if bp is not None:
                engine._owned_bpo_best_me_te(bp[0])
            engine._haul_volume(tid, cfg)
            engine._manual_bpc_cost_per_run(tid)
            engine._esi_incoming_industry_qty(tid)
            engine._manual_incoming_qty(tid)
    return query_counter["n"] - before


def test_planner_reads_query_count_independent_of_type_count(tenant, cfg, query_counter):
    small_products = _seed_products(5)
    storage.replace_assets("character_assets", [
        (i + 1, tid, LOCATION, "Hangar", 10, 0, "Alice", False)
        for i, tid in enumerate(small_products + [MIN_A, MIN_B])
    ])
    small = _touch_reads(small_products, cfg, query_counter)

    large_products = _seed_products(50)
    storage.replace_assets("character_assets", [
        (i + 1, tid, LOCATION, "Hangar", 10, 0, "Alice", False)
        for i, tid in enumerate(large_products + [MIN_A, MIN_B])
    ])
    large = _touch_reads(large_products, cfg, query_counter)

    assert large < small * 3, f"small={small} large={large}"


def test_second_run_sees_manual_stock_change(tenant, cfg):
    products = _seed_products(1)
    tid = products[0]
    storage.replace_assets("character_assets", [
        (1, tid, LOCATION, "Hangar", 0, 0, "Alice", False),
    ])
    with engine.planner_reads():
        engine._prefetch_planner_reads([tid], cfg)
        first = engine._stock_on_hand(tid, {}, cfg)
    storage.upsert_manual_stock(tid, 42.0, LOCATION)
    with engine.planner_reads():
        engine._prefetch_planner_reads([tid], cfg)
        second = engine._stock_on_hand(tid, storage.load_manual_stock(), cfg)
    assert first == 0.0
    assert second == 42.0


def test_fitted_items_excluded_inside_planner_reads(tenant, cfg):
    """Fitted rows (HiSlot0) are assembled_or_fitted; Hangar rows still count.
    Same figure with and without planner_reads."""
    products = _seed_products(1)
    tid = products[0]
    storage.replace_assets("character_assets", [
        (1, tid, LOCATION, "HiSlot0", 7, 0, "Alice", True),   # fitted - excluded
        (2, tid, LOCATION, "Hangar", 3, 0, "Alice", False),
    ])
    with engine.planner_reads():
        engine._prefetch_planner_reads([tid], cfg)
        inside = engine._stock_on_hand(tid, {}, cfg)
    outside = engine._stock_on_hand(tid, {}, cfg)
    assert inside == outside == 3.0


def test_nested_planner_reads_reuses_outer(tenant, cfg):
    products = _seed_products(1)
    tid = products[0]
    with engine.planner_reads() as outer:
        engine._prefetch_planner_reads([tid], cfg)
        with engine.planner_reads() as inner:
            assert inner is outer
            engine._stock_on_hand(tid, {}, cfg)
        assert any(tid in bag for bag in outer.esi_stock_all.values())


def test_worker_thread_does_not_see_parent_scope(tenant, cfg):
    products = _seed_products(1)
    tid = products[0]
    seen = {}

    def worker():
        seen["scope"] = engine._active_planner_reads()

    with engine.planner_reads():
        engine._prefetch_planner_reads([tid], cfg)
        t = threading.Thread(target=worker)
        t.start()
        t.join()
    assert seen["scope"] is None


def test_copied_context_sees_parent_scope(tenant, cfg):
    products = _seed_products(1)
    tid = products[0]
    seen = {}

    def worker():
        seen["scope"] = engine._active_planner_reads()

    with engine.planner_reads() as scope:
        engine._prefetch_planner_reads([tid], cfg)
        ctx = contextvars.copy_context()
        t = threading.Thread(target=lambda: ctx.run(worker))
        t.start()
        t.join()
        assert seen["scope"] is scope


def test_tenant_switch_bypasses_scope(tenant, cfg):
    products = _seed_products(1)
    tid = products[0]
    other = storage.create_tenant("other-planner-reads")
    with engine.planner_reads() as scope:
        engine._prefetch_planner_reads([tid], cfg)
        assert engine._active_planner_reads() is scope
        with storage.tenant_context(other):
            assert engine._active_planner_reads() is None
        assert engine._active_planner_reads() is scope


def test_prefetch_type_categories_one_query(tenant, query_counter):
    products = _seed_products(20)
    before = query_counter["n"]
    cats = storage.prefetch_type_categories(products)
    mid = query_counter["n"]
    storage.prefetch_type_categories(products)
    after = query_counter["n"]
    assert mid - before == 1
    assert after == mid
    assert all(tid in cats for tid in products)
    before2 = query_counter["n"]
    for tid in products:
        storage.get_type_category(tid)
    assert query_counter["n"] == before2


# -- bulk totals: same figures as the single-id readers, flat query count ----

OTHER_LOCATION = 60008494
REGION = 10000002


def _seed_totals(products, other_owner=77):
    for owner, name, base in ((CHAR_ID, "Alice", 10), (other_owner, "Mallory", 1000)):
        storage.replace_assets("character_assets", [
            row for i, tid in enumerate(products) for row in (
                (base * 100 + 2 * i, tid, LOCATION, "Hangar", base + i, 0, name, False),
                (base * 100 + 2 * i + 1, tid, OTHER_LOCATION, "Hangar", 3, 0, name, False))
        ], owner_character_id=owner, owner_name=name)
    for i, tid in enumerate(products):
        storage.upsert_manual_stock(tid, 5.0 + i, LOCATION)
        storage.upsert_manual_stock(tid, 2.0, 0)
        if i % 2:
            storage.upsert_manual_listed_stock(tid, "home", 4.0 + i)
            storage.upsert_manual_listed_stock(tid, "jita", 7.0)


def _all_figures(products, cfg):
    copies = [t + 2 for t in products]
    return {tid: (
        engine._stock_at_location(tid, LOCATION, allowed_flags=("Hangar",), exclude_intake_at_location_id=LOCATION),
        engine._stock_at_location(tid, LOCATION),
        engine._stock_at_location(tid, OTHER_LOCATION),
        engine._stock_on_hand_at(tid, LOCATION, cfg),
        engine._manual_listed_qty(tid, "home"), engine._manual_listed_qty(tid, "jita"),
        engine._sell_order_qty_at_location(tid, LOCATION), engine._sell_order_qty_in_region(tid, REGION),
        engine._available_blueprint_copies(bp, None),
    ) for tid, bp in zip(products, copies)}


@pytest.fixture
def _only_alice(monkeypatch):
    monkeypatch.setattr(engine, "shared_production_owner_ids", lambda kind: ([CHAR_ID], []))


def test_bulk_totals_equal_the_single_id_readers(tenant, cfg, _only_alice):
    products = _seed_products(4)
    _seed_totals(products)
    with storage.connect() as conn:
        for i, tid in enumerate(products[1:]):
            for order, owner in ((100 + i, CHAR_ID), (200 + i, 77)):
                conn.execute(
                    "INSERT INTO character_sell_orders (order_id, type_id, location_id, region_id, volume_remain, "
                    "owner_character_id) VALUES (?,?,?,?,?,?)", (order, tid, LOCATION, REGION, 6 + i, owner))
            conn.execute(
                "INSERT INTO character_blueprints (item_id, type_id, location_id, resolved_location_id, quantity, "
                "material_efficiency, time_efficiency, runs, owner_character_id) VALUES (?,?,?,?,?,?,?,?,?)",
                (300 + i, tid + 2, LOCATION, LOCATION, -2, 0, 0, 9 + i, CHAR_ID))
    single = _all_figures(products, cfg)
    with engine.planner_reads():
        engine._prefetch_planner_reads(products, cfg)
        bulk = _all_figures(products, cfg)
    assert bulk == single
    assert any(row[6] for row in single.values()) and any(row[8] for row in single.values())


def test_bulk_totals_query_count_does_not_grow(tenant, cfg, query_counter, _only_alice):
    def count(n):
        products = _seed_products(n)
        _seed_totals(products)
        with engine.planner_reads():
            engine._prefetch_planner_reads(products, cfg)
            _all_figures(products[:1], cfg)
            before = query_counter["n"]
            _all_figures(products, cfg)
            return query_counter["n"] - before

    assert count(3) == count(30)


def test_market_status_and_shortfall_query_count_does_not_grow(tenant, cfg, query_counter, monkeypatch):
    def count(fn, n):
        products = _seed_products(n)
        targets = [(t, f"T{t}", 5.0, 20.0, 20.0) for t in products]
        monkeypatch.setattr(engine.dynamic_targets, "effective_stock_targets", lambda _cfg, *a, **k: targets)
        fn(cfg)  # SDE rows of the new products
        before = query_counter["n"]
        assert len(fn(cfg)) == n
        return query_counter["n"] - before

    for fn in (engine.market_status, engine.market_listing_shortfall_by_type):
        assert count(fn, 25) <= count(fn, 3) + 2


def test_invention_successes_by_type_equal_the_single_reader(tenant):
    with storage.connect() as conn:
        for job, product, runs, prob, status in ((1, 501, 10, 0.4, "active"), (2, 501, 5, None, "ready"),
                                                 (3, 502, 7, None, "paused"), (4, 502, 9, 0.5, "delivered")):
            conn.execute(
                "INSERT INTO character_industry_jobs (job_id, product_type_id, activity_id, runs, probability, status, "
                "owner_character_id) VALUES (?,?,8,?,?,?,?)", (job, product, runs, prob, status, CHAR_ID))
    by_type = storage.esi_expected_invention_successes_by_type(owner_character_ids=[CHAR_ID], owner_corporation_ids=[])
    for product in (501, 502, 503):
        known, unknown = by_type.get(product, (0.0, 0.0))
        assert known + unknown * 0.34 == pytest.approx(storage.esi_expected_invention_successes(
            product, 0.34, owner_character_ids=[CHAR_ID], owner_corporation_ids=[]))
