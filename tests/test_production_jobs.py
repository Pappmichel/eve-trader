"""Tests for production/jobs.py's list_current_jobs - specifically
output_value pricing (same C-J-sell-falling-back-to-Jita convention as
engine.stock_value, see tests/test_stock_value.py for that precedent).
"""
import pytest

from eve_trader import storage
from eve_trader.esi_client import ESIClient, ESIError
from eve_trader.goonmetrics_client import CurrentPrice, GoonmetricsClient
from eve_trader.production import jobs
from eve_trader.production.config import ProductionConfig


def _job(job_id, activity_id, blueprint_type_id, product_type_id, type_name, runs, status="active"):
    return (job_id, activity_id, blueprint_type_id, product_type_id, type_name, runs,
            None, status, "2026-01-02T00:00:00Z", "2026-01-01T00:00:00Z", "Some Character")


@pytest.fixture(autouse=True)
def _stub_shared_job_owner_ids(monkeypatch):
    # Known gap 3 (docs/ESI_ACCESS_PLAN.md): jobs.py resolves sharing via
    # _shared_job_owner_ids (storage.connect(), real Postgres) before
    # calling storage.list_industry_jobs - both tests below monkeypatch
    # that directly and have no tenant/Postgres context, so stub the
    # resolver to (None, None) ("unfiltered", storage.list_industry_jobs'
    # own default) rather than touch storage.connect().
    monkeypatch.setattr(jobs, "_shared_job_owner_ids", lambda: (None, None))


@pytest.fixture(autouse=True)
def _no_manual_jobs_by_default(monkeypatch):
    # docs/MANUAL_TRACKING_PLAN.md phase 6: list_current_jobs now also
    # appends storage.load_manual_industry_jobs() - default to none, same
    # no-real-Postgres reasoning as the fixture above.
    monkeypatch.setattr(storage, "load_manual_industry_jobs", lambda: [])


def test_output_value_prices_at_home_sell_falling_back_to_jita(monkeypatch):
    cfg = ProductionConfig(home_market="TestMarket")
    monkeypatch.setattr(storage, "list_industry_jobs", lambda **kwargs: [
        _job(1, 1, 101, 10, "Has Home Price", runs=2),
        _job(2, 1, 102, 20, "Jita Only", runs=3),
        _job(3, 1, 103, 30, "No Price Anywhere", runs=1),
    ])
    monkeypatch.setattr(storage, "get_product_quantity", lambda bp, act, prod: 5.0)

    # cfg.home_location_id is unset, so pricing.home_prices already skips
    # ESI entirely - only Jita's ESI-first attempt needs to be forced to
    # fail here so it falls through to the Goonmetrics mock below, matching
    # this test's pre-ESI-first pricing scenario.
    def _fail(self, region_id, type_ids):
        raise ESIError("no ESI in this test")
    monkeypatch.setattr(ESIClient, "region_order_stats_bulk", _fail)

    def fake_current_prices(self, market):
        if market == cfg.home_market:
            return [CurrentPrice(type_id=10, updated="", buy=0.0, sell=100.0)]
        return [CurrentPrice(type_id=20, updated="", buy=0.0, sell=50.0)]
    monkeypatch.setattr(GoonmetricsClient, "current_prices", fake_current_prices)

    rows = jobs.list_current_jobs(cfg)
    by_id = {r.job_id: r for r in rows}

    # job 1: quantity = 2*5=10, priced at home (100) -> 1000
    assert by_id[1].quantity == 10.0
    assert by_id[1].output_value == 1000.0
    # job 2: quantity = 3*5=15, no home quote -> falls back to Jita (50) -> 750
    assert by_id[2].quantity == 15.0
    assert by_id[2].output_value == 750.0
    # job 3: quantity = 1*5=5, no quote anywhere -> unpriced
    assert by_id[3].quantity == 5.0
    assert by_id[3].output_value is None


