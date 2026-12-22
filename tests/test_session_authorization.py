"""F-01 + F-03: session cookie is only valid while the character still
belongs to the cookie's tenant; grants are only valid for that tenant.
"""
from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from eve_trader import access_gate, storage
from eve_trader.api.app import create_app
from eve_trader.config import ACCESS_CONFIG, OAUTH_CONFIG
from itsdangerous.timed import TimestampSigner

from . import pg_helpers
from .pg_helpers import (  # noqa: F401
    _apply_admin_schema, _apply_phase1_schema, _apply_phase2_schema, _apply_phase3_schema,
    _apply_session_revocations_schema,
)

psycopg = pytest.importorskip("psycopg")

pytestmark = [pg_helpers.postgres_required(), pytest.mark.gate_enforced]

client = TestClient(create_app())


@pytest.fixture(autouse=True)
def _wipe():
    client.cookies.clear()
    pg_helpers.wipe_tables(
        "tenant_registry_entries", "tool_grants", "character_session_revocations",
        "access_requests", "access_allowlist",
    )
    with psycopg.connect(pg_helpers.OWNER_DSN, autocommit=True) as conn:
        conn.execute("DELETE FROM tenants WHERE tenant_id != %s", (storage.DEFAULT_TENANT_ID,))
    yield


def _enable_gate(monkeypatch):
    monkeypatch.setattr(ACCESS_CONFIG, "access_gate_enabled", True)
    monkeypatch.setattr(OAUTH_CONFIG, "session_secret_key", "test-secret-key")


def _cookie(character_id, tenant_id, name="Pilot", *, issued_unix: int | None = None):
    """If issued_unix is set, the cookie’s itsdangerous timestamp uses that
    whole second (needed because the signer has 1s resolution)."""
    if issued_unix is None:
        token = access_gate.create_session_token(character_id, name, tenant_id)
    else:
        orig = TimestampSigner.get_timestamp
        TimestampSigner.get_timestamp = lambda self: issued_unix  # type: ignore[method-assign]
        try:
            token = access_gate.create_session_token(character_id, name, tenant_id)
        finally:
            TimestampSigner.get_timestamp = orig  # type: ignore[method-assign]
    return {access_gate.SESSION_COOKIE_NAME: token}


def test_valid_character_tenant_grant_is_allowed(monkeypatch, _apply_admin_schema):
    _enable_gate(monkeypatch)
    tenant_id = storage.create_tenant("A")
    storage.add_tenant_registry_entry(tenant_id, 11, character_name="A")
    storage.set_tool_grant(11, "trading", tenant_id)

    resp = client.get("/api/trading/settings", cookies=_cookie(11, tenant_id))
    assert resp.status_code == 200


def test_unknown_character_is_401(monkeypatch, _apply_admin_schema):
    _enable_gate(monkeypatch)
    tenant_id = storage.create_tenant("A")

    resp = client.get("/api/trading/settings", cookies=_cookie(99, tenant_id))
    assert resp.status_code == 401


def test_character_not_in_session_tenant_is_401(monkeypatch, _apply_admin_schema):
    _enable_gate(monkeypatch)
    tenant_a = storage.create_tenant("A")
    tenant_b = storage.create_tenant("B")
    storage.add_tenant_registry_entry(tenant_a, 11, character_name="A")
    storage.set_tool_grant(11, "trading", tenant_a)

    resp = client.get("/api/trading/settings", cookies=_cookie(11, tenant_b))
    assert resp.status_code == 401


def test_registered_character_without_grant_is_403(monkeypatch, _apply_admin_schema):
    _enable_gate(monkeypatch)
    tenant_id = storage.create_tenant("A")
    storage.add_tenant_registry_entry(tenant_id, 11, character_name="A")

    resp = client.get("/api/trading/settings", cookies=_cookie(11, tenant_id))
    assert resp.status_code == 403


def test_grant_for_a_different_tenant_is_403(monkeypatch, _apply_admin_schema):
    _enable_gate(monkeypatch)
    tenant_a = storage.create_tenant("A")
    tenant_b = storage.create_tenant("B")
    storage.add_tenant_registry_entry(tenant_a, 11, character_name="A")
    # Grant exists, but for the wrong tenant — JOIN requires g.tenant_id = e.tenant_id.
    storage.set_tool_grant(11, "trading", tenant_b)

    resp = client.get("/api/trading/settings", cookies=_cookie(11, tenant_a))
    assert resp.status_code == 403


