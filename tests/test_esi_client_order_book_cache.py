"""GitHub issue #103: region_order_stats/structure_orders_raw are cached
class-wide for a short TTL. Region books are keyed by (region_id, type_id);
structure books are keyed by (structure_id, auth_role) — the ESI principal,
not tenant_id (F-02).
"""
import pytest

from eve_trader.esi_client import ESIClient, OrderStats


@pytest.fixture(autouse=True)
def _reset_order_book_caches():
    # Class-wide, not per-instance (see esi_client.py's _ORDER_BOOK_CACHE_TTL
    # comment) - a test that populates it would otherwise leak into whichever
    # test runs next, in this file or another.
    ESIClient.clear_order_book_caches()
    yield
    ESIClient.clear_order_book_caches()


def _fake_get_all_pages(monkeypatch, responses):
    """responses: {path: return_value} - counts calls per path."""
    calls: dict[str, int] = {}

    def _get_all_pages(self, path, params=None, auth_role=None, max_workers=5):
        calls[path] = calls.get(path, 0) + 1
        return responses[path]
    monkeypatch.setattr(ESIClient, "_get_all_pages", _get_all_pages)
    return calls


def test_region_order_stats_caches_across_fresh_client_instances(monkeypatch):
    calls = _fake_get_all_pages(monkeypatch, {
        "/markets/10000002/orders/": [
            {"is_buy_order": False, "price": 5.5, "volume_remain": 1000},
        ],
    })

    first = ESIClient().region_order_stats(10000002, 34)
    second = ESIClient().region_order_stats(10000002, 34)

    assert calls["/markets/10000002/orders/"] == 1
    assert first == second


def test_region_order_stats_cache_is_keyed_by_region_and_type_id(monkeypatch):
    calls = _fake_get_all_pages(monkeypatch, {
        "/markets/10000002/orders/": [{"is_buy_order": False, "price": 5.5, "volume_remain": 1000}],
        "/markets/10000043/orders/": [{"is_buy_order": False, "price": 9.0, "volume_remain": 500}],
    })

    ESIClient().region_order_stats(10000002, 34)
    ESIClient().region_order_stats(10000043, 34)  # different region
    ESIClient().region_order_stats(10000002, 35)  # different type_id, same region

    assert calls["/markets/10000002/orders/"] == 2
    assert calls["/markets/10000043/orders/"] == 1


def test_region_order_stats_refetches_after_clear_order_book_caches(monkeypatch):
    calls = _fake_get_all_pages(monkeypatch, {
        "/markets/10000002/orders/": [{"is_buy_order": False, "price": 5.5, "volume_remain": 1000}],
    })

    ESIClient().region_order_stats(10000002, 34)
    ESIClient.clear_order_book_caches()
    ESIClient().region_order_stats(10000002, 34)

    assert calls["/markets/10000002/orders/"] == 2


def test_structure_orders_raw_caches_across_fresh_client_instances(monkeypatch):
    calls = _fake_get_all_pages(monkeypatch, {
        "/markets/structures/1234567890/": [{"type_id": 34, "is_buy_order": False, "price": 5.5, "volume_remain": 1000}],
    })

    first = ESIClient().structure_orders_raw(1234567890, "seller")
    second = ESIClient().structure_orders_raw(1234567890, "seller")

    assert calls["/markets/structures/1234567890/"] == 1
    assert first == second


def test_structure_orders_raw_returns_an_independent_copy_each_call(monkeypatch):
    """A caller mutating its own returned list (e.g. filtering in place) must
    never corrupt the shared cached value for the next caller."""
    _fake_get_all_pages(monkeypatch, {
        "/markets/structures/1234567890/": [{"type_id": 34, "is_buy_order": False, "price": 5.5, "volume_remain": 1000}],
    })

    first = ESIClient().structure_orders_raw(1234567890, "seller")
    first.clear()
    second = ESIClient().structure_orders_raw(1234567890, "seller")

    assert len(second) == 1