def test_output_value_is_none_for_jobs_without_a_product(monkeypatch):
    # Research/copying jobs have no product_type_id, hence no quantity -
    # output_value must stay None rather than pricing a nonexistent quantity.
    cfg = ProductionConfig(home_market="TestMarket")
    monkeypatch.setattr(storage, "list_industry_jobs", lambda **kwargs: [
        (1, 5, 101, None, None, 1, None, "active", "2026-01-02T00:00:00Z", "2026-01-01T00:00:00Z", "Some Character"),
    ])
    monkeypatch.setattr(storage, "get_product_quantity", lambda bp, act, prod: 5.0)
    monkeypatch.setattr(GoonmetricsClient, "current_prices", lambda self, market: [])

    rows = jobs.list_current_jobs(cfg)

    assert rows[0].quantity is None
    assert rows[0].output_value is None


def test_manual_jobs_are_appended_with_source_and_status(monkeypatch):
    # docs/MANUAL_TRACKING_PLAN.md phase 6.
    from datetime import datetime, timedelta, timezone

    cfg = ProductionConfig(home_market="TestMarket")
    monkeypatch.setattr(storage, "list_industry_jobs", lambda **kwargs: [])
    past = datetime.now(timezone.utc) - timedelta(hours=1)
    future = datetime.now(timezone.utc) + timedelta(hours=1)
    monkeypatch.setattr(storage, "load_manual_industry_jobs", lambda: [
        (1, 10, "Ready Item", 1, 50.0, 10, 1000000000001, past),
        (2, 20, "Active Item", 1, 30.0, None, 1000000000001, future),
        (3, 30, "No Ready At", 1, 5.0, None, 1000000000001, None),
    ])
    monkeypatch.setattr(GoonmetricsClient, "current_prices", lambda self, market: [])

    def _fail(self, region_id, type_ids):
        raise ESIError("no ESI in this test")
    monkeypatch.setattr(ESIClient, "region_order_stats_bulk", _fail)

    rows = jobs.list_current_jobs(cfg)
    by_id = {r.job_id: r for r in rows}

    assert by_id[1].source == "manual"
    assert by_id[1].manual_id == 1
    assert by_id[1].status == "ready"
    assert by_id[1].runs == 10
    assert by_id[1].quantity == 50.0

    assert by_id[2].status == "active"
    assert by_id[2].runs == 0  # runs was None (entered as raw quantity)

    assert by_id[3].status == "active"
    assert by_id[3].remaining_seconds is None


def test_best_hub_mode_values_output_at_the_jita_reference(monkeypatch):
    # #222: in best-hub mode jita_prices returns buy quotes from the cheapest
    # hub; output valuation must still use the Jita reference.
    from eve_trader.production import pricing

    cfg = ProductionConfig()
    monkeypatch.setattr(storage, "list_industry_jobs", lambda **kwargs: [_job(1, 1, 101, 10, "X", runs=1)])
    monkeypatch.setattr(storage, "get_product_quantity", lambda bp, act, prod: 2.0)
    monkeypatch.setattr(pricing, "home_prices", lambda cfg, ids: {})
    ref = CurrentPrice(type_id=10, updated="", buy=0.0, sell=100.0)
    monkeypatch.setattr(pricing, "jita_prices", lambda ids, *a, **k: {
        10: pricing.HubQuote(type_id=10, updated="", buy=0.0, sell=80.0,
                             hub_region_id=10000043, freight_per_m3=1.0, ref=ref)})

    rows = jobs.list_current_jobs(cfg)

    assert rows[0].output_value == 200.0


def test_output_value_does_not_read_the_order_book(monkeypatch):
    from eve_trader.production import pricing
    monkeypatch.setattr(storage, "list_industry_jobs", lambda **kwargs: [_job(1, 1, 101, 10, "X", runs=1)])
    monkeypatch.setattr(storage, "get_product_quantity", lambda bp, act, prod: 2.0)
    monkeypatch.setattr(pricing, "home_prices", lambda cfg, ids: pytest.fail("book read"))
    monkeypatch.setattr(pricing, "jita_prices", lambda ids, *a, **k: {})
    monkeypatch.setattr(GoonmetricsClient, "current_prices", lambda self, market: [
        CurrentPrice(type_id=10, updated="", buy=0.0, sell=7.0)])
    assert jobs.list_current_jobs(ProductionConfig(home_location_id=1, home_market="home"))[0].output_value == 14.0
