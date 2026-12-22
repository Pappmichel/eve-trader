"""api/deferred.py: a long POST answers 202 and is collected from its status
route instead of dying on nginx's 60 s limit."""
import threading

import pytest
from fastapi.testclient import TestClient

from eve_trader import storage
from eve_trader.api import deferred
from eve_trader.api.main import app
from eve_trader.esi_data import actions as esi_actions
from eve_trader.production import actions as production_actions

client = TestClient(app)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    deferred._runs.clear()
    monkeypatch.setattr(deferred, "WAIT_SECONDS", 0.05)
    monkeypatch.setattr(storage, "get_current_tenant", lambda: "tenant-deferred")
    yield
    deferred._runs.clear()


@pytest.fixture
def gate():
    event = threading.Event()
    yield event
    event.set()


def test_slow_plan_is_collected_from_the_status_route(monkeypatch, gate):
    monkeypatch.setattr(production_actions, "do_refresh_asset_plan",
                        lambda: gate.wait(10) and {"jobs": 3, "plan": {"jobs": []}})
    started = client.post("/api/production/asset-plan/refresh")
    assert started.status_code == 202
    status = f"/api/production/asset-plan/refresh/status?run_id={started.json()['pending']}"
    assert client.get(status).status_code == 202

    monkeypatch.setattr(deferred, "WAIT_SECONDS", 10)
    gate.set()
    done = client.get(status)
    assert (done.status_code, done.json()) == (200, {"jobs": 3})
    assert client.get("/api/production/asset-plan").json()["jobs"] == []
    # Another tenant or route cannot read the run.
    assert client.get(status.replace("asset-plan", "plan")).status_code == 400
    monkeypatch.setattr(storage, "get_current_tenant", lambda: "someone-else")
    assert client.get(status).status_code == 400


def test_error_of_a_slow_run_arrives_as_the_usual_400(monkeypatch, gate):
    def fail():
        gate.wait(10)
        raise production_actions.ActionError("No stock targets configured.")

    monkeypatch.setattr(production_actions, "do_refresh_production", fail)
    run_id = client.post("/api/production/plan/refresh").json()["pending"]
    monkeypatch.setattr(deferred, "WAIT_SECONDS", 10)
    gate.set()
    resp = client.get(f"/api/production/plan/refresh/status?run_id={run_id}")
    assert (resp.status_code, resp.json()["detail"]) == (400, "No stock targets configured.")


def test_second_plan_starts_its_own_run_but_a_second_sync_joins(monkeypatch, gate):
    calls = []
    monkeypatch.setattr(production_actions, "do_refresh_asset_plan",
                        lambda: calls.append("plan") or gate.wait(10) and {"jobs": 0, "plan": {"jobs": []}})
    monkeypatch.setattr(esi_actions, "do_sync",
                        lambda tool_key=None: calls.append(tool_key) or gate.wait(10) and {"tool": tool_key})
    plans = {client.post("/api/production/asset-plan/refresh").json()["pending"] for _ in range(2)}
    syncs = {client.post("/api/characters/sync?tool_key=production").json()["pending"] for _ in range(2)}
    other = client.post("/api/characters/sync").json()["pending"]
    assert client.get("/api/characters/sync/status?run_id=unknown").status_code == 400
    assert (len(plans), len(syncs)) == (2, 1) and other not in syncs
    assert sorted(calls, key=str) == [None, "plan", "plan", "production"]

    monkeypatch.setattr(deferred, "WAIT_SECONDS", 10)
    gate.set()
    done = client.get(f"/api/characters/sync/status?tool_key=production&run_id={syncs.pop()}")
    assert done.json() == {"tool": "production"}


def test_finished_runs_are_forgotten_after_a_while(monkeypatch):
    monkeypatch.setattr(deferred, "WAIT_SECONDS", 10)
    assert deferred.run("x", lambda: 1) == 1
    run_id = next(iter(deferred._runs))
    assert deferred.wait("x", run_id) == 1
    deferred._runs[run_id].finished_at -= deferred._KEEP_SECONDS + 1
    deferred.run("x", lambda: 2)
    assert run_id not in deferred._runs