def test_structure_order_stats_bulk_downloads_the_book_once_across_calls(monkeypatch):
    """The whole point of #103 for structures: structure_order_stats_bulk and
    check_undercut both call structure_orders_raw independently - back-to-back
    calls (same structure_id) must share one download, not two."""
    calls = _fake_get_all_pages(monkeypatch, {
        "/markets/structures/1234567890/": [
            {"type_id": 34, "is_buy_order": False, "price": 5.5, "volume_remain": 1000},
            {"type_id": 35, "is_buy_order": False, "price": 9.0, "volume_remain": 500},
        ],
    })

    client = ESIClient()
    first = client.structure_order_stats_bulk(1234567890, [34, 35], auth_role="seller")
    second = client.structure_order_stats_bulk(1234567890, [34, 35], auth_role="seller")

    assert calls["/markets/structures/1234567890/"] == 1
    assert first[34] == second[34] == OrderStats(sell_percentile=5.5, sell_volume=1000, buy_percentile=None, buy_volume=0.0)


def test_structure_orders_raw_does_not_reuse_cache_across_auth_roles(monkeypatch):
    """F-02: cache key is (structure_id, auth_role), not tenant_id.
    Two characters (same or different tenant) with different ESI principals
    must not share a book or a 403."""
    calls: dict[str, list[str]] = {}

    def _get_all_pages(self, path, params=None, auth_role=None, max_workers=5):
        calls.setdefault(path, []).append(auth_role)
        return [{"type_id": 34, "is_buy_order": False, "price": 5.5, "volume_remain": 1000, "auth": auth_role}]

    monkeypatch.setattr(ESIClient, "_get_all_pages", _get_all_pages)

    a = ESIClient().structure_orders_raw(1234567890, "seller:1")
    b = ESIClient().structure_orders_raw(1234567890, "seller:2")

    assert calls["/markets/structures/1234567890/"] == ["seller:1", "seller:2"]
    assert a[0]["auth"] == "seller:1"
    assert b[0]["auth"] == "seller:2"


def test_structure_orders_raw_same_principal_hits_cache_even_across_clients(monkeypatch):
    calls = _fake_get_all_pages(monkeypatch, {
        "/markets/structures/1234567890/": [{"type_id": 34, "is_buy_order": False, "price": 5.5, "volume_remain": 1000}],
    })
    ESIClient().structure_orders_raw(1234567890, "seller:1234567891")
    ESIClient().structure_orders_raw(1234567890, "seller:1234567891")
    assert calls["/markets/structures/1234567890/"] == 1


def test_unauthorized_principal_does_not_receive_another_principals_cached_book(monkeypatch):
    from eve_trader.esi_client import ESIError

    def _get_all_pages(self, path, params=None, auth_role=None, max_workers=5):
        if auth_role == "seller:1":
            return [{"type_id": 34, "price": 1}]
        raise ESIError("forbidden")

    monkeypatch.setattr(ESIClient, "_get_all_pages", _get_all_pages)
    cached = ESIClient().structure_orders_raw(99, "seller:1")
    assert cached[0]["type_id"] == 34
    with pytest.raises(ESIError):
        ESIClient().structure_orders_raw(99, "seller:2")


def test_structure_book_cache_expires(monkeypatch):
    calls = _fake_get_all_pages(monkeypatch, {
        "/markets/structures/1/": [{"type_id": 34}],
    })
    now = {"t": 1_000.0}
    monkeypatch.setattr("eve_trader.esi_client.time.time", lambda: now["t"])
    ESIClient().structure_orders_raw(1, "seller:1")
    now["t"] += 31  # TTL is 30s
    ESIClient().structure_orders_raw(1, "seller:1")
    assert calls["/markets/structures/1/"] == 2


def test_structure_book_cache_concurrent_same_principal_fetches_once(monkeypatch):
    import time as real_time
    from concurrent.futures import ThreadPoolExecutor

    calls = {"n": 0}

    def _get_all_pages(self, path, params=None, auth_role=None, max_workers=5):
        calls["n"] += 1
        real_time.sleep(0.02)
        return [{"type_id": 34}]

    monkeypatch.setattr(ESIClient, "_get_all_pages", _get_all_pages)

    def _one(_i):
        return ESIClient().structure_orders_raw(7, "seller:1")

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_one, range(8)))

    assert calls["n"] == 1
    assert all(r == [{"type_id": 34}] for r in results)