def test_revoked_grant_is_rejected_on_the_next_request(monkeypatch, _apply_admin_schema):
    _enable_gate(monkeypatch)
    tenant_id = storage.create_tenant("A")
    storage.add_tenant_registry_entry(tenant_id, 11, character_name="A")
    storage.set_tool_grant(11, "trading", tenant_id)
    cookies = _cookie(11, tenant_id)
    assert client.get("/api/trading/settings", cookies=cookies).status_code == 200

    storage.replace_tool_grants(11, [], tenant_id)
    assert client.get("/api/trading/settings", cookies=cookies).status_code == 403


def test_removed_character_old_cookie_is_401(monkeypatch, _apply_admin_schema):
    _enable_gate(monkeypatch)
    tenant_id = storage.create_tenant("A")
    storage.add_tenant_registry_entry(tenant_id, 11, character_name="A")
    storage.set_tool_grant(11, "trading", tenant_id)
    cookies = _cookie(11, tenant_id)
    assert client.get("/api/trading/settings", cookies=cookies).status_code == 200

    storage.remove_tenant_registry_entry(11)
    # Physical grant may still exist.
    assert storage.list_tool_grants_for_character(11) == ["trading"]
    assert client.get("/api/trading/settings", cookies=cookies).status_code == 401


def test_reassigned_character_old_cookie_is_401(monkeypatch, _apply_admin_schema):
    _enable_gate(monkeypatch)
    tenant_a = storage.create_tenant("A")
    tenant_c = storage.create_tenant("C")
    storage.add_tenant_registry_entry(tenant_a, 11, character_name="A")
    storage.set_tool_grant(11, "trading", tenant_a)
    cookies = _cookie(11, tenant_a, issued_unix=int(time.time()) - 2)
    assert client.get("/api/trading/settings", cookies=cookies).status_code == 200

    storage.add_tenant_registry_entry(tenant_c, 11, character_name="A")
    # Physical grant for tenant A may still exist; JOIN requires g.tenant_id = e.tenant_id.
    assert "trading" in storage.list_tool_grants_for_character(11)
    assert client.get("/api/trading/settings", cookies=cookies).status_code == 401
    # Cookie for the new tenant still has no grant there.
    assert client.get("/api/trading/settings", cookies=_cookie(11, tenant_c)).status_code == 403


def test_sessions_valid_after_invalidates_old_cookie(monkeypatch, _apply_admin_schema):
    _enable_gate(monkeypatch)
    tenant_id = storage.create_tenant("A")
    storage.add_tenant_registry_entry(tenant_id, 11, character_name="A")
    storage.set_tool_grant(11, "trading", tenant_id)
    cookies = _cookie(11, tenant_id, issued_unix=int(time.time()) - 2)
    assert client.get("/api/trading/settings", cookies=cookies).status_code == 200

    storage.revoke_sessions_for_character(11)
    assert client.get("/api/trading/settings", cookies=cookies).status_code == 401

    # New login (fresh cookie) still works.
    new_cookies = _cookie(11, tenant_id)
    assert client.get("/api/trading/settings", cookies=new_cookies).status_code == 200


def test_logout_revokes_server_side(monkeypatch, _apply_admin_schema):
    _enable_gate(monkeypatch)
    tenant_id = storage.create_tenant("A")
    storage.add_tenant_registry_entry(tenant_id, 11, character_name="A")
    storage.set_tool_grant(11, "trading", tenant_id)
    cookies = _cookie(11, tenant_id, issued_unix=int(time.time()) - 2)

    assert client.post("/api/gate/logout", cookies=cookies).status_code == 200
    assert client.get("/api/trading/settings", cookies=cookies).status_code == 401


def test_db_error_fail_closed(monkeypatch, _apply_admin_schema):
    # Was 401 (looked like logout); now 503 so the session is not discarded.
    _enable_gate(monkeypatch)
    tenant_id = storage.create_tenant("A")
    storage.add_tenant_registry_entry(tenant_id, 11, character_name="A")
    storage.set_tool_grant(11, "trading", tenant_id)

    def boom(*_a, **_k):
        raise RuntimeError("postgres down")
    monkeypatch.setattr(storage, "session_authorization", boom)

    resp = client.get("/api/trading/settings", cookies=_cookie(11, tenant_id))
    assert resp.status_code == 503
    assert resp.json() == {"detail": "service_unavailable"}


