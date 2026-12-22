"""Characters tool routes — thin wrappers around esi_data.actions do_*
(docs/ESI_ACCESS_PLAN.md Phase 6). The Characters page that consumes
these (confirm-dialog payload, sharing toggles, Admin auto-tick) is
Phase 9.
"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel

from . import auth
from .. import deferred
from ...actions import ActionError as AppActionError
from ...esi_data import actions as esi_actions
from ...esi_data.actions import ActionError
from ..schemas import NameText

router = APIRouter()


def _wrap(fn, **kwargs):
    try:
        return fn(**kwargs)
    except (ActionError, AppActionError) as e:  # AppActionError: api/deferred.py
        raise HTTPException(status_code=400, detail=str(e)) from e


@router.get("/sharing")
def list_sharing(tool_key: Optional[str] = None):
    return esi_actions.do_list_sharing(tool_key)


@router.get("/freshness")
def list_freshness():
    return esi_actions.do_list_freshness()


@router.get("/capabilities")
def list_capabilities():
    return esi_actions.do_list_capabilities()


@router.get("/owners")
def list_owners():
    return esi_actions.do_list_token_characters()


@router.delete("/owners/{character_id}")
def remove_owner(character_id: int, delete_mail_archive: bool = False):
    return _wrap(esi_actions.do_remove_token_character, character_id=character_id,
                 delete_mail_archive=delete_mail_archive)


class SetSharingRequest(BaseModel):
    owner_type: NameText
    owner_id: int
    data_kind: NameText
    tool_key: NameText
    enabled: bool


@router.post("/sharing")
def set_sharing(req: SetSharingRequest):
    return _wrap(
        esi_actions.do_set_sharing,
        owner_type=req.owner_type,
        owner_id=req.owner_id,
        data_kind=req.data_kind,
        tool_key=req.tool_key,
        enabled=req.enabled,
    )


class SetCapabilityRequest(BaseModel):
    character_id: int
    capability_key: NameText
    enabled: bool


@router.post("/capabilities")
def set_capability(req: SetCapabilityRequest):
    return _wrap(
        esi_actions.do_set_capability,
        character_id=req.character_id,
        capability_key=req.capability_key,
        enabled=req.enabled,
    )


@router.get("/access-preview")
def access_preview(character_id: int, extra_kinds: str = ""):
    kinds = [k for k in extra_kinds.split(",") if k]
    scopes = _wrap(esi_actions.do_reauth_scopes, character_id=character_id, extra_kinds=kinds)
    return _wrap(
        esi_actions.do_access_preview,
        requested_scopes=scopes,
        character_id=character_id,
        title="Confirm ESI access",
    )


@router.get("/reauth/start")
def reauth_start(
    request: Request, response: Response, character_id: int, extra_kinds: str = "",
):
    kinds = [k for k in extra_kinds.split(",") if k]
    scopes = _wrap(esi_actions.do_reauth_scopes, character_id=character_id, extra_kinds=kinds)
    return auth.begin_oauth(
        request, response,
        role_prefix="reauth",
        scopes=scopes,
        extra={"reauth_character_id": character_id},
    )


@router.get("/add/start")
def add_start(request: Request, response: Response):
    """Register a character that holds no token yet.

    Identity only - no scopes, the same shape `/api/auth/gate/start` uses.
    Settled decision 1 requests only ticked scopes, and a character with no
    sharing rows has none, so adding is deliberately two SSO rounds: this
    one creates the row, then ticking data kinds and pressing Re-authorize
    grants their scopes. `/callback` resolves who logged in and writes via
    `reauth_write_role`, so no `character_id` is needed up front.
    """
    return auth.begin_oauth(request, response, role_prefix="reauth", scopes=[])


@router.post("/sync")
def sync(tool_key: Optional[str] = None):
    """A run over deferred.WAIT_SECONDS answers 202 {"pending": run_id}; the
    client then asks /sync/status (api/deferred.py)."""
    return _wrap(deferred.run, name=f"character-sync:{tool_key or ''}",
                 work=lambda: esi_actions.do_sync(tool_key=tool_key), join=True)


@router.get("/sync/status")
def sync_status(run_id: str, tool_key: Optional[str] = None):
    return _wrap(deferred.wait, name=f"character-sync:{tool_key or ''}", run_id=run_id)


@router.post("/corporation-roles/check")
def check_corporation_roles():
    """Known gap 2 (docs/ESI_ACCESS_PLAN.md): the Corporations table's role
    warning. Live ESI (per-character role fetch, gated on the
    "corporation_roles" capability) - POST, same convention as every other
    live-ESI action in this app (e.g. production's resolve-structure-name),
    not folded into the page's own GET load."""
    return _wrap(esi_actions.do_check_corporation_roles)