def test_structure_book_cache_concurrent_different_principals_do_not_share(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    def _get_all_pages(self, path, params=None, auth_role=None, max_workers=5):
        return [{"auth": auth_role}]

    monkeypatch.setattr(ESIClient, "_get_all_pages", _get_all_pages)

    def _one(role):
        return ESIClient().structure_orders_raw(7, role)[0]["auth"]

    with ThreadPoolExecutor(max_workers=8) as pool:
        roles = [f"seller:{i}" for i in range(8)]
        got = list(pool.map(_one, roles))

    assert got == roles


# ------------------------------------------- Expires-based lifetime (2026-12-21)
class _Resp:
    status_code = 200

    def __init__(self, rows, expires=None, pages=1):
        self._rows = rows
        self.headers = {"X-Pages": str(pages)}
        if expires is not None:
            self.headers["Expires"] = expires

    def json(self):
        return self._rows


def _http_date(ts: float) -> str:
    from email.utils import formatdate
    return formatdate(ts, usegmt=True)


def _serve(monkeypatch, clock, lifetime=300, pages=1):
    """Every read answers with order_id = running number of book reads and an
    Expires `lifetime` seconds ahead (page n: n seconds later)."""
    calls = {"n": 0}

    def _get_response(self, path, params=None, auth_role=None, retries=3):
        page = (params or {}).get("page", 1)
        if page == 1:
            calls["n"] += 1
        expires = None if lifetime is None else _http_date(clock["t"] + lifetime + page - 1)
        return _Resp([{"type_id": 34, "order_id": calls["n"]}], expires, pages)

    monkeypatch.setattr(ESIClient, "_get_response", _get_response)
    monkeypatch.setattr("eve_trader.esi_client.time.time", lambda: clock["t"])
    return calls


@pytest.mark.parametrize("read", [
    lambda: ESIClient().region_orders_raw(10000002, 34),
    lambda: ESIClient().structure_orders_raw(1, "seller:1", allow_stale=False),
], ids=["region", "structure"])
def test_book_is_kept_until_the_earliest_page_expires(monkeypatch, read):
    clock = {"t": 1_000_000.0}
    calls = _serve(monkeypatch, clock, lifetime=300, pages=3)
    read()
    clock["t"] += 299
    read()
    assert calls["n"] == 1
    clock["t"] += 2
    read()
    assert calls["n"] == 2


def test_far_away_expires_is_capped(monkeypatch):
    clock = {"t": 1_000_000.0}
    calls = _serve(monkeypatch, clock, lifetime=86_400)
    ESIClient().region_orders_raw(10000002, 34)
    clock["t"] += ESIClient._ORDER_BOOK_CACHE_MAX_TTL + 1
    ESIClient().region_orders_raw(10000002, 34)
    assert calls["n"] == 2


def _wait_for_refresh():
    import time as real_time
    deadline = real_time.monotonic() + 5
    while ESIClient._structure_book_refreshing and real_time.monotonic() < deadline:
        real_time.sleep(0.005)
    assert not ESIClient._structure_book_refreshing


def test_expired_book_is_served_once_more_while_a_refresh_runs(monkeypatch):
    clock = {"t": 1_000_000.0}
    calls = _serve(monkeypatch, clock)
    ESIClient().structure_orders_raw(1, "seller:1")
    clock["t"] += 301
    assert ESIClient().structure_orders_raw(1, "seller:1")[0]["order_id"] == 1
    _wait_for_refresh()
    assert calls["n"] == 2
    assert ESIClient().structure_orders_raw(1, "seller:1")[0]["order_id"] == 2


def test_strict_and_long_expired_reads_never_get_the_old_book(monkeypatch):
    clock = {"t": 1_000_000.0}
    _serve(monkeypatch, clock)
    ESIClient().structure_orders_raw(1, "seller:1")
    clock["t"] += 301
    assert ESIClient().structure_orders_raw(1, "seller:1", allow_stale=False)[0]["order_id"] == 2
    clock["t"] += 300 + ESIClient._STRUCTURE_BOOK_STALE_SECONDS + 1
    assert ESIClient().structure_orders_raw(1, "seller:1")[0]["order_id"] == 3


def test_failed_background_refresh_keeps_the_old_book_only_for_the_grace_time(monkeypatch):
    from eve_trader.esi_client import ESIError
    clock = {"t": 1_000_000.0}
    _serve(monkeypatch, clock)
    ESIClient().structure_orders_raw(1, "seller:1")

    def _down(self, *a, **k):
        raise ESIError("down")
    monkeypatch.setattr(ESIClient, "_get_response", _down)
    clock["t"] += 301
    assert ESIClient().structure_orders_raw(1, "seller:1")[0]["order_id"] == 1
    _wait_for_refresh()
    clock["t"] += ESIClient._STRUCTURE_BOOK_STALE_SECONDS
    with pytest.raises(ESIError):
        ESIClient().structure_orders_raw(1, "seller:1")


def test_403_is_remembered_and_drops_the_old_book(monkeypatch):
    from eve_trader.esi_client import ESIStatusError
    clock = {"t": 1_000_000.0}
    _serve(monkeypatch, clock)
    ESIClient().structure_orders_raw(1, "seller:1")
    calls = {"n": 0}

    def _forbidden(self, *a, **k):
        calls["n"] += 1
        raise ESIStatusError(403, "Market access denied")
    monkeypatch.setattr(ESIClient, "_get_response", _forbidden)
    clock["t"] += 301
    for _ in range(3):
        with pytest.raises(ESIStatusError):
            ESIClient().structure_orders_raw(1, "seller:1", allow_stale=False)
    with pytest.raises(ESIStatusError):
        ESIClient().structure_orders_raw(1, "seller:1")
    assert calls["n"] == 1
    clock["t"] += ESIClient._STRUCTURE_BOOK_FORBIDDEN_TTL + 1
    with pytest.raises(ESIStatusError):
        ESIClient().structure_orders_raw(1, "seller:1")
    assert calls["n"] == 2


def test_esi_trouble_is_logged_once_a_minute_without_ids(monkeypatch, caplog):
    from eve_trader import esi_client
    clock = {"t": 500.0}
    monkeypatch.setattr(esi_client, "_esi_log_state", {})
    monkeypatch.setattr(esi_client.time, "monotonic", lambda: clock["t"])
    with caplog.at_level("WARNING", logger="eve_trader.esi_client"):
        for cid in range(90000001, 90000011):
            esi_client._log_esi_trouble("HTTP 429", f"https://esi.evetech.net/latest/characters/{cid}/assets/", "x")
        assert len(caplog.records) == 1
        clock["t"] += 61
        esi_client._log_esi_trouble("HTTP 429", "https://esi.evetech.net/latest/characters/90000001/assets/", "x")
    assert "9 more" in caplog.records[1].getMessage()
    assert "90000001" not in caplog.text


def test_expired_region_books_are_dropped(monkeypatch):
    now = {"t": 1000.0}
    monkeypatch.setattr("eve_trader.esi_client.time.time", lambda: now["t"])
    client = ESIClient()
    monkeypatch.setattr(client, "_get_all_pages", lambda path, params=None, auth_role=None: [{"order_id": 1}])
    client.region_orders_raw(10000002, 34)
    now["t"] += 700
    client.region_orders_raw(10000002, 35)
    assert set(ESIClient._region_order_stats_cache) == {(10000002, 35)}
    assert set(ESIClient._region_order_stats_expires_at) == {(10000002, 35)}


def test_max_wait_gives_up_on_a_slow_book_and_keeps_loading_it(monkeypatch):
    import threading
    import time as real_time
    from eve_trader.esi_client import ESIBookSlow
    go = threading.Event()
    calls = []

    def pages(self, path, params=None, auth_role=None, max_workers=5):
        calls.append(path)
        go.wait(10)
        return [{"type_id": 34, "order_id": 1}]

    monkeypatch.setattr(ESIClient, "_get_all_pages", pages)
    try:
        started = real_time.monotonic()
        with pytest.raises(ESIBookSlow):
            ESIClient().structure_orders_raw(1, "seller:1", max_wait=0.3)
        # The second caller shares the same read and its elapsed time.
        with pytest.raises(ESIBookSlow):
            ESIClient().structure_orders_raw(1, "seller:1", max_wait=0.3)
        assert real_time.monotonic() - started < 0.55
    finally:
        go.set()
    _wait_for_refresh()
    assert ESIClient().structure_orders_raw(1, "seller:1", max_wait=0.3)[0]["order_id"] == 1
    assert len(calls) == 1


def test_max_wait_passes_on_the_book_and_a_refusal(monkeypatch):
    from eve_trader.esi_client import ESIStatusError
    calls = []

    def pages(self, path, params=None, auth_role=None, max_workers=5):
        calls.append(auth_role)
        if auth_role == "seller:2":
            raise ESIStatusError(403, "Market access denied")
        return [{"type_id": 34, "order_id": 7}]

    monkeypatch.setattr(ESIClient, "_get_all_pages", pages)
    assert ESIClient().structure_orders_raw(1, "seller:1", max_wait=5)[0]["order_id"] == 7
    for _ in range(2):
        with pytest.raises(ESIStatusError):
            ESIClient().structure_orders_raw(1, "seller:2", max_wait=5)
    assert calls == ["seller:1", "seller:2"]