def test_missing_cookie_stays_401(monkeypatch, _apply_admin_schema):
    _enable_gate(monkeypatch)
    resp = client.get("/api/trading/settings")
    assert resp.status_code == 401


def test_invalid_cookie_stays_401(monkeypatch, _apply_admin_schema):
    _enable_gate(monkeypatch)
    resp = client.get(
        "/api/trading/settings",
        cookies={access_gate.SESSION_COOKIE_NAME: "not-a-real-cookie"},
    )
    assert resp.status_code == 401


def test_db_error_on_gate_status_is_503_not_logged_out(monkeypatch, _apply_admin_schema):
    _enable_gate(monkeypatch)
    tenant_id = storage.create_tenant("A")
    storage.add_tenant_registry_entry(tenant_id, 11, character_name="A")
    storage.set_tool_grant(11, "trading", tenant_id)

    def boom(*_a, **_k):
        raise RuntimeError("postgres down")
    monkeypatch.setattr(storage, "session_authorization", boom)

    resp = client.get("/api/gate/status", cookies=_cookie(11, tenant_id))
    assert resp.status_code == 503
    body = resp.json()
    assert body == {"detail": "service_unavailable"}
    assert "logged_in" not in body


def test_db_error_503_does_not_invoke_protected_handler(monkeypatch, _apply_admin_schema):
    _enable_gate(monkeypatch)
    tenant_id = storage.create_tenant("A")
    storage.add_tenant_registry_entry(tenant_id, 11, character_name="A")
    storage.set_tool_grant(11, "trading", tenant_id)

    called = []

    def boom(*_a, **_k):
        raise RuntimeError("postgres down")

    monkeypatch.setattr(storage, "session_authorization", boom)
    # Settings handler would put trading config in the body if reached.
    from eve_trader.api.routers import trading as trading_router
    original = trading_router.get_settings

    def spy():
        called.append(1)
        return original()

    monkeypatch.setattr(trading_router, "get_settings", spy)

    resp = client.get("/api/trading/settings", cookies=_cookie(11, tenant_id))
    assert resp.status_code == 503
    assert called == []
    assert "jita_region_id" not in resp.text


def test_admin_grant_still_reaches_admin_api(monkeypatch, _apply_admin_schema):
    _enable_gate(monkeypatch)
    tenant_id = storage.create_tenant("A")
    storage.add_tenant_registry_entry(tenant_id, 11, character_name="A")
    storage.set_tool_grant(11, "admin", tenant_id)

    resp = client.get("/api/admin/tenants", cookies=_cookie(11, tenant_id))
    assert resp.status_code == 200


def test_normal_user_cannot_reach_admin_api(monkeypatch, _apply_admin_schema):
    _enable_gate(monkeypatch)
    tenant_id = storage.create_tenant("A")
    storage.add_tenant_registry_entry(tenant_id, 11, character_name="A")
    storage.set_tool_grant(11, "trading", tenant_id)

    resp = client.get("/api/admin/tenants", cookies=_cookie(11, tenant_id))
    assert resp.status_code == 403


def test_session_authorization_none_vs_empty_grants(_apply_admin_schema):
    tenant_id = storage.create_tenant("A")
    assert storage.session_authorization(11, tenant_id) is None

    storage.add_tenant_registry_entry(tenant_id, 11, character_name="A")
    result = storage.session_authorization(11, tenant_id)
    assert result is not None
    assert result.tool_keys == []
    assert result.sessions_valid_after is None
    assert result.access_suspended is False
    assert result.allowlist_active is False
    assert result.corporation_id is None


def test_cross_finding_grant_survives_physically_after_removal(monkeypatch, _apply_admin_schema):
    """Character A / Tenant A / Grant A / Session A → remove → old cookie
    and leftover grant cannot access Tenant A."""
    _enable_gate(monkeypatch)
    tenant_a = storage.create_tenant("A")
    storage.add_tenant_registry_entry(tenant_a, 11, character_name="A")
    storage.set_tool_grant(11, "trading", tenant_a)
    cookies = _cookie(11, tenant_a)

    storage.remove_tenant_registry_entry(11)
    assert storage.list_tool_grants_for_character(11) == ["trading"]
    assert client.get("/api/trading/settings", cookies=cookies).status_code == 401


