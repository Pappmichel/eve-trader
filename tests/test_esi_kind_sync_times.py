"""Per-kind ESI sync times for the tool sidebars:
esi_data.actions.do_tool_kind_sync_times and its four routes. Storage is
monkeypatched; the SQL itself is covered in test_esi_access_schema.py."""
import pytest
from fastapi.testclient import TestClient

from eve_trader import storage
from eve_trader.api.app import create_app
from eve_trader.esi_data import actions as esi_actions
from eve_trader.esi_data.registry import OWNED_DATA_KINDS

client = TestClient(create_app())


def test_kinds_follow_registry_and_skip_live_only(monkeypatch):
    monkeypatch.setattr(storage, "esi_freshness_by_kind_for_tool", lambda tool: {
        "blueprints": ("2026-09-01T00:00:00+00:00", 2, 1),
        "assets": ("2026-09-03T00:00:00+00:00", 1, 0),
        "location": ("2026-09-05T00:00:00+00:00", 1, 0),  # not a production kind
    })
    kinds = esi_actions.do_tool_kind_sync_times("production")["kinds"]
    expected = [k.key for k in OWNED_DATA_KINDS if "production" in k.consuming_tools and not k.live_only]
    assert [k["key"] for k in kinds] == expected
    by_key = {k["key"]: k for k in kinds}
    assert by_key["assets"] == {"key": "assets", "label": "Assets", "synced_at": "2026-09-03T00:00:00+00:00",
                                "shared_owners": 1, "failing_owners": 0}
    assert by_key["blueprints"]["failing_owners"] == 1
    # Consumed but shared by nobody.
    assert by_key["wallet"] == {"key": "wallet", "label": "Wallet", "synced_at": None,
                                "shared_owners": 0, "failing_owners": 0}


def test_live_only_kinds_never_listed(monkeypatch):
    monkeypatch.setattr(storage, "esi_freshness_by_kind_for_tool", lambda tool: {})
    keys = {k["key"] for k in esi_actions.do_tool_kind_sync_times("char_info")["kinds"]}
    live = {k.key for k in OWNED_DATA_KINDS if k.live_only}
    assert keys and not keys & live


@pytest.mark.parametrize("url,tool", [
    ("/api/production/esi/kind-sync-times", "production"),
    ("/api/trading/esi/kind-sync-times", "trading"),
    ("/api/station-trading/esi/kind-sync-times", "station_trading"),
    ("/api/doctrine/kind-sync-times", "doctrine"),
])
def test_routes_pass_their_own_tool_key(monkeypatch, url, tool):
    seen = {}

    def _fake(tool_key):
        seen["tool"] = tool_key
        return {"kinds": []}

    monkeypatch.setattr(esi_actions, "do_tool_kind_sync_times", _fake)
    resp = client.get(url)
    assert resp.status_code == 200
    assert resp.json() == {"kinds": []}
    assert seen["tool"] == tool
