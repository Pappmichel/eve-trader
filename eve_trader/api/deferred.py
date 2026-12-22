"""Long POSTs that must not die on nginx's 60 s `proxy_read_timeout`.

`run` works on the request in a background thread and waits WAIT_SECONDS for
it. A finished call answers as before (200 with its result). A longer one
answers 202 with ``{"pending": run_id}``; the client then calls the route's
status URL, which waits the same way, until the result or the error is there.

Not pipeline_runner: its lock is one job per tenant, so a two-second plan
would be refused (409) while Unlisted Stock or a contract sync runs. The
computed plans live in this process's memory anyway, so an in-memory registry
loses nothing extra on a restart; the client then gets a clear 400.
"""
from __future__ import annotations

import contextvars
import logging
import threading
import time
import uuid
from concurrent.futures import Future, TimeoutError as FutureTimeout
from typing import Any, Callable, Optional

from fastapi.responses import JSONResponse

from .. import storage
from ..actions import ActionError
from ..esi_data.actions import ActionError as EsiDataActionError

log = logging.getLogger("eve_trader.api.deferred")

WAIT_SECONDS = 15.0
_KEEP_SECONDS = 600.0


class _Run:
    def __init__(self, tenant_id: str, name: str) -> None:
        self.tenant_id = tenant_id
        self.name = name
        self.future: Future = Future()
        self.finished_at: Optional[float] = None


_lock = threading.Lock()
_runs: dict[str, _Run] = {}


def _tenant() -> str:
    tenant_id = storage.get_current_tenant()
    if tenant_id is None:
        raise ActionError("No tenant in scope.")
    return tenant_id


def run(name: str, work: Callable[[], Any], *, join: bool = False) -> Any:
    """`work`'s result, or a 202 response when it takes longer. `join`: a second
    call while `name` still runs for this tenant waits for that run instead of
    starting another. Leave it off where the second call can carry newer
    input (a plan after a settings change)."""
    tenant_id = _tenant()
    with _lock:
        _forget_old()
        if join:
            for run_id, known in _runs.items():
                if (known.tenant_id, known.name) == (tenant_id, name) and known.finished_at is None:
                    break
            else:
                run_id, known = None, None
        else:
            run_id, known = None, None
        start = known is None
        if start:
            run_id, known = str(uuid.uuid4()), _Run(tenant_id, name)
            _runs[run_id] = known
    if start:
        # The request's own context: tenant, per-tenant configs, request id.
        context = contextvars.copy_context()
        threading.Thread(target=context.run, args=(_execute, known, work), daemon=True,
                         name=f"deferred-{name}").start()
    return _answer(run_id, known)


def wait(name: str, run_id: str) -> Any:
    """The status route's answer: like `run`, for a run already started."""
    tenant_id = _tenant()
    with _lock:
        known = _runs.get(run_id)
    if known is None or (known.tenant_id, known.name) != (tenant_id, name):
        raise ActionError("This run is no longer known (the server was restarted). Start it again.")
    return _answer(run_id, known)


def _execute(known: _Run, work: Callable[[], Any]) -> None:
    try:
        with storage.long_running():
            result = work()
    except Exception as e:  # noqa: BLE001 - raised again in the request that asks for it
        if not isinstance(e, (ActionError, EsiDataActionError)):
            log.exception("Deferred %s failed", known.name)
        known.finished_at = time.monotonic()
        known.future.set_exception(e)
    else:
        known.finished_at = time.monotonic()
        known.future.set_result(result)


def _answer(run_id: str, known: _Run) -> Any:
    try:
        return known.future.result(timeout=WAIT_SECONDS)
    except FutureTimeout:
        if known.future.done():  # the work itself raised a TimeoutError
            raise
        return JSONResponse(status_code=202, content={"pending": run_id})


def _forget_old() -> None:
    now = time.monotonic()
    for run_id in [i for i, r in _runs.items()
                   if r.finished_at is not None and now - r.finished_at > _KEEP_SECONDS]:
        del _runs[run_id]