def test_gate_cannot_be_disabled_via_request_params(monkeypatch, _apply_admin_schema):
    _enable_gate(monkeypatch)
    resp = client.get("/api/trading/settings", params={"access_gate_enabled": "false"})
    assert resp.status_code == 401


def test_access_gate_defaults_to_enabled():
    from eve_trader.config import AccessConfig
    assert AccessConfig().access_gate_enabled is True


def test_remove_and_readd_does_not_resurrect_old_cookie(monkeypatch, _apply_admin_schema,
                                                        _apply_session_revocations_schema):
    """P5-03: revoke → remove → re-add must not revive the old cookie."""
    tenant_id = storage.create_tenant("A")
    storage.add_tenant_registry_entry(tenant_id, 11, character_name="A")
    storage.set_tool_grant(11, "trading", tenant_id)
    cookies = _cookie(11, tenant_id, issued_unix=int(time.time()) - 2)
    assert client.get("/api/trading/settings", cookies=cookies).status_code == 200

    storage.revoke_sessions_for_character(11)
    assert client.get("/api/trading/settings", cookies=cookies).status_code == 401

    storage.remove_tenant_registry_entry(11)
    assert client.get("/api/trading/settings", cookies=cookies).status_code == 401

    storage.add_tenant_registry_entry(tenant_id, 11, character_name="A")
    storage.set_tool_grant(11, "trading", tenant_id)
    assert client.get("/api/trading/settings", cookies=cookies).status_code == 401

    new_cookies = _cookie(11, tenant_id)
    assert client.get("/api/trading/settings", cookies=new_cookies).status_code == 200


def test_remove_without_explicit_revoke_still_kills_cookie_after_readd(
    monkeypatch, _apply_admin_schema, _apply_session_revocations_schema,
):
    tenant_id = storage.create_tenant("A")
    storage.add_tenant_registry_entry(tenant_id, 11, character_name="A")
    storage.set_tool_grant(11, "trading", tenant_id)
    cookies = _cookie(11, tenant_id, issued_unix=int(time.time()) - 2)
    assert client.get("/api/trading/settings", cookies=cookies).status_code == 200

    storage.remove_tenant_registry_entry(11)
    storage.add_tenant_registry_entry(tenant_id, 11, character_name="A")
    storage.set_tool_grant(11, "trading", tenant_id)
    assert client.get("/api/trading/settings", cookies=cookies).status_code == 401


def test_reassign_after_remove_readd_old_tenant_cookie_rejected(
    monkeypatch, _apply_admin_schema, _apply_session_revocations_schema,
):
    tenant_a = storage.create_tenant("A")
    tenant_b = storage.create_tenant("B")
    storage.add_tenant_registry_entry(tenant_a, 11, character_name="A")
    storage.set_tool_grant(11, "trading", tenant_a)
    cookies_a = _cookie(11, tenant_a, issued_unix=int(time.time()) - 2)
    assert client.get("/api/trading/settings", cookies=cookies_a).status_code == 200

    storage.remove_tenant_registry_entry(11)
    storage.add_tenant_registry_entry(tenant_a, 11, character_name="A")
    storage.add_tenant_registry_entry(tenant_b, 11, character_name="A")
    storage.set_tool_grant(11, "trading", tenant_b)

    assert client.get("/api/trading/settings", cookies=cookies_a).status_code == 401
    assert client.get("/api/trading/settings", cookies=_cookie(11, tenant_a)).status_code == 401
    assert client.get("/api/trading/settings", cookies=_cookie(11, tenant_b)).status_code == 200


def test_bootstrap_does_not_clear_revocation(monkeypatch, _apply_admin_schema,
                                             _apply_session_revocations_schema):
    from eve_trader import admin
    tenant_id = storage.create_tenant("A")
    storage.add_tenant_registry_entry(tenant_id, 11, character_name="A")
    storage.set_tool_grant(11, "admin", tenant_id)
    cookies = _cookie(11, tenant_id, issued_unix=int(time.time()) - 2)
    assert client.get("/api/admin/tenants", cookies=cookies).status_code == 200

    storage.revoke_sessions_for_character(11)
    admin.do_bootstrap_admin(11, "A", confirm=True, all_tools=True)
    assert client.get("/api/admin/tenants", cookies=cookies).status_code == 401
    assert client.get("/api/admin/tenants", cookies=_cookie(11, tenant_id)).status_code == 200


def test_revocation_survives_pool_reconnect(monkeypatch, _apply_admin_schema,
                                            _apply_session_revocations_schema):
    tenant_id = storage.create_tenant("A")
    storage.add_tenant_registry_entry(tenant_id, 11, character_name="A")
    storage.set_tool_grant(11, "trading", tenant_id)
    cookies = _cookie(11, tenant_id, issued_unix=int(time.time()) - 2)
    assert client.get("/api/trading/settings", cookies=cookies).status_code == 200

    storage.revoke_sessions_for_character(11)
    with psycopg.connect(pg_helpers.OWNER_DSN) as conn:
        row = conn.execute(
            "SELECT sessions_valid_after FROM character_session_revocations WHERE character_id = %s",
            (11,),
        ).fetchone()
    assert row is not None and row[0] is not None

    pool = storage._get_pool()
    pool.close()
    storage._pool = None
    assert client.get("/api/trading/settings", cookies=cookies).status_code == 401


def _legacy_cookie(character_id, tenant_id, name="Pilot"):
    """A cookie from before `iat_ms` existed: same signer, no millisecond key."""
    token = access_gate._serializer(OAUTH_CONFIG).dumps(
        {"character_id": character_id, "character_name": name, "tenant_id": tenant_id}
    )
    return {access_gate.SESSION_COOKIE_NAME: token}


def test_cookie_revoked_in_the_same_second_it_was_issued_is_rejected(monkeypatch, _apply_admin_schema):
    _enable_gate(monkeypatch)
    tenant_id = storage.create_tenant("A")
    storage.add_tenant_registry_entry(tenant_id, 11, character_name="A")
    storage.set_tool_grant(11, "trading", tenant_id)
    cookies = _cookie(11, tenant_id)
    assert client.get("/api/trading/settings", cookies=cookies).status_code == 200
    time.sleep(0.01)

    storage.revoke_sessions_for_character(11)
    assert client.get("/api/trading/settings", cookies=cookies).status_code == 401


def test_cookie_issued_after_the_revocation_is_valid(monkeypatch, _apply_admin_schema):
    _enable_gate(monkeypatch)
    tenant_id = storage.create_tenant("A")
    storage.add_tenant_registry_entry(tenant_id, 11, character_name="A")
    storage.set_tool_grant(11, "trading", tenant_id)
    storage.revoke_sessions_for_character(11)
    time.sleep(0.01)
    cookies = _cookie(11, tenant_id)
    assert client.get("/api/trading/settings", cookies=cookies).status_code == 200


def test_cookie_without_iat_ms_keeps_the_whole_second_rule(monkeypatch, _apply_admin_schema):
    _enable_gate(monkeypatch)
    tenant_id = storage.create_tenant("A")
    storage.add_tenant_registry_entry(tenant_id, 11, character_name="A")
    storage.set_tool_grant(11, "trading", tenant_id)
    # Cookie and revocation must fall into the same second, whatever the clock says.
    if time.time() % 1 > 0.5:
        time.sleep(1.001 - time.time() % 1)
    cookies = _legacy_cookie(11, tenant_id)
    time.sleep(0.01)
    storage.revoke_sessions_for_character(11)
    # Old cookies only have second resolution: the revocation second still counts as valid.
    assert client.get("/api/trading/settings", cookies=cookies).status_code == 200


def test_authorized_session_carries_the_issue_time(monkeypatch, _apply_admin_schema):
    _enable_gate(monkeypatch)
    tenant_id = storage.create_tenant("A")
    storage.add_tenant_registry_entry(tenant_id, 11, character_name="A")
    before = time.time()
    authz = access_gate.authorize_session_cookie(_cookie(11, tenant_id)[access_gate.SESSION_COOKIE_NAME])
    assert authz is not None
    assert before - 0.01 <= authz.issued_at.timestamp() <= time.time() + 0.01
