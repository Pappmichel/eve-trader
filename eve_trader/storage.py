"""Postgres (multi-tenant, RLS-scoped) persistence layer - the durable store
behind both the Trading and Production tools.

    shortlist             <- shortlist items (item, category, volume, active flag)
    shortlist_snapshot    <- computed margin/decision per shortlist item, per run
    candidate_universe    <- full market-group-derived candidate universe
    focused_candidates    <- candidate universe after path-prefix filtering
    new_candidates        <- backtested/scored new-candidate recommendations
    goonmetrics_history   <- daily price history from Goonmetrics
    realized_trades       <- retired matcher's last pairs (read by `realized compare-trading`)

Tenant isolation is enforced by Postgres Row-Level Security (RLS), not by
filtering queries here - every per-tenant table's RLS policy compares its
tenant_id column against the `app.tenant_id` session setting, set via
`set_config('app.tenant_id', ..., true)` (the parameterized equivalent of
`SET LOCAL` - plain `SET LOCAL x = %s` doesn't accept a bound parameter,
confirmed live) as the first statement of every transaction. If that's ever
skipped, Postgres itself raises `unrecognized configuration parameter
"app.tenant_id"` on the first query - fails loudly, not by silently
returning every tenant's rows.

Schema (all 37 tables, RLS policies, the non-owner `eve_trader_app` role)
lives in docs/phase1_schema.sql, applied separately through the owner role
- this module never creates or migrates schema itself, unlike the SQLite
version it replaced (see docs/MULTI_TENANT_PLAN.md for why: the app
connects as a non-owner, non-BYPASSRLS role specifically so RLS can never
be silently bypassed, and that role has no CREATE TABLE privilege).
"""
from __future__ import annotations

import atexit
import contextvars
import functools
import os
import re
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from typing import Iterable, Optional

import pandas as pd
from dotenv import load_dotenv
import psycopg
import psycopg.conninfo
from psycopg_pool import ConnectionPool
from psycopg.types.json import Jsonb

from . import token_crypto
from .models import Candidate, NewCandidateResult, ShortlistItem, ShortlistRow

# PG_DSN below reads EVE_TRADER_PG_DSN via os.getenv() at module-import
# time - .env needs to already be loaded into os.environ by then, or this
# silently falls through to the hardcoded dev-password default instead of
# a real deployment's real password (confirmed real: config.py already
# calls load_dotenv() too, but relying on "whichever module happens to get
# imported first already ran it" is fragile - two different modules
# importing storage.py in a different order was enough to break it once
# already during this migration). Idempotent - python-dotenv's own
# load_dotenv() is safe to call more than once per process.
load_dotenv()

# No default: a credential in source is a credential in every checkout. The
# variable is read here, after load_dotenv(), so a deployment's .env counts.
# An empty value keeps the module importable (CLI --help, tests that never
# touch the database); _get_pool() refuses to connect without it.
PG_DSN = os.getenv("EVE_TRADER_PG_DSN", "")

# Per-statement ceiling for app connections, in milliseconds (0 = off). Applied
# as a connection option unless the DSN carries its own `options`; background
# jobs and the CLI lift it per transaction through long_running().
def _statement_timeout_ms() -> int:
    raw = os.getenv("EVE_TRADER_STATEMENT_TIMEOUT_MS", "").strip()
    if not raw:
        return 60000
    try:
        return max(0, int(raw))
    except ValueError:
        return 60000

# The fixed tenant used when there's no real tenant-resolution to defer to -
# access-gate disabled (this app's default: trusted single operator, no
# login wall - see docs/phase3_schema.sql) and every CLI command (same
# "trusted single operator" reasoning, see cli.py's main()). Seeded into
# `tenants` by phase3_schema.sql; a real per-tenant login (gate enabled)
# resolves and uses a different, real tenant_id instead.
DEFAULT_TENANT_ID = "00000000-0000-0000-0000-000000000001"

_tenant_id_var: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("tenant_id", default=None)

_pool: Optional[ConnectionPool] = None

# True while code runs that may legitimately hold one statement longer than the
# request-time statement timeout (background jobs, rebuilds, the CLI). A plain
# ContextVar, not registered as thread-local: with_current_tenant and
# copy_context carry it into worker threads on purpose.
_long_running_var: contextvars.ContextVar[bool] = contextvars.ContextVar("long_running", default=False)


@contextmanager
def long_running():
    """Lifts the statement timeout for every transaction opened inside the
    block (and in threads that inherit its context). Use it only at the entry
    point of a background job or operator command, never in a request."""
    token = _long_running_var.set(True)
    try:
        yield
    finally:
        _long_running_var.reset(token)


def enable_long_running() -> None:
    """Turns long_running on for the rest of this context, with no block to
    leave: for process-wide entry points such as the CLI."""
    _long_running_var.set(True)


def _lift_statement_timeout(cur) -> None:
    """Called right after a transaction's own first statements: the timeout
    is switched off for this transaction only (set_config is_local), so the
    pooled connection goes back to the default."""
    if _long_running_var.get():
        cur.execute("SELECT set_config('statement_timeout', '0', true)")


def _pool_kwargs(dsn: str) -> dict:
    """Connection options for the pool: the statement timeout, unless the DSN
    sets `options` itself (then the operator's value stands)."""
    timeout_ms = _statement_timeout_ms()
    if timeout_ms <= 0:
        return {}
    try:
        if psycopg.conninfo.conninfo_to_dict(dsn).get("options"):
            return {}
    except psycopg.ProgrammingError:
        return {}
    return {"options": f"-c statement_timeout={timeout_ms}"}


def _get_pool() -> ConnectionPool:
    global _pool
    if _pool is None:
        if not PG_DSN:
            raise RuntimeError(
                "EVE_TRADER_PG_DSN is not set. Put the app role's connection "
                "string in .env or the environment (see .env.example); the "
                "application has no built-in database credentials."
            )
        _pool = ConnectionPool(
            PG_DSN, min_size=1, max_size=10, open=True, kwargs=_pool_kwargs(PG_DSN)
        )
    return _pool


def close_pool() -> None:
    """Closes the process-wide pool (registered with atexit below). An open
    pool left to interpreter shutdown waits 5 s for each of its worker
    threads (about 20 s), so every CLI command and pytest run that touched
    Postgres used to hang that long before exiting."""
    global _pool
    if _pool is not None:
        _pool.close()
        _pool = None


atexit.register(close_pool)


def set_current_tenant(tenant_id: Optional[str]) -> contextvars.Token:
    """Sets the tenant for the current context (a request, or a `with` block
    in a test) - returns a Token for `reset_current_tenant`. Call this once,
    e.g. from AccessGateMiddleware after validating the session cookie -
    individual storage functions never need to know about tenant_id
    themselves."""
    return _tenant_id_var.set(tenant_id)


def reset_current_tenant(token: contextvars.Token) -> None:
    _tenant_id_var.reset(token)


@contextmanager
def tenant_context(tenant_id: str):
    """Convenience wrapper for tests/scripts: `with tenant_context(tid): ...`"""
    token = set_current_tenant(tenant_id)
    try:
        yield
    finally:
        reset_current_tenant(token)


def get_current_tenant() -> Optional[str]:
    """Reads (without setting) the ambient tenant_id, or None if none is set
    - e.g. api/routers/auth.py's /start route uses this to stash the
    caller's already-resolved tenant into _pending[state], for /callback
    (an AccessGateMiddleware-exempt path with no automatic tenant of its
    own) to pick back up later."""
    return _tenant_id_var.get()


_thread_local_contextvars: list[tuple[contextvars.ContextVar, object]] = []


def register_thread_local_contextvar(var: contextvars.ContextVar, default=None) -> None:
    """Mark `var` as per-thread state: `with_current_tenant` workers start with
    `default` instead of the caller's value (e.g. a per-run memo or a response
    collector that two threads must never share)."""
    if all(v is not var for v, _d in _thread_local_contextvars):
        _thread_local_contextvars.append((var, default))


def with_current_tenant(fn):
    """Wraps fn so that, no matter which thread later executes it, it runs
    with the tenant_id ambient on the *calling* thread right now -
    `concurrent.futures.ThreadPoolExecutor` worker threads do NOT inherit
    contextvars from the thread that submitted the work (unlike asyncio
    tasks/anyio's to_thread.run_sync, which explicitly copy the context;
    confirmed by reading cpython's ThreadPoolExecutor._WorkItem.run, and
    matching this project's own confirmed-live "a raw threading.Thread
    doesn't inherit contextvars" gotcha). Needed anywhere ESI-fetching code
    that might transitively touch storage.py (e.g. TokenManager refreshing
    an expired token mid-fetch) gets parallelized via ThreadPoolExecutor -
    see esi_client.py's _get_all_pages and production/esi_sync.py's
    sync_esi."""
    # Snapshot the whole context (tenant id plus the per-tenant config
    # ContextVars) on the calling thread. Each call runs in its own copy:
    # one Context cannot be entered by two threads at once. Variables
    # registered with register_thread_local_contextvar are reset to their
    # default inside that copy - they belong to the calling thread only.
    ctx = contextvars.copy_context()

    def _run_in_copy(*args, **kwargs):
        for var, default in _thread_local_contextvars:
            var.set(default)
        return fn(*args, **kwargs)

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return ctx.copy().run(_run_in_copy, *args, **kwargs)
    return wrapper


# Matches a `?` placeholder outside of single-quoted string literals - a
# naive str.replace("?", "%s") would also corrupt a literal "?" appearing
# inside quoted SQL text (e.g. a LIKE pattern). None of this file's queries
# do that (confirmed by inspection), but this regex is defensive rather than
# relying on that staying true forever - it skips over '...'-quoted spans
# (including doubled '' escapes) untouched.
_PLACEHOLDER_RE = re.compile(r"'(?:[^']|'')*'|(\?)")


def translate_placeholders(sql: str) -> str:
    """SQLite's `?` positional placeholder -> psycopg's `%s` - lets every
    query string in this file keep its original `?`-style placeholders."""
    return _PLACEHOLDER_RE.sub(lambda m: "%s" if m.group(1) else m.group(0), sql)


class _TranslatingCursor:
    """Wraps a psycopg cursor so `execute`/`executemany` transparently
    translate `?`-style SQL."""

    def __init__(self, cursor):
        self._cursor = cursor

    def execute(self, sql, params=None):
        return self._cursor.execute(translate_placeholders(sql), params)

    def executemany(self, sql, params_seq):
        return self._cursor.executemany(translate_placeholders(sql), params_seq)

    def __getattr__(self, name):
        return getattr(self._cursor, name)

    def __iter__(self):
        return iter(self._cursor)


class _TranslatingConnection:
    """Same idea as _TranslatingCursor, one level up - most of this file
    calls `conn.execute(...)`/`conn.executemany(...)` directly on the
    connection (sqlite3.Connection's own shorthand for both), not just
    `conn.cursor().execute(...)`. psycopg3's Connection has neither method
    natively (only its Cursor does) - confirmed live:
    `AttributeError: 'Connection' object has no attribute 'executemany'`,
    the first time a real storage.py write ran against Postgres end to end -
    both are implemented here to keep every existing call site unchanged."""

    def __init__(self, conn):
        self._conn = conn

    def execute(self, sql, params=None):
        cur = self._conn.cursor()
        cur.execute(translate_placeholders(sql), params)
        return _TranslatingCursor(cur)

    def executemany(self, sql, params_seq):
        cur = self._conn.cursor()
        cur.executemany(translate_placeholders(sql), params_seq)
        return _TranslatingCursor(cur)

    def cursor(self):
        return _TranslatingCursor(self._conn.cursor())

    def __getattr__(self, name):
        return getattr(self._conn, name)


# Thread-local active batch connection (see batch_session below) - a plain
# module-level variable would leak one request's connection into a
# concurrently-running request on a different thread; thread-local keeps
# each request's batch isolated the same way nothing here needs a lock for
# the common (no batch active) case.
_batch_local = threading.local()


def _batch_matches_current_tenant() -> bool:
    """True only when this thread holds a batch whose connection was opened
    for the ambient tenant. A tenant_context / enter_tenant switch inside a
    batch must not reuse that connection: app.tenant_id was set at checkout
    and never updated, so RLS would still see the outer tenant."""
    active = getattr(_batch_local, "conn", None)
    if active is None:
        return False
    return getattr(_batch_local, "tenant_id", None) == _tenant_id_var.get()


@contextmanager
def connect():
    """Every storage function opens its own connection via this context
    manager, checked out from a pooled `psycopg_pool.ConnectionPool` and
    scoped to the current tenant (from a contextvar, set once per request by
    AccessGateMiddleware - see set_current_tenant). Raises RuntimeError if no
    tenant is set, rather than risk a query silently running un-scoped.

    If called from inside an active batch_session() (see below) for the same
    tenant, reuses that connection instead of checking out a new one - every
    storage function's own `with connect() as conn:` code needs zero changes
    to benefit; this is the one place that decides whether to share or open
    fresh. A different ambient tenant falls through to
    connect_own_transaction() so RLS matches the switch."""
    if _batch_matches_current_tenant():
        yield _batch_local.conn
        return
    with connect_own_transaction() as conn:
        yield conn


@contextmanager
def connect_own_transaction():
    """Like connect(), but always checks out its own pooled connection and
    commits on exit, even inside an active batch_session(). For writes that
    must be durable and visible to other connections at once, whatever the
    surrounding batch later does - a refreshed OAuth token (see
    save_tenant_token) is the case this exists for."""
    tenant_id = _tenant_id_var.get()
    if tenant_id is None:
        raise RuntimeError(
            "storage.connect() called with no current tenant set - "
            "call set_current_tenant()/tenant_context() first. Refusing to "
            "open a connection with no tenant scope rather than risk it "
            "defaulting to an un-scoped query."
        )
    pool = _get_pool()
    with pool.connection() as conn:
        with conn.cursor() as cur:
            # `SET LOCAL x = %s` doesn't accept a bound parameter for the
            # value - Postgres's SET syntax isn't a regular query, psycopg
            # sends it as a prepared-statement parameter regardless and
            # Postgres rejects it (confirmed live: `syntax error at or near
            # "$1"`). set_config(name, value, is_local) is a plain function
            # call, takes a normal parameter, and with is_local=true is the
            # functional equivalent of SET LOCAL (reverts at COMMIT/ROLLBACK).
            cur.execute("SELECT set_config('app.tenant_id', %s, true)", (tenant_id,))
            _lift_statement_timeout(cur)
        try:
            yield _TranslatingConnection(conn)
            conn.commit()
        except Exception:
            conn.rollback()
            raise


@contextmanager
def batch_session(isolation: Optional[str] = None):
    """Opens ONE pooled connection and makes every connect() call on this
    thread reuse it until this `with` block exits, instead of each one
    checking out its own - see connect()'s docstring for the pattern this
    mirrors. Commits once, when this block exits (success) - a write made
    inside a batch is not durable until the whole batch completes, same
    all-or-nothing semantics connect() already has per call, just widened to
    per-batch; on an exception, nothing inside the batch is committed.

    Wrap a read-heavy multi-call operation in this (production/engine.py's
    plan_production/plan_asset_optimized/discover_build_candidates) - every
    storage function called anywhere underneath, directly or indirectly,
    automatically benefits with no changes of its own.

    Reentrant for the same tenant: a nested batch_session() call is a no-op
    (reuses the outer batch). A nested call under a *different* ambient
    tenant opens its own connection (and holds two pool connections until
    it exits), then restores the outer batch - do not loop over tenants
    inside one batch.

    `isolation="repeatable read"` runs the whole batch on one snapshot: a
    commit by another connection mid-batch is not visible inside it (the
    default, READ COMMITTED, sees it on the next statement). It is set as the
    transaction's first statement, so it ends with the batch and the pooled
    connection goes back at its default. Only for read blocks: a write that
    collides with a concurrent update of the same row fails with a
    serialization error. A nested batch of the same tenant ignores the
    argument but raises RuntimeError when it asks for repeatable read and the
    outer batch is not one - a silent downgrade would void the guarantee."""
    if isolation is not None and isolation != "repeatable read":
        raise ValueError(f"unsupported isolation level: {isolation!r}")
    tenant_id = _tenant_id_var.get()
    if tenant_id is None:
        raise RuntimeError(
            "storage.batch_session() called with no current tenant set - "
            "call set_current_tenant()/tenant_context() first."
        )
    active = getattr(_batch_local, "conn", None)
    if active is not None and getattr(_batch_local, "tenant_id", None) == tenant_id:
        if isolation is not None and getattr(_batch_local, "isolation", None) != isolation:
            raise RuntimeError(
                f"batch_session(isolation={isolation!r}) nested in a batch without that isolation level"
            )
        yield  # same-tenant nested batch - reuse outer, nothing to set up
        return
    outer_conn = active
    outer_tenant = getattr(_batch_local, "tenant_id", None)
    outer_isolation = getattr(_batch_local, "isolation", None)
    pool = _get_pool()
    with pool.connection() as conn:
        with conn.cursor() as cur:
            if isolation is not None:
                # Must be the transaction's first statement.
                cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            cur.execute("SELECT set_config('app.tenant_id', %s, true)", (tenant_id,))
            _lift_statement_timeout(cur)
        _batch_local.conn = _TranslatingConnection(conn)
        _batch_local.tenant_id = tenant_id
        _batch_local.isolation = isolation
        try:
            yield
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            if outer_conn is not None:
                _batch_local.conn = outer_conn
                _batch_local.tenant_id = outer_tenant
                _batch_local.isolation = outer_isolation
            else:
                _batch_local.conn = None
                _batch_local.tenant_id = None
                _batch_local.isolation = None


@contextmanager
def savepoint():
    """Nested transaction (savepoint) on the active batch connection for the
    current tenant, or a no-op when no matching batch is open.

    Use around work whose failures are caught and must not abort the
    surrounding batch (e.g. best-effort archive steps during an ESI
    snapshot sync). Outside a batch (or under a different ambient tenant
    than the batch) this yields without opening a connection: wrapping ESI
    network calls here must not pin a pool connection for the duration of
    those calls.
    """
    if not _batch_matches_current_tenant():
        yield
        return
    with _batch_local.conn.transaction():
        yield


def with_batch_session():
    """Decorator form of batch_session - wraps a whole function call in one
    shared connection with no changes to the function's own body. Use on any
    top-level entry point that's known to make many storage calls in one go
    (see batch_session's docstring for which ones)."""
    def decorator(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            with batch_session():
                return fn(*args, **kwargs)
        return wrapper
    return decorator


@contextmanager
def connect_unscoped(timeout: Optional[float] = None):
    """A `connect()` sibling for the handful of genuinely tenant-independent
    tables (`tenants`, `tenant_registry_entries`,
    `character_session_revocations`, `access_allowlist`, `access_requests`
    - see docs/phase3_schema.sql / docs/session_revocations_schema.sql /
    docs/admin_schema.sql)
    - checks out a pooled connection *without* requiring or setting an
    ambient tenant_id. Needed because resolving *which* tenant a visitor
    belongs to (storage.resolve_tenant_id, called from the OAuth callback's
    identity-login branch) necessarily happens before any tenant_id exists
    for that request - the normal connect() would fail-closed right there.

    ``timeout`` (seconds) is forwarded to ``pool.connection(timeout=...)``
    so a hot path like session authorization can fail fast instead of
    waiting for the pool's default. Other callers leave it unset.

    Deliberately narrow: using this against a real per-tenant RLS-enabled
    table doesn't silently bypass RLS - Postgres itself raises
    `unrecognized configuration parameter "app.tenant_id"` immediately,
    since nothing here ever calls `set_config`, same fail-loud spirit as
    connect()'s own check, just enforced by Postgres instead of Python."""
    pool = _get_pool()
    with pool.connection(timeout=timeout) as conn:
        if _long_running_var.get():
            with conn.cursor() as cur:
                _lift_statement_timeout(cur)
        try:
            yield _TranslatingConnection(conn)
            conn.commit()
        except Exception:
            conn.rollback()
            raise


# ------------------------------------------------------------- tenant registry
def create_tenant(name: str) -> str:
    """Provisions a new tenant, returns its tenant_id. Reachable from both
    `cli.py`'s `tenant create` and the web Admin tool (`admin.do_create_tenant`
    - a deliberate cross-tenant superadmin surface, see admin.py's own module
    docstring) - the CLI command predates the Admin tool and stays useful for
    initial setup with no server running yet, both now call this same
    function rather than drifting into two implementations."""
    with connect_unscoped() as conn:
        row = conn.execute(
            "INSERT INTO tenants (name) VALUES (?) RETURNING tenant_id", (name,)
        ).fetchone()
    return str(row[0])


def _upsert_character_session_revocation(conn, character_id: int) -> None:
    """Stamp now() as a persistent lower bound for this character's cookies.
    GREATEST keeps the later of an existing stamp and now() so a later
    revoke cannot move the watermark backwards. Caller holds an unscoped
    connection and commits."""
    conn.execute(
        "INSERT INTO character_session_revocations (character_id, sessions_valid_after) "
        "VALUES (?, now()) "
        "ON CONFLICT (character_id) DO UPDATE SET "
        "sessions_valid_after = GREATEST("
        "character_session_revocations.sessions_valid_after, excluded.sessions_valid_after)",
        (character_id,),
    )


def record_owner_hash(character_id: int, owner_hash: str) -> Optional[str]:
    """Stores the SSO owner hash of a registered character when none is stored
    yet; an existing value is never overwritten. Returns the value stored before
    this call (None or empty when it was unset), so the caller can tell a changed
    hash from a first one. Unscoped: the registry is tenant-independent."""
    if not owner_hash:
        return None
    with connect_unscoped() as conn:
        row = conn.execute(
            "SELECT owner_hash FROM tenant_registry_entries "
            "WHERE entry_type = 'character' AND entry_id = ?",
            (character_id,),
        ).fetchone()
        if row is None:
            return None
        previous = row[0]
        if not previous:
            conn.execute(
                "UPDATE tenant_registry_entries SET owner_hash = ? "
                "WHERE entry_type = 'character' AND entry_id = ? AND (owner_hash IS NULL OR owner_hash = '')",
                (owner_hash, character_id),
            )
        return previous


def add_tenant_registry_entry(tenant_id: str, character_id: int, character_name: Optional[str] = None) -> None:
    """Registers `character_id` as belonging to `tenant_id` - upsert, since
    re-registering an id to a different tenant is a legitimate
    re-provisioning operation (e.g. a character moved accounts), not an
    error to reject. AccessGate is character-only now (corp/alliance
    registry entries retired - see docs/admin_schema.sql). `character_name`
    is cached on this row (docs/admin_schema.sql's own ALTER) so the Admin
    UI's user list never needs a live ESI lookup per page load - pass None
    to leave an existing name untouched (a re-registration that doesn't
    know the name)."""
    with connect_unscoped() as conn:
        if character_name is not None:
            conn.execute(
                "INSERT INTO tenant_registry_entries (entry_type, entry_id, tenant_id, character_name) "
                "VALUES ('character', ?, ?, ?) "
                "ON CONFLICT(entry_type, entry_id) DO UPDATE SET "
                "tenant_id = excluded.tenant_id, character_name = excluded.character_name, "
                "sessions_valid_after = CASE "
                "WHEN tenant_registry_entries.tenant_id IS DISTINCT FROM excluded.tenant_id "
                "THEN now() ELSE tenant_registry_entries.sessions_valid_after END",
                (character_id, tenant_id, character_name),
            )
        else:
            conn.execute(
                "INSERT INTO tenant_registry_entries (entry_type, entry_id, tenant_id) VALUES ('character', ?, ?) "
                "ON CONFLICT(entry_type, entry_id) DO UPDATE SET "
                "tenant_id = excluded.tenant_id, "
                "sessions_valid_after = CASE "
                "WHEN tenant_registry_entries.tenant_id IS DISTINCT FROM excluded.tenant_id "
                "THEN now() ELSE tenant_registry_entries.sessions_valid_after END",
                (character_id, tenant_id),
            )


def remove_tenant_registry_entry(character_id: int) -> None:
    """Deregisters `character_id` entirely - Admin-UI "remove user" (see
    admin.do_remove_user, which also clears this character's tool_grants in
    the same call, since a grant for a character who can no longer log in at
    all is dead weight, not a meaningful "revoked but still registered"
    state).

    Stamps character_session_revocations in the same transaction as the
    DELETE so a later re-add cannot resurrect cookies issued before this
    removal (P5-03)."""
    with connect_unscoped() as conn:
        _upsert_character_session_revocation(conn, character_id)
        conn.execute(
            "DELETE FROM tenant_registry_entries WHERE entry_type = 'character' AND entry_id = ?",
            (character_id,),
        )


def resolve_tenant_id(character_id: int) -> Optional[str]:
    """Returns the tenant_id registered for `character_id`, or None if it
    isn't registered at all - access_gate.py's login flow denies access on
    None. Character-only (corp/alliance registry entries retired - see
    docs/admin_schema.sql; confirmed live before removal that no corp/
    alliance rows existed in production)."""
    with connect_unscoped() as conn:
        row = conn.execute(
            "SELECT tenant_id FROM tenant_registry_entries WHERE entry_type = 'character' AND entry_id = ?",
            (character_id,),
        ).fetchone()
    return str(row[0]) if row is not None else None


def list_tenants() -> list[tuple]:
    """Returns (tenant_id, name, created_at) for every provisioned tenant -
    used by both `cli.py`'s `tenant list` and the web Admin tool
    (`admin.do_list_tenants`)."""
    with connect_unscoped() as conn:
        return conn.execute("SELECT tenant_id, name, created_at FROM tenants ORDER BY created_at").fetchall()


_SAFE_TABLE_NAME = re.compile(r"^[a-z_][a-z0-9_]*$")


def tenant_data_tables() -> list[tuple[str, bool]]:
    """`(table, row_level_security)` for every base table in the public schema
    with a `tenant_id` column, found from the catalog so a table added later
    is covered without a list to maintain. `tenants` itself is not included
    (its key is the tenant id; purge deletes that row last)."""
    with connect_unscoped() as conn:
        rows = conn.execute(
            "SELECT c.table_name, pc.relrowsecurity "
            "FROM information_schema.columns c "
            "JOIN information_schema.tables t ON t.table_schema = c.table_schema "
            "  AND t.table_name = c.table_name AND t.table_type = 'BASE TABLE' "
            "JOIN pg_class pc ON pc.relname = c.table_name "
            "  AND pc.relnamespace = 'public'::regnamespace "
            "WHERE c.table_schema = 'public' AND c.column_name = 'tenant_id' "
            "AND c.table_name <> 'tenants' ORDER BY c.table_name"
        ).fetchall()
    out = []
    for name, rls in rows:
        if not _SAFE_TABLE_NAME.match(name):
            raise RuntimeError("unexpected table name in catalog")
        out.append((name, bool(rls)))
    return out


def count_tenant_rows(tenant_id: str) -> dict[str, int]:
    """Rows per table (non-zero only) that belong to `tenant_id`."""
    counts: dict[str, int] = {}
    tables = tenant_data_tables()
    with tenant_context(tenant_id):
        with batch_session():
            with connect() as conn:
                for name, rls in tables:
                    if rls:
                        n = conn.execute(
                            f'SELECT count(*) FROM "{name}" WHERE tenant_id = ?::uuid', (tenant_id,)
                        ).fetchone()[0]
                        if n:
                            counts[name] = n
    with connect_unscoped() as conn:
        for name, rls in tables:
            if not rls:
                n = conn.execute(
                    f'SELECT count(*) FROM "{name}" WHERE tenant_id = ?::uuid', (tenant_id,)
                ).fetchone()[0]
                if n:
                    counts[name] = n
    return counts


def purge_tenant_rows(tenant_id: str) -> dict[str, int]:
    """Deletes every row of `tenant_id` from every tenant table, then the
    tenant row itself. RLS tables go in one transaction, the unscoped ones and
    the `tenants` row after it, so an interrupted run is finished by running
    it again. Returns rows deleted per table."""
    deleted: dict[str, int] = {}
    tables = tenant_data_tables()
    with long_running():
        with tenant_context(tenant_id):
            with batch_session():
                with connect() as conn:
                    for name, rls in tables:
                        if rls:
                            n = conn.execute(
                                f'DELETE FROM "{name}" WHERE tenant_id = ?::uuid', (tenant_id,)
                            ).rowcount
                            if n:
                                deleted[name] = n
        with connect_unscoped() as conn:
            for name, rls in tables:
                if not rls:
                    n = conn.execute(
                        f'DELETE FROM "{name}" WHERE tenant_id = ?::uuid', (tenant_id,)
                    ).rowcount
                    if n:
                        deleted[name] = n
            n = conn.execute("DELETE FROM tenants WHERE tenant_id = ?::uuid", (tenant_id,)).rowcount
            if n:
                deleted["tenants"] = n
    return deleted


def tenant_registry_entry_count(tenant_id: str) -> int:
    with connect_unscoped() as conn:
        return conn.execute(
            "SELECT count(*) FROM tenant_registry_entries WHERE tenant_id = ?::uuid", (tenant_id,)
        ).fetchone()[0]


def touch_tenant_active(tenant_id: str) -> None:
    """Stamp `tenants.last_active_at = now()`. Called (throttled) from the
    access-gate middleware - see access_gate.note_tenant_activity."""
    with connect_unscoped() as conn:
        conn.execute("UPDATE tenants SET last_active_at = now() WHERE tenant_id = ?", (tenant_id,))


def list_tenant_last_active() -> dict[str, Optional["datetime"]]:
    """`{tenant_id: last_active_at or None}` for every tenant - one query for
    the scheduler's per-tick inactivity check."""
    with connect_unscoped() as conn:
        rows = conn.execute("SELECT tenant_id, last_active_at FROM tenants").fetchall()
    return {str(r[0]): r[1] for r in rows}


def list_tenant_registry_entries(tenant_id: str) -> list[tuple]:
    """Returns (entry_type, entry_id) for every id registered to `tenant_id`
    - admin-CLI-only (`tenant list`)."""
    with connect_unscoped() as conn:
        return conn.execute(
            "SELECT entry_type, entry_id FROM tenant_registry_entries WHERE tenant_id = ? "
            "ORDER BY entry_type, entry_id",
            (tenant_id,),
        ).fetchall()


def _distinct_asset_owner_names(table: str) -> list[str]:
    """Distinct non-empty owner_name values from one of the ESI asset
    tables. RLS-scoped via connect() to the current tenant - these tables
    are per-tenant (docs/phase1_schema.sql), unlike tenant_registry_entries.
    Empty names are dropped (a row synced before owner_name existed has
    nothing useful for a Sorting-tool dropdown until the next ESI sync)."""
    if table not in ("character_assets", "corp_assets"):
        raise ValueError(f"unsupported asset table: {table!r}")
    with connect() as conn:
        rows = conn.execute(
            f"SELECT DISTINCT owner_name FROM {table} "
            "WHERE owner_name IS NOT NULL AND owner_name <> '' "
            "ORDER BY owner_name",
        ).fetchall()
    return [r[0] for r in rows]


def load_tenant_character_names() -> list[str]:
    """Characters who actually have ESI-synced personal assets for the
    current tenant (character_assets.owner_name), not who is registered
    in tenant_registry_entries (AccessGate login). Alts used only as
    producer:/doctrine: token roles never appear in the login registry but
    do appear here after a sync."""
    return _distinct_asset_owner_names("character_assets")


def load_tenant_corp_names() -> list[str]:
    """Corps who actually have ESI-synced corp assets for the current
    tenant (corp_assets.owner_name). Same shape as
    load_tenant_character_names - a tenant can have more than one corp."""
    return _distinct_asset_owner_names("corp_assets")


# ------------------------------------------------------------------ tool grants
def set_tool_grant(character_id: int, tool_key: str, tenant_id: str) -> None:
    """Grants `tool_key` to `character_id` - upsert (re-granting an
    already-granted tool is a no-op, not an error). Unscoped, same reasoning
    as tenant_registry_entries (see docs/admin_schema.sql's own comment on
    tool_grants) - Admin-UI-only (`admin.do_set_tool_grants`)."""
    with connect_unscoped() as conn:
        conn.execute(
            "INSERT INTO tool_grants (character_id, tool_key, tenant_id) VALUES (?, ?, ?) "
            "ON CONFLICT (character_id, tool_key) DO UPDATE SET tenant_id = excluded.tenant_id",
            (character_id, tool_key, tenant_id),
        )


def revoke_all_tool_grants(character_id: int) -> None:
    """Removes every tool grant for `character_id` - called from
    admin.do_remove_user alongside remove_tenant_registry_entry.
    admin.do_set_tool_grants uses replace_tool_grants instead (below) -
    this one stays a separate, single-purpose function for do_remove_user's
    own "deregister, don't touch anything else" semantics."""
    with connect_unscoped() as conn:
        conn.execute("DELETE FROM tool_grants WHERE character_id = ?", (character_id,))


def replace_tool_grants(character_id: int, tool_keys: list[str], tenant_id: str) -> None:
    """Atomically replaces every tool grant for `character_id` with exactly
    `tool_keys`, in one transaction (T3-01, business-logic audit follow-up,
    2026-09-26) - admin.do_set_tool_grants used to call revoke_all_tool_
    grants then set_tool_grant once per tool_key, each its own separate
    connect_unscoped() connection/commit (N+1 writes, no transaction) - a
    crash or dropped connection mid-loop left the character with fewer
    grants than either the old or the intended new set, with no way to
    tell which happened from the outside. One connection, one commit,
    all-or-nothing."""
    with connect_unscoped() as conn:
        conn.execute("DELETE FROM tool_grants WHERE character_id = ?", (character_id,))
        for tool_key in tool_keys:
            conn.execute(
                "INSERT INTO tool_grants (character_id, tool_key, tenant_id) VALUES (?, ?, ?) "
                "ON CONFLICT (character_id, tool_key) DO UPDATE SET tenant_id = excluded.tenant_id",
                (character_id, tool_key, tenant_id),
            )


def list_tool_grants_for_tenant(tenant_id: str) -> list[str]:
    """Distinct tool_keys granted to the character(s) registered to
    `tenant_id` (one character per tenant, so this is normally that one
    character's grants). `tool_grants` is unscoped, hence connect_unscoped.
    The scheduler uses it to skip work for tools a tenant no longer holds
    (docs/SCHEDULER_REWORK_PLAN.md decision 2a)."""
    with connect_unscoped() as conn:
        rows = conn.execute(
            "SELECT DISTINCT tool_key FROM tool_grants WHERE tenant_id = ? ORDER BY tool_key",
            (tenant_id,),
        ).fetchall()
    return [r[0] for r in rows]


def list_tool_grants_for_character(character_id: int) -> list[str]:
    """Returns every tool_key currently granted to `character_id` across
    every tenant. Prefer session_authorization() on the request path — that
    one DB-read also checks the character still belongs to the session
    tenant and only returns grants for that tenant."""
    with connect_unscoped() as conn:
        rows = conn.execute(
            "SELECT tool_key FROM tool_grants WHERE character_id = ? ORDER BY tool_key",
            (character_id,),
        ).fetchall()
    return [r[0] for r in rows]


@dataclass(frozen=True)
class SessionAuthorization:
    """One `session_authorization` read. `tool_keys` is [] when the character
    is registered but has no grants for that tenant. Affiliation fields drive
    the lazy corp/alliance re-check; `allowlist_active` is false while
    `access_allowlist` is empty (re-check stays off)."""
    tool_keys: list[str]
    sessions_valid_after: Optional[datetime]
    corporation_id: Optional[int]
    alliance_id: Optional[int]
    affiliation_checked_at: Optional[datetime]
    access_suspended: bool
    allowlist_active: bool


def session_authorization(character_id: int, tenant_id: str) -> Optional[SessionAuthorization]:
    """F-01 + F-03: one DB read. Returns a SessionAuthorization when
    `character_id` is registered as a character of `tenant_id`. Returns None
    when there is no matching registry row (character missing, or registered
    to a different tenant) — callers must not treat that as "no grants".

    JOIN conditions are load-bearing: e.tenant_id is the session tenant,
    g.tenant_id = e.tenant_id so a grant issued under another tenant cannot
    follow the character here. sessions_valid_after is the later of the
    registry column and character_session_revocations (P5-03) — Postgres
    GREATEST is NULL-hostile, so the CASE is required. The allowlist EXISTS
    is in the same statement so the middleware does not take a second round
    trip to learn whether the re-check is active.

    Uses a 5 s pool checkout so a drained pool fails the gate quickly
    instead of blocking the event loop for the pool's full wait."""
    with connect_unscoped(timeout=5.0) as conn:
        rows = conn.execute(
            "SELECT g.tool_key, "
            "CASE "
            "  WHEN e.sessions_valid_after IS NULL THEN r.sessions_valid_after "
            "  WHEN r.sessions_valid_after IS NULL THEN e.sessions_valid_after "
            "  ELSE GREATEST(e.sessions_valid_after, r.sessions_valid_after) "
            "END, "
            "e.corporation_id, e.alliance_id, e.affiliation_checked_at, "
            "e.access_suspended, "
            "EXISTS (SELECT 1 FROM access_allowlist) "
            "FROM tenant_registry_entries e "
            "LEFT JOIN tool_grants g "
            "  ON g.character_id = e.entry_id "
            " AND g.tenant_id = e.tenant_id "
            "LEFT JOIN character_session_revocations r "
            "  ON r.character_id = e.entry_id "
            "WHERE e.entry_type = 'character' "
            "  AND e.entry_id = ? "
            "  AND e.tenant_id = ?",
            (character_id, tenant_id),
        ).fetchall()
    if not rows:
        return None
    tool_keys = sorted({row[0] for row in rows if row[0] is not None})
    first = rows[0]
    return SessionAuthorization(
        tool_keys=tool_keys,
        sessions_valid_after=first[1],
        corporation_id=first[2],
        alliance_id=first[3],
        affiliation_checked_at=first[4],
        access_suspended=bool(first[5]),
        allowlist_active=bool(first[6]),
    )


def latest_session_revocation(tenant_id: str) -> Optional[datetime]:
    """The newest logout/revocation of any character registered to the tenant
    (largest `sessions_valid_after` of the registry rows and the persistent
    revocation watermarks), or None when nobody ever logged out."""
    with connect_unscoped() as conn:
        row = conn.execute(
            "SELECT GREATEST(MAX(e.sessions_valid_after), MAX(r.sessions_valid_after)) "
            "FROM tenant_registry_entries e "
            "LEFT JOIN character_session_revocations r ON r.character_id = e.entry_id "
            "WHERE e.entry_type = 'character' AND e.tenant_id = ?",
            (tenant_id,),
        ).fetchone()
    return row[0] if row else None


def revoke_sessions_for_character(character_id: int) -> None:
    """Invalidates every still-unexpired session cookie for this character
    by advancing sessions_valid_after on the registry row *and* on the
    persistent character_session_revocations watermark (P5-03). The
    persistent stamp is written even if they are not currently registered,
    so a later add cannot resurrect a cookie issued before this call."""
    with connect_unscoped() as conn:
        _upsert_character_session_revocation(conn, character_id)
        conn.execute(
            "UPDATE tenant_registry_entries SET sessions_valid_after = now() "
            "WHERE entry_type = 'character' AND entry_id = ?",
            (character_id,),
        )


def _iso(value) -> Optional[str]:
    return value.isoformat() if value is not None else None


def list_users_with_grants() -> list[dict]:
    """Returns one dict per registered character - {character_id,
    character_name, tenant_id, tenant_name, tool_keys, corporation_id,
    corporation_name, alliance_id, alliance_name, affiliation_checked_at,
    access_suspended} - tool_keys is the list of currently-granted tool_key
    strings (empty if none yet). Corp/alliance names prefer the allowlist
    cache, then the character's access-request row; otherwise the id is all
    the Admin page has without a live ESI call.
    Admin-UI-only (cross-tenant superadmin - see admin.py's own module
    docstring for why this deliberately reads across every tenant rather
    than being RLS-scoped).

    T3-02 (business-logic audit follow-up, 2026-09-26): tool_grants is
    matched against BOTH character_id AND the character's *current*
    tenant_id, not character_id alone - do_remove_user happens to clean up
    properly on the one path that reaches it today (revoke_all_tool_grants
    alongside remove_tenant_registry_entry), but nothing structural (no FK,
    no trigger) keeps tool_grants.tenant_id in lockstep with a character's
    current tenant_registry_entries.tenant_id in general - a stale row from
    a direct DB edit, a partial restore, or a future code path would
    otherwise resurface in the Admin UI as if it were a real current grant.
    Confirmed no actual privilege gain even before this fix
    (session_authorization's own tenant_id match already prevented that at
    the request-auth layer) - this closes a misleading *display* gap, and
    adds defense-in-depth against tool_grants ever drifting out of sync."""
    with connect_unscoped() as conn:
        users = conn.execute(
            "SELECT tre.entry_id, tre.character_name, tre.tenant_id, t.name, "
            "tre.corporation_id, tre.alliance_id, tre.affiliation_checked_at, "
            "tre.access_suspended, "
            "COALESCE(ac.name, ar.corporation_name), "
            "COALESCE(aa.name, ar.alliance_name) "
            "FROM tenant_registry_entries tre "
            "JOIN tenants t ON t.tenant_id = tre.tenant_id "
            "LEFT JOIN access_allowlist ac "
            "  ON ac.entry_type = 'corporation' AND ac.entry_id = tre.corporation_id "
            "LEFT JOIN access_allowlist aa "
            "  ON aa.entry_type = 'alliance' AND aa.entry_id = tre.alliance_id "
            "LEFT JOIN access_requests ar ON ar.character_id = tre.entry_id "
            "WHERE tre.entry_type = 'character' ORDER BY tre.entry_id"
        ).fetchall()
        grants = conn.execute("SELECT character_id, tool_key, tenant_id FROM tool_grants").fetchall()
    current_tenant_by_character = {row[0]: str(row[2]) for row in users}
    grants_by_character: dict[int, list[str]] = {}
    for character_id, tool_key, grant_tenant_id in grants:
        if str(grant_tenant_id) != current_tenant_by_character.get(character_id):
            continue  # orphaned - granted under a tenant this character no longer belongs to
        grants_by_character.setdefault(character_id, []).append(tool_key)
    return [
        {
            "character_id": character_id, "character_name": character_name,
            "tenant_id": str(tenant_id), "tenant_name": tenant_name,
            "tool_keys": grants_by_character.get(character_id, []),
            "corporation_id": corporation_id, "corporation_name": corporation_name,
            "alliance_id": alliance_id, "alliance_name": alliance_name,
            "affiliation_checked_at": _iso(checked_at),
            "access_suspended": bool(access_suspended),
        }
        for (character_id, character_name, tenant_id, tenant_name,
             corporation_id, alliance_id, checked_at, access_suspended,
             corporation_name, alliance_name) in users
    ]


class RegistryConflict(Exception):
    """approve_access_request refused: the character is already registered,
    or there is no pending request to approve."""


def list_allowlist() -> list[dict]:
    with connect_unscoped() as conn:
        rows = conn.execute(
            "SELECT entry_type, entry_id, name, added_at, added_by_character_id "
            "FROM access_allowlist ORDER BY entry_type, name"
        ).fetchall()
    return [
        {
            "entry_type": entry_type, "entry_id": entry_id, "name": name,
            "added_at": _iso(added_at), "added_by_character_id": added_by,
        }
        for entry_type, entry_id, name, added_at, added_by in rows
    ]


def add_allowlist_entry(entry_type: str, entry_id: int, name: str,
                        added_by_character_id: Optional[int] = None) -> None:
    with connect_unscoped() as conn:
        conn.execute(
            "INSERT INTO access_allowlist (entry_type, entry_id, name, added_by_character_id) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT (entry_type, entry_id) DO UPDATE SET "
            "name = excluded.name, added_at = now(), "
            "added_by_character_id = excluded.added_by_character_id",
            (entry_type, entry_id, name, added_by_character_id),
        )


def remove_allowlist_entry(entry_type: str, entry_id: int) -> bool:
    with connect_unscoped() as conn:
        cur = conn.execute(
            "DELETE FROM access_allowlist WHERE entry_type = ? AND entry_id = ?",
            (entry_type, entry_id),
        )
    return cur.rowcount > 0


def allowlist_is_empty() -> bool:
    with connect_unscoped() as conn:
        row = conn.execute("SELECT NOT EXISTS (SELECT 1 FROM access_allowlist)").fetchone()
    return bool(row[0])


def allowlist_contains(corporation_id: Optional[int], alliance_id: Optional[int]) -> bool:
    """True when either id is on the allowlist. NULL ids never match."""
    with connect_unscoped() as conn:
        row = conn.execute(
            "SELECT EXISTS ("
            "  SELECT 1 FROM access_allowlist "
            "  WHERE (entry_type = 'corporation' AND entry_id = ?) "
            "     OR (entry_type = 'alliance' AND entry_id = ?)"
            ")",
            (corporation_id, alliance_id),
        ).fetchone()
    return bool(row[0])


def get_access_request(character_id: int) -> Optional[dict]:
    with connect_unscoped() as conn:
        row = conn.execute(
            "SELECT character_id, character_name, corporation_id, corporation_name, "
            "alliance_id, alliance_name, status, requested_at, last_login_at, "
            "decided_at, decided_by_character_id "
            "FROM access_requests WHERE character_id = ?",
            (character_id,),
        ).fetchone()
    if row is None:
        return None
    return _access_request_dict(row, no_longer_allowlisted=None)


def upsert_pending_access_request(
    character_id: int, character_name: str, corporation_id: int,
    corporation_name: Optional[str], alliance_id: Optional[int], alliance_name: Optional[str],
) -> None:
    """Insert a pending request, or refresh name/affiliation/last_login_at.
    An existing `rejected` or `approved` status is left alone — a repeat
    login must not clear a rejection or rewrite an approval."""
    with connect_unscoped() as conn:
        conn.execute(
            "INSERT INTO access_requests ("
            "  character_id, character_name, corporation_id, corporation_name, "
            "  alliance_id, alliance_name, status, requested_at, last_login_at"
            ") VALUES (?, ?, ?, ?, ?, ?, 'pending', now(), now()) "
            "ON CONFLICT (character_id) DO UPDATE SET "
            "character_name = excluded.character_name, "
            "corporation_id = excluded.corporation_id, "
            "corporation_name = excluded.corporation_name, "
            "alliance_id = excluded.alliance_id, "
            "alliance_name = excluded.alliance_name, "
            "last_login_at = now()",
            (character_id, character_name, corporation_id, corporation_name, alliance_id, alliance_name),
        )


def _access_request_dict(row, no_longer_allowlisted: Optional[bool]) -> dict:
    (character_id, character_name, corporation_id, corporation_name,
     alliance_id, alliance_name, status, requested_at, last_login_at,
     decided_at, decided_by) = row
    return {
        "character_id": character_id, "character_name": character_name,
        "corporation_id": corporation_id, "corporation_name": corporation_name,
        "alliance_id": alliance_id, "alliance_name": alliance_name,
        "status": status, "requested_at": _iso(requested_at),
        "last_login_at": _iso(last_login_at), "decided_at": _iso(decided_at),
        "decided_by_character_id": decided_by,
        "no_longer_allowlisted": no_longer_allowlisted,
    }


def list_access_requests(status: Optional[str] = None) -> list[dict]:
    """`no_longer_allowlisted` is true when neither the request's corporation
    nor its alliance is currently on the allowlist (decision A: removing an
    entry leaves the request open and flagged)."""
    with connect_unscoped() as conn:
        rows = conn.execute(
            "SELECT r.character_id, r.character_name, r.corporation_id, r.corporation_name, "
            "r.alliance_id, r.alliance_name, r.status, r.requested_at, r.last_login_at, "
            "r.decided_at, r.decided_by_character_id, "
            "NOT EXISTS ("
            "  SELECT 1 FROM access_allowlist a "
            "  WHERE (a.entry_type = 'corporation' AND a.entry_id = r.corporation_id) "
            "     OR (a.entry_type = 'alliance' AND a.entry_id = r.alliance_id)"
            ") "
            "FROM access_requests r "
            "WHERE (?::text IS NULL OR r.status = ?) "
            "ORDER BY r.requested_at",
            (status, status),
        ).fetchall()
    return [_access_request_dict(row[:11], row[11]) for row in rows]


def count_pending_access_requests() -> int:
    with connect_unscoped() as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM access_requests WHERE status = 'pending'"
        ).fetchone()
    return int(row[0])


def reject_access_request(character_id: int, decided_by_character_id: Optional[int]) -> bool:
    """Marks a pending request rejected. Returns False when there was no
    pending row (already rejected/approved, or never requested)."""
    with connect_unscoped() as conn:
        cur = conn.execute(
            "UPDATE access_requests SET status = 'rejected', decided_at = now(), "
            "decided_by_character_id = ? "
            "WHERE character_id = ? AND status = 'pending'",
            (decided_by_character_id, character_id),
        )
    return cur.rowcount > 0


def delete_access_request(character_id: int) -> bool:
    """Deletes the row in any status. Deleting a rejection is what lets that
    character request access again."""
    with connect_unscoped() as conn:
        cur = conn.execute(
            "DELETE FROM access_requests WHERE character_id = ?",
            (character_id,),
        )
    return cur.rowcount > 0


def approve_access_request(character_id: int, tool_keys: list[str],
                           decided_by_character_id: Optional[int]) -> str:
    """One transaction: tenant + registry (with the request's affiliation,
    affiliation_checked_at = now(), not suspended) + tool grants + mark the
    request approved. Raises RegistryConflict when the character is already
    registered or the request is not pending. A failure while inserting
    grants rolls the tenant and registry row back with the request."""
    tool_keys = list(dict.fromkeys(tool_keys))
    with connect_unscoped() as conn:
        existing = conn.execute(
            "SELECT 1 FROM tenant_registry_entries "
            "WHERE entry_type = 'character' AND entry_id = ?",
            (character_id,),
        ).fetchone()
        if existing is not None:
            raise RegistryConflict(f"Character {character_id} is already registered.")
        req = conn.execute(
            "SELECT character_name, corporation_id, alliance_id, status "
            "FROM access_requests WHERE character_id = ?",
            (character_id,),
        ).fetchone()
        if req is None or req[3] != "pending":
            raise RegistryConflict(f"No pending access request for character {character_id}.")
        character_name, corporation_id, alliance_id, _status = req
        tenant_row = conn.execute(
            "INSERT INTO tenants (name) VALUES (?) RETURNING tenant_id",
            (character_name,),
        ).fetchone()
        tenant_id = str(tenant_row[0])
        conn.execute(
            "INSERT INTO tenant_registry_entries ("
            "  entry_type, entry_id, tenant_id, character_name, "
            "  corporation_id, alliance_id, affiliation_checked_at, access_suspended"
            ") VALUES ('character', ?, ?, ?, ?, ?, now(), false)",
            (character_id, tenant_id, character_name, corporation_id, alliance_id),
        )
        for tool_key in tool_keys:
            conn.execute(
                "INSERT INTO tool_grants (character_id, tool_key, tenant_id) VALUES (?, ?, ?)",
                (character_id, tool_key, tenant_id),
            )
        conn.execute(
            "UPDATE access_requests SET status = 'approved', decided_at = now(), "
            "decided_by_character_id = ? WHERE character_id = ?",
            (decided_by_character_id, character_id),
        )
    return tenant_id


def get_registry_affiliation(character_id: int) -> Optional[dict]:
    """Affiliation columns for one registered character, or None when they
    are not registered. Used by the re-check; not a request-path read
    (that stays session_authorization)."""
    with connect_unscoped() as conn:
        row = conn.execute(
            "SELECT corporation_id, alliance_id, affiliation_checked_at, access_suspended "
            "FROM tenant_registry_entries "
            "WHERE entry_type = 'character' AND entry_id = ?",
            (character_id,),
        ).fetchone()
    if row is None:
        return None
    return {
        "corporation_id": row[0],
        "alliance_id": row[1],
        "affiliation_checked_at": row[2],
        "access_suspended": bool(row[3]),
    }


def update_registry_affiliation(character_id: int, corporation_id: Optional[int],
                                alliance_id: Optional[int], suspended: bool,
                                *, touch_checked_at: bool = True) -> None:
    """Writes the registry affiliation. `touch_checked_at=False` leaves
    affiliation_checked_at alone so an ESI failure does not reset the 7-day
    staleness clock or the 6-hour re-check window."""
    with connect_unscoped() as conn:
        if touch_checked_at:
            conn.execute(
                "UPDATE tenant_registry_entries SET "
                "corporation_id = ?, alliance_id = ?, access_suspended = ?, "
                "affiliation_checked_at = now() "
                "WHERE entry_type = 'character' AND entry_id = ?",
                (corporation_id, alliance_id, suspended, character_id),
            )
        else:
            conn.execute(
                "UPDATE tenant_registry_entries SET "
                "corporation_id = ?, alliance_id = ?, access_suspended = ? "
                "WHERE entry_type = 'character' AND entry_id = ?",
                (corporation_id, alliance_id, suspended, character_id),
            )


# --------------------------------------------------------------- error log
# Caps unbounded growth - same "prune down to a fixed count" shape as
# backup.py's MAX_BACKUPS, just row-count-based here since there's no
# natural per-item identity to dedupe on beyond raw volume. The cap is per
# tenant (rows without a tenant form their own group) so one noisy tenant
# cannot push out everyone else's reports; the global cap is the backstop.
MAX_ERROR_LOG_ROWS = 5000
MAX_ERROR_LOG_ROWS_PER_TENANT = 500
# A tenant is pruned only once it is this far over its cap, so most inserts
# cost one small COUNT and no DELETE.
ERROR_LOG_PRUNE_SLACK = 50


def log_error(source: str, message: str, detail: Optional[str], path: Optional[str]) -> None:
    """Records one frontend-reported (or backend-caught) error - unscoped,
    same reasoning as tool_grants/tenants (see docs/observability_schema.sql's
    own comment): this is inherently a cross-tenant operator concern (the
    Admin tool's own "Recent Errors" section reads across every tenant), not
    a per-tenant record. Tags the *current* ambient tenant_id (whichever
    tenant's request this happened during) as a plain informational column,
    not an RLS-scoping one - get_current_tenant() returns None outside any
    request context (shouldn't happen in practice, but never raise over a
    missing tenant while trying to log an unrelated error).

    Retention: keeps the newest MAX_ERROR_LOG_ROWS_PER_TENANT rows of this
    tenant (NULL tenant = its own group), then the newest MAX_ERROR_LOG_ROWS
    overall."""
    tenant_id = get_current_tenant()
    with connect_unscoped() as conn:
        conn.execute(
            "INSERT INTO error_log (tenant_id, source, message, detail, path) VALUES (?, ?, ?, ?, ?)",
            (tenant_id, source, message, detail, path),
        )
        (tenant_count,) = conn.execute(
            "SELECT count(*) FROM error_log WHERE tenant_id IS NOT DISTINCT FROM ?::uuid",
            (tenant_id,),
        ).fetchone()
        if tenant_count > MAX_ERROR_LOG_ROWS_PER_TENANT + ERROR_LOG_PRUNE_SLACK:
            conn.execute(
                "DELETE FROM error_log WHERE tenant_id IS NOT DISTINCT FROM ?::uuid AND id NOT IN "
                "(SELECT id FROM error_log WHERE tenant_id IS NOT DISTINCT FROM ?::uuid "
                "ORDER BY created_at DESC, id DESC LIMIT ?)",
                (tenant_id, tenant_id, MAX_ERROR_LOG_ROWS_PER_TENANT),
            )
        (total,) = conn.execute("SELECT count(*) FROM error_log").fetchone()
        if total > MAX_ERROR_LOG_ROWS:
            conn.execute(
                "DELETE FROM error_log WHERE id NOT IN "
                "(SELECT id FROM error_log ORDER BY created_at DESC, id DESC LIMIT ?)",
                (MAX_ERROR_LOG_ROWS,),
            )


def list_errors(limit: int = 200) -> list[dict]:
    """Most recent errors first, across every tenant - Admin-UI-only (cross-
    tenant superadmin, same as list_users_with_grants)."""
    with connect_unscoped() as conn:
        rows = conn.execute(
            "SELECT id, tenant_id, source, message, detail, path, created_at FROM error_log "
            "ORDER BY created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [
        {
            "id": row_id, "tenant_id": str(tenant_id) if tenant_id else None,
            "source": source, "message": message, "detail": detail, "path": path,
            "created_at": str(created_at) if created_at else None,
        }
        for row_id, tenant_id, source, message, detail, path, created_at in rows
    ]


# ------------------------------------------------------------ tenant settings
def save_tenant_settings(scope: str, updates: dict) -> None:
    """Merges `updates` into the current tenant's stored overrides for
    `scope` ('trading'/'production') - same "later save wins per-key,
    doesn't clobber unrelated keys" semantics config.yaml's old
    data[key] = value loop had, now via Postgres's `||` JSONB merge
    operator. Caller (do_update_settings) is responsible for validating
    `updates` first - this never raises on a bad value, it assumes that's
    already been checked."""
    with connect() as conn:
        conn.execute(
            "INSERT INTO tenant_settings (scope, overrides) VALUES (?, ?) "
            "ON CONFLICT(tenant_id, scope) DO UPDATE SET overrides = tenant_settings.overrides || excluded.overrides",
            (scope, Jsonb(updates)),
        )


def remove_tenant_settings_keys(scope: str, keys: list[str]) -> None:
    """Deletes `keys` from the current tenant's stored overrides for `scope`
    (JSONB `-`), leaving every other key in place. A missing row or key is a
    no-op."""
    if not keys:
        return
    with connect() as conn:
        conn.execute(
            "UPDATE tenant_settings SET overrides = overrides - ?::text[] WHERE scope = ?",
            (list(keys), scope),
        )


def load_tenant_settings(scope: str) -> dict:
    """Returns the current tenant's stored overrides dict for `scope`, or
    {} if nothing has been saved yet."""
    with connect() as conn:
        row = conn.execute("SELECT overrides FROM tenant_settings WHERE scope = ?", (scope,)).fetchone()
    return row[0] if row else {}


# -------------------------------------------------------------- tenant tokens
def save_tenant_token(role: str, record: dict) -> None:
    """Upserts one OAuth token record (see auth.py's TokenRecord/asdict) for
    `role` under the current tenant. The row stores the record encrypted
    (`token_crypto`); a missing key raises `TokenKeyError` before anything is
    written.

    Commits on its own connection, never inside a caller's batch_session()
    (confirmed real incident 2026-10-03): a token refreshed during an ESI
    owner sync used to be saved inside that owner's still-open batch. The
    row stayed locked and other connections kept reading the old, expired
    record until the batch committed, so a second thread needing the same
    token refreshed it again and blocked on the row lock while holding
    TokenManager's per-role lock - a deadlock Postgres cannot see, broken
    only by idle_in_transaction_session_timeout after 5 minutes. A batch
    rollback also discarded the new record, and with it EVE's rotated
    refresh token."""
    tenant_id = _tenant_id_var.get()
    if tenant_id is None:
        raise RuntimeError("save_tenant_token called with no current tenant set")
    stored = token_crypto.encrypt_record(tenant_id, role, record)
    with connect_own_transaction() as conn:
        conn.execute(
            "INSERT INTO tenant_tokens (role, record) VALUES (?, ?) "
            "ON CONFLICT(tenant_id, role) DO UPDATE SET record = excluded.record",
            (role, Jsonb(stored)),
        )


def load_all_tenant_tokens() -> dict[str, dict]:
    """Returns {role: record} for every token stored under the current
    tenant - TokenManager always operates on its whole store at once (same
    "read everything in one go" shape its old file-based _load() had), not
    a single role in isolation. Ordered by role so a later listing sees a
    stable first-seen order.

    Fails closed: a plaintext, undecryptable or misplaced row raises
    `token_crypto.TokenCryptoError` instead of being skipped (a skipped token
    looks like "never authorized" and the user's re-login would overwrite
    the row)."""
    rows = tenant_token_rows()
    return {
        role: token_crypto.decrypt_record(tenant_id, role, record)
        for role, record, tenant_id in rows
    }


def tenant_token_rows() -> list[tuple[str, object, str]]:
    """Raw `(role, stored_value, tenant_id)` rows of the current tenant, still
    encrypted. For `token_maintenance` and load_all_tenant_tokens only."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT role, record, tenant_id::text FROM tenant_tokens ORDER BY role"
        ).fetchall()
    return [(role, record, tid) for role, record, tid in rows]


def replace_tenant_token_row(role: str, old_value: object, new_value: dict) -> bool:
    """Swaps one stored value only if the row still holds `old_value` (a
    parallel refresh must not be overwritten). True when the row changed."""
    with connect_own_transaction() as conn:
        return conn.execute(
            "UPDATE tenant_tokens SET record = ? WHERE role = ? AND record = ?",
            (Jsonb(new_value), role, Jsonb(old_value)),
        ).rowcount > 0


def delete_tenant_token(role: str) -> None:
    """Idempotent - deleting a role with no stored row is a no-op, not an
    error, so callers never need to check existence first."""
    with connect() as conn:
        conn.execute("DELETE FROM tenant_tokens WHERE role = ?", (role,))


def delete_all_tenant_tokens() -> int:
    """Deletes every token row of the current tenant (committed on its own
    connection so it is final before anything else happens). Returns the
    number of rows removed."""
    with connect_own_transaction() as conn:
        return conn.execute("DELETE FROM tenant_tokens").rowcount


# --------------------------------------------------------------------- writes
def upsert_shortlist(items: Iterable[ShortlistItem]) -> None:
    with connect() as conn:
        conn.executemany(
            "INSERT INTO shortlist (item_id, item, category, volume_m3, active, meta_level) VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(tenant_id, item_id) DO UPDATE SET item=excluded.item, category=excluded.category, "
            "volume_m3=excluded.volume_m3, active=excluded.active, "
            "meta_level=COALESCE(excluded.meta_level, shortlist.meta_level)",
            [(i.item_id, i.item, i.category, i.volume_m3, int(i.active), i.meta_level) for i in items],
        )


def deactivate_shortlist_items(item_ids: Iterable[int]) -> None:
    """Sets active=0 for the given item_ids - used by
    actions.do_refresh_and_prune_candidates to drop shortlist items that no
    longer clear the Import/Already-ordered bar, without deleting their
    shortlist_snapshot history."""
    item_ids = list(item_ids)
    if not item_ids:
        return
    with connect() as conn:
        conn.executemany("UPDATE shortlist SET active = 0 WHERE item_id = ?", [(i,) for i in item_ids])


def activate_shortlist_items(item_ids: Iterable[int]) -> None:
    """Sets active=1 for the given item_ids - GitHub issue #35's
    reactivation counterpart to deactivate_shortlist_items above. Before
    this existed, an item deactivated once (skip-streak grace period, or
    the shortlist-size cap) stayed inactive forever even if its economics
    later recovered: shortlist._decision short-circuits to "Inactive"
    whenever active=False, without ever re-checking the real numbers -
    confirmed live (2026-08-21) against several Booster/Drugs items sitting
    inactive with 100%+ margins."""
    item_ids = list(item_ids)
    if not item_ids:
        return
    with connect() as conn:
        conn.executemany("UPDATE shortlist SET active = 1 WHERE item_id = ?", [(i,) for i in item_ids])


def get_shortlist_skip_since() -> dict[int, str]:
    """Returns {item_id: skip_since (ISO timestamp of when its current
    unbroken Skip streak started)} for every item currently mid-streak."""
    with connect() as conn:
        rows = conn.execute("SELECT item_id, skip_since FROM shortlist_skip_streak").fetchall()
    return {item_id: skip_since for item_id, skip_since in rows}


def start_shortlist_skip_streak(item_ids: Iterable[int], since: str) -> None:
    """Records `since` as the start of a Skip streak for each item_id that
    doesn't already have one in progress (DO NOTHING preserves the original
    streak start - a later Skip evaluation must not keep pushing it out)."""
    item_ids = list(item_ids)
    if not item_ids:
        return
    with connect() as conn:
        conn.executemany(
            "INSERT INTO shortlist_skip_streak (item_id, skip_since) VALUES (?, ?) "
            "ON CONFLICT(tenant_id, item_id) DO NOTHING",
            [(i, since) for i in item_ids],
        )


def clear_shortlist_skip_streak(item_ids: Iterable[int]) -> None:
    """Removes the in-progress Skip streak for each item_id - called both when
    an item is profitable again (streak broken) and once a streak has actually
    led to deactivation (tracking no longer needed)."""
    item_ids = list(item_ids)
    if not item_ids:
        return
    with connect() as conn:
        conn.executemany("DELETE FROM shortlist_skip_streak WHERE item_id = ?", [(i,) for i in item_ids])


def update_shortlist_meta_levels(meta_levels: dict[int, int]) -> None:
    """Backfills meta_level for shortlist items that don't have one cached yet."""
    with connect() as conn:
        conn.executemany(
            "UPDATE shortlist SET meta_level = ? WHERE item_id = ?",
            [(level, item_id) for item_id, level in meta_levels.items()],
        )


def load_shortlist() -> list[ShortlistItem]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT item_id, item, category, volume_m3, active, meta_level, refreshed_at FROM shortlist"
        ).fetchall()
    return [ShortlistItem(item=r[1], item_id=r[0], category=r[2], volume_m3=r[3], active=bool(r[4]),
                           meta_level=r[5],
                           refreshed_at=r[6].isoformat() if r[6] is not None else None) for r in rows]


def mark_shortlist_refreshed(item_ids: Iterable[int], refreshed_at: str) -> None:
    """Records when cleanup last successfully re-priced each item_id - the
    rotation cursor for _refresh_shortlist_rows (oldest / NULL first)."""
    item_ids = list(item_ids)
    if not item_ids:
        return
    with connect() as conn:
        conn.executemany(
            "UPDATE shortlist SET refreshed_at = ? WHERE item_id = ?",
            [(refreshed_at, i) for i in item_ids],
        )


_SHORTLIST_SNAPSHOT_INSERT = (
    "INSERT INTO shortlist_snapshot (run_ts, item_id, item, category, landed_cost, net_sell, "
    "sell_volume, own_orders_remaining, profit_per_unit, margin, profit_per_m3, decision, active, "
    "volume_m3, jita_sell, import_cost, meta_level, avg_daily_volume, breakeven_buy_price, "
    "avg_daily_isk_volume) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
)


def _shortlist_snapshot_params(rows: list[ShortlistRow], run_ts: str) -> list[tuple]:
    return [(run_ts, r.item_id, r.item, r.category, r.landed_cost, r.net_sell, r.sell_volume,
             r.own_orders_remaining, r.profit_per_unit, r.margin, r.profit_per_m3, r.decision,
             int(r.active), r.volume_m3, r.jita_sell, r.import_cost, r.meta_level,
             r.avg_daily_volume, r.breakeven_buy_price, r.avg_daily_isk_volume) for r in rows]


def replace_shortlist_snapshot_run(rows: list[ShortlistRow], run_ts: str) -> None:
    """Replaces every shortlist_snapshot row for this run_ts (RLS-scoped).

    Cleanup writes the same run_ts after each successful batch so a crash
    mid-job still leaves the Shortlist page with whatever has been priced
    plus carried-forward previous rows, rather than blanking it. The prune
    pass overwrites that same run_ts after same-run deactivations so the
    snapshot the page reads (latest_snapshot = MAX(run_ts)) reflects Inactive.
    Incremental, not a second run_ts. Earlier run_ts values stay as history.
    """
    with connect() as conn:
        conn.execute("DELETE FROM shortlist_snapshot WHERE run_ts = ?", (run_ts,))
        if rows:
            conn.executemany(_SHORTLIST_SNAPSHOT_INSERT, _shortlist_snapshot_params(rows, run_ts))


def _snapshot_na_none(value):
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    return value


def _snapshot_opt_float(value) -> Optional[float]:
    value = _snapshot_na_none(value)
    return None if value is None else float(value)


def _snapshot_opt_int(value) -> Optional[int]:
    value = _snapshot_na_none(value)
    return None if value is None else int(value)


def load_latest_shortlist_rows() -> list[ShortlistRow]:
    """ShortlistRow view of latest_snapshot() - used to carry forward
    last-known-good prices for cleanup batches that fail this run, so a
    skipped item is not rewritten as 'No market data' (which would wrongly
    start a skip-deactivation streak)."""
    df = latest_snapshot()
    if df.empty:
        return []
    rows: list[ShortlistRow] = []
    for rec in df.to_dict("records"):
        item_id = _snapshot_opt_int(rec.get("item_id"))
        if item_id is None:
            continue
        rows.append(ShortlistRow(
            item=rec.get("item") or "",
            category=rec.get("category") or "",
            landed_cost=_snapshot_opt_float(rec.get("landed_cost")),
            net_sell=_snapshot_opt_float(rec.get("net_sell")),
            sell_volume=_snapshot_opt_float(rec.get("sell_volume")),
            own_orders_remaining=float(rec.get("own_orders_remaining") or 0),
            profit_per_unit=_snapshot_opt_float(rec.get("profit_per_unit")),
            margin=_snapshot_opt_float(rec.get("margin")),
            profit_per_m3=_snapshot_opt_float(rec.get("profit_per_m3")),
            decision=rec.get("decision") or "",
            active=bool(rec.get("active")),
            item_id=item_id,
            volume_m3=float(rec.get("volume_m3") or 0),
            jita_sell=_snapshot_opt_float(rec.get("jita_sell")),
            import_cost=_snapshot_opt_float(rec.get("import_cost")),
            meta_level=_snapshot_opt_int(rec.get("meta_level")),
            avg_daily_volume=_snapshot_opt_float(rec.get("avg_daily_volume")),
            avg_daily_isk_volume=_snapshot_opt_float(rec.get("avg_daily_isk_volume")),
            breakeven_buy_price=_snapshot_opt_float(rec.get("breakeven_buy_price")),
        ))
    return rows


def update_snapshot_categories(categories: dict[int, str]) -> None:
    """Patches `category` on the *latest* shortlist_snapshot row for each
    item_id in `categories` (GitHub issue #5). The Shortlist page renders
    latest_snapshot(), a frozen copy taken at the last do_refresh_shortlist
    run - shortlist.category (the live, editable value do_recategorize_
    shortlist actually updates) isn't what's on screen. Without this, a
    category fix is invisible until the next full ESI refresh, which needs a
    logged-in seller character and can be hours away - confirmed real cause
    of issue #5 reopening twice after the categorization logic itself was
    already fixed (commit f92b5b8)."""
    if not categories:
        return
    with connect() as conn:
        run_ts = conn.execute("SELECT MAX(run_ts) FROM shortlist_snapshot").fetchone()[0]
        if not run_ts:
            return
        conn.executemany(
            "UPDATE shortlist_snapshot SET category = ? WHERE run_ts = ? AND item_id = ?",
            [(category, run_ts, item_id) for item_id, category in categories.items()],
        )


def save_candidate_universe(candidates: list[Candidate], run_ts: str, table: str = "candidate_universe") -> None:
    # These tables are read in full (storage.read_table, no run_ts filter) as
    # a "current state" snapshot, not as append-only history - replace the
    # contents on every run instead of accumulating duplicates forever.
    assert table in ("candidate_universe", "focused_candidates")
    with connect() as conn:
        conn.execute(f"DELETE FROM {table}")
        conn.executemany(
            f"INSERT INTO {table} (run_ts, item, type_id, volume_m3, category, market_group_path, meta_level) "
            "VALUES (?,?,?,?,?,?,?)",
            [(run_ts, c.item, c.type_id, c.volume_m3, c.category, c.market_group_path, c.meta_level)
             for c in candidates],
        )


def save_new_candidates(results: list[NewCandidateResult], run_ts: str) -> None:
    with connect() as conn:
        conn.executemany(
            "INSERT INTO new_candidates (run_ts, item, category, type_id, volume_m3, paired_days, "
            "profitable_days, hit_rate, latest_margin, best_margin, avg_profit_m3, avg_sell_movement, "
            "score, recommendation, add_flag, meta_level) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [(run_ts, r.item, r.category, r.type_id, r.volume_m3, r.paired_days, r.profitable_days,
              r.hit_rate, r.latest_margin, r.best_margin, r.avg_profit_m3, r.avg_sell_movement,
              r.score, r.recommendation, int(r.add), r.meta_level) for r in results],
        )


# Runs of new_candidates kept per tenant. Every reader uses only the newest
# run (read_latest_new_candidates); older ones are kept a little while for
# manual inspection, not read by the app.
NEW_CANDIDATES_KEEP_RUNS = 30


def prune_new_candidates(keep_runs: int = NEW_CANDIDATES_KEEP_RUNS) -> int:
    """Deletes every run of this tenant's new_candidates except the newest
    `keep_runs`; returns the number of rows deleted. Each Search run used to
    append ~280 rows forever - 1.85M rows / 337 MB on the Default tenant by
    2026-10-03."""
    with connect() as conn:
        cur = conn.execute(
            "DELETE FROM new_candidates WHERE run_ts < ("
            "  SELECT min(run_ts) FROM ("
            "    SELECT DISTINCT run_ts FROM new_candidates ORDER BY run_ts DESC LIMIT ?"
            "  ) newest"
            ")",
            (keep_runs,),
        )
        return cur.rowcount


def save_goonmetrics_history(points) -> None:
    points = list(points)
    if not points:
        return
    with connect() as conn:
        conn.executemany(
            "INSERT INTO goonmetrics_history VALUES (?,?,?,?,?,?,?,?) "
            "ON CONFLICT(region_id, type_id, date) DO UPDATE SET "
            "min_price=excluded.min_price, max_price=excluded.max_price, avg_price=excluded.avg_price, "
            "movement=excluded.movement, num_orders=excluded.num_orders",
            [(p.region_id, p.type_id, p.date, p.min_price, p.max_price, p.avg_price,
              p.movement, p.num_orders) for p in points],
        )


# --------------------------------------------------------- Production: SDE cache
def replace_sde_data(
    types: list[tuple], groups: list[tuple], market_groups: list[tuple],
    blueprint_time: list[tuple], blueprint_materials: list[tuple], blueprint_products: list[tuple],
    invention_probability: list[tuple] = (), solar_systems: list[tuple] = (),
    stations: list[tuple] = (), categories: list[tuple] = (), type_slots: list[tuple] = (),
    regions: list[tuple] = (), type_equivalents: list[tuple] = (),
    type_materials: list[tuple] = (), blueprint_skills: list[tuple] = (),
    skill_requirements: list[tuple] = (), skill_meta: list[tuple] = (),
    pi_schematics: list[tuple] = (), pi_schematic_types: list[tuple] = (),
    pi_schematic_pins: list[tuple] = (), pi_type_attributes: list[tuple] = (),
    pi_planets: list[tuple] = (), npc_corporations: list[tuple] = (),
) -> None:
    """Wholesale-replaces the SDE cache tables (each refresh reflects one Fuzzwork
    dump snapshot, not an incremental merge - stale rows from a previous CCP
    patch would otherwise linger).

    `type_materials` is `invTypeMaterials.csv` (type_id, material_type_id,
    quantity-per-portion) - GitHub issue #90's "Ore & Minerals" feature,
    serves both the ore/ice reprocessing path and the scrapmetal path (both
    are "type -> material yield" lookups against this same SDE table, see
    eve_trader/refining/engine.py). `types` rows now carry a 9th
    `portion_size` element (same issue - exact whole-portion reprocessing
    rounding, not a continuous approximation).

    `blueprint_skills` is `industryActivitySkills.csv` (blueprint_type_id,
    activity_id, skill_type_id, level) - which skill(s) a blueprint's activity
    requires, used by production/engine.py's job-time skill bonus (see
    get_blueprint_skills, constants.SPECIALIST_TIME_SKILLS) to tell whether a
    blueprint's own "specialist" skill (e.g. Molecular Engineering) applies on
    top of the universal Industry/Advanced Industry/Reactions bonus.

    `skill_requirements` (type_id, skill_id, level) and `skill_meta`
    (skill_id, rank, primary_attribute, secondary_attribute) come from
    `dgmTypeAttributes.csv`, filtered while parsing (see production/sde.py) -
    Character Management's skill catalogue, doctrine skill check and skill
    planner (docs/CHARACTER_MANAGEMENT_PLAN.md R7).

    `pi_*` are the PI tool's tables (docs/pi_schema.sql): schematics and their
    inputs/outputs/allowed pins, PI dogma attributes (+ basePrice as pseudo
    attribute -1) and every planet of the 8 PI planet types (~68k rows).

    `stations` rows are (station_id, solar_system_id, name, corporation_id);
    a 3-tuple leaves the owner corporation NULL. `npc_corporations` is
    (corporation_id, faction_id) from crpNPCCorporations.csv - both feed the
    standings part of the broker fee (eve_trader/fee_skills.py)."""
    stations = [tuple(r) + (None,) * (4 - len(r)) for r in stations]
    with connect() as conn:
        conn.execute("DELETE FROM sde_pi_schematics")
        conn.execute("DELETE FROM sde_pi_schematic_types")
        conn.execute("DELETE FROM sde_pi_schematic_pins")
        conn.execute("DELETE FROM sde_pi_type_attributes")
        conn.execute("DELETE FROM sde_pi_planets")
        conn.executemany("INSERT INTO sde_pi_schematics VALUES (?,?,?)", pi_schematics)
        conn.executemany("INSERT INTO sde_pi_schematic_types VALUES (?,?,?,?)", pi_schematic_types)
        conn.executemany("INSERT INTO sde_pi_schematic_pins VALUES (?,?)", pi_schematic_pins)
        conn.executemany("INSERT INTO sde_pi_type_attributes VALUES (?,?,?)", pi_type_attributes)
        conn.executemany("INSERT INTO sde_pi_planets VALUES (?,?,?,?,?)", pi_planets)
        conn.execute("DELETE FROM sde_types")
        conn.execute("DELETE FROM sde_groups")
        conn.execute("DELETE FROM sde_market_groups")
        conn.execute("DELETE FROM sde_blueprint_time")
        conn.execute("DELETE FROM sde_blueprint_materials")
        conn.execute("DELETE FROM sde_blueprint_products")
        conn.execute("DELETE FROM sde_invention_probability")
        conn.execute("DELETE FROM sde_solar_systems")
        conn.execute("DELETE FROM sde_regions")
        conn.execute("DELETE FROM sde_stations")
        conn.execute("DELETE FROM sde_npc_corporations")
        conn.execute("DELETE FROM sde_categories")
        conn.execute("DELETE FROM sde_type_slots")
        conn.execute("DELETE FROM sde_type_equivalents")
        conn.execute("DELETE FROM sde_type_materials")
        conn.execute("DELETE FROM sde_blueprint_skills")
        conn.execute("DELETE FROM sde_skill_requirements")
        conn.execute("DELETE FROM sde_skill_meta")
        conn.executemany("INSERT INTO sde_types VALUES (?,?,?,?,?,?,?,?,?)", types)
        conn.executemany("INSERT INTO sde_groups VALUES (?,?,?)", groups)
        conn.executemany("INSERT INTO sde_market_groups VALUES (?,?,?)", market_groups)
        conn.executemany("INSERT INTO sde_blueprint_time VALUES (?,?,?)", blueprint_time)
        conn.executemany("INSERT INTO sde_blueprint_materials VALUES (?,?,?,?)", blueprint_materials)
        conn.executemany("INSERT INTO sde_blueprint_products VALUES (?,?,?,?)", blueprint_products)
        conn.executemany("INSERT INTO sde_invention_probability VALUES (?,?,?)", invention_probability)
        conn.executemany("INSERT INTO sde_solar_systems VALUES (?,?,?,?)", solar_systems)
        conn.executemany("INSERT INTO sde_regions VALUES (?,?)", regions)
        conn.executemany(
            "INSERT INTO sde_stations (station_id, solar_system_id, station_name, corporation_id) "
            "VALUES (?,?,?,?)", stations)
        conn.executemany("INSERT INTO sde_npc_corporations VALUES (?,?)", npc_corporations)
        conn.executemany("INSERT INTO sde_categories VALUES (?,?)", categories)
        conn.executemany("INSERT INTO sde_type_slots VALUES (?,?)", type_slots)
        conn.executemany("INSERT INTO sde_type_equivalents VALUES (?,?)", type_equivalents)
        conn.executemany("INSERT INTO sde_type_materials VALUES (?,?,?)", type_materials)
        conn.executemany("INSERT INTO sde_blueprint_skills VALUES (?,?,?,?)", blueprint_skills)
        conn.executemany("INSERT INTO sde_skill_requirements VALUES (?,?,?)", skill_requirements)
        conn.executemany("INSERT INTO sde_skill_meta VALUES (?,?,?,?)", skill_meta)
    get_system_security.cache_clear()
    get_sde_type.cache_clear()
    get_type_category.cache_clear()
    get_blueprint_for_product.cache_clear()
    get_blueprint_materials.cache_clear()
    get_blueprint_time.cache_clear()
    get_product_quantity.cache_clear()
    find_invention_recipe_candidates_by_product_type_id.cache_clear()
    get_station_ids_in_system.cache_clear()
    get_station_ids_in_region.cache_clear()
    get_type_slot.cache_clear()
    _sde_equivalence_class_map.cache_clear()
    from .doctrine import equivalents as doctrine_equivalents  # lazy: doctrine imports storage
    doctrine_equivalents.invalidate()
    get_type_materials.cache_clear()
    get_invention_recipe.cache_clear()
    get_blueprint_skills.cache_clear()
    unrefined_type_ids.cache_clear()
    # The PI tool's StaticData and design caches (docs/PI_TECHNICAL_DESIGN.md
    # P-11). Imported lazily: pi.static imports storage.
    from .pi import static as pi_static
    pi_static.invalidate()


SDE_TABLES = (
    "sde_types", "sde_groups", "sde_market_groups", "sde_blueprint_time",
    "sde_blueprint_materials", "sde_blueprint_products", "sde_invention_probability",
    "sde_blueprint_skills",
    "sde_solar_systems", "sde_regions", "sde_stations", "sde_npc_corporations",
    "sde_categories", "sde_type_slots",
    "sde_type_equivalents", "sde_type_materials",
    "sde_skill_requirements", "sde_skill_meta",
    "sde_pi_schematics", "sde_pi_schematic_types", "sde_pi_schematic_pins",
    "sde_pi_type_attributes", "sde_pi_planets",
)

# Every sde_* table is diffed row-by-row (see get_sde_snapshot_for_diff).
# sde_pi_planets too, but sde_diff caps its output lists - a first refresh
# after deploying the PI tool would otherwise list ~68k "new" planets in the
# Admin preview (P-12).
_SDE_DIFF_FULL_TABLES = SDE_TABLES


def sde_row_counts() -> dict[str, int]:
    with connect() as conn:
        return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in SDE_TABLES}


def get_sde_snapshot_for_diff() -> dict:
    """Current sde_* cache as the preview diff's 'old' side. Full rows for
    every table in SDE_TABLES. Separate from get_sde_type and the other
    per-id caches, which stay unchanged."""
    with connect() as conn:
        return {
            table: [tuple(row) for row in conn.execute(f"SELECT * FROM {table}").fetchall()]
            for table in _SDE_DIFF_FULL_TABLES
        }


def set_sde_refresh_state(refreshed_at: str, dump_etag: Optional[str],
                          trading_inputs_changed_at: Optional[str] = None) -> None:
    """Records when refresh_sde() last completed and the Fuzzwork dump's ETag
    at that moment - see sde_refresh_state's schema comment.
    `trading_inputs_changed_at` is only written when given; None keeps the
    stored value (an apply that changed nothing Trading reads)."""
    with connect() as conn:
        conn.execute(
            "INSERT INTO sde_refresh_state (id, refreshed_at, dump_etag, trading_inputs_changed_at) "
            "VALUES (1, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET refreshed_at = excluded.refreshed_at, dump_etag = excluded.dump_etag, "
            "trading_inputs_changed_at = COALESCE(excluded.trading_inputs_changed_at, "
            "sde_refresh_state.trading_inputs_changed_at)",
            (refreshed_at, dump_etag, trading_inputs_changed_at),
        )


def set_sde_remote_check(remote_etag: str, checked_at: str) -> None:
    """Records the remote dump's ETag seen by the daily freshness check job.
    Updates the existing row only: before the first apply there is nothing
    to compare the remote ETag with."""
    with connect() as conn:
        conn.execute(
            "UPDATE sde_refresh_state SET remote_etag = ?, remote_checked_at = ? WHERE id = 1",
            (remote_etag, checked_at),
        )


def get_sde_remote_check() -> Optional[tuple[Optional[str], Optional[str]]]:
    """(remote_etag, remote_checked_at) stored by the freshness check job, or
    None while the SDE has never been applied."""
    with connect() as conn:
        row = conn.execute("SELECT remote_etag, remote_checked_at FROM sde_refresh_state WHERE id = 1").fetchone()
    return (row[0], row[1]) if row else None


def get_sde_trading_inputs_changed_at() -> Optional[str]:
    """When an SDE apply last changed data Trading's candidate universe is
    built from (see production/sde.py's apply_sde), or None if never."""
    with connect() as conn:
        row = conn.execute("SELECT trading_inputs_changed_at FROM sde_refresh_state WHERE id = 1").fetchone()
    return row[0] if row and row[0] else None


def load_sde_trading_universe_inputs() -> dict[str, list[tuple]]:
    """Current sde_types/sde_groups/sde_market_groups/sde_categories rows in
    the shape FetchedSde holds them, limited to the columns Trading's
    candidate universe reads - compared against a fetched dump by
    production/sde.py's apply_sde before it overwrites them."""
    with connect() as conn:
        return {
            "types": [tuple(r) for r in conn.execute(
                "SELECT type_id, group_id, type_name, volume, published, market_group_id, meta_level "
                "FROM sde_types").fetchall()],
            "groups": [tuple(r) for r in conn.execute(
                "SELECT group_id, category_id, group_name FROM sde_groups").fetchall()],
            "market_groups": [tuple(r) for r in conn.execute(
                "SELECT market_group_id, parent_group_id, market_group_name FROM sde_market_groups").fetchall()],
            "categories": [tuple(r) for r in conn.execute(
                "SELECT category_id, category_name FROM sde_categories").fetchall()],
        }


def get_sde_refresh_state() -> Optional[tuple[str, Optional[str]]]:
    """Returns (refreshed_at, dump_etag) from the last refresh_sde() call, or
    None if the SDE cache has never been refreshed since this field was
    added."""
    with connect() as conn:
        row = conn.execute("SELECT refreshed_at, dump_etag FROM sde_refresh_state WHERE id = 1").fetchone()
    return tuple(row) if row else None


def get_candidate_universe_built_at() -> Optional[str]:
    """Latest run_ts in candidate_universe - when Trading's "Load Market
    Groups" snapshot was last (re)built (see actions.do_build_universe).
    Compared against get_sde_refresh_state() to warn when the SDE cache has
    moved on since - a new item added to the SDE isn't visible to Trading
    until this snapshot is rebuilt, even though Production's own scans
    (which walk the live SDE cache directly, no snapshot) already see it."""
    with connect() as conn:
        row = conn.execute("SELECT MAX(run_ts) FROM candidate_universe").fetchone()
    return row[0] if row and row[0] else None


def load_sde_category_names() -> dict[int, str]:
    """category_id -> real SDE category name (e.g. 7 -> "Module", 20 ->
    "Implant") - lets candidate_discovery.guess_category show the actual EVE
    category instead of a crude Module-vs-everything-else split."""
    with connect() as conn:
        rows = conn.execute("SELECT category_id, category_name FROM sde_categories").fetchall()
    return {r[0]: r[1] for r in rows}


@lru_cache(maxsize=8)
def get_station_ids_in_system(system_id: int) -> frozenset:
    """Static SDE lookup (see get_sde_type) - station_ids for `system_id`, used
    to check whether an ESI asset's location_id sits in that system (e.g. "is
    this asset in Jita") without a live ESI lookup per station."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT station_id FROM sde_stations WHERE solar_system_id = ?", (system_id,)
        ).fetchall()
    return frozenset(r[0] for r in rows)


def npc_station_owner(station_id: int) -> Optional[dict]:
    """The SDE owner of an NPC station: {station_name, corporation_id,
    faction_id}, either id None when the SDE has no value (applied before the
    column existed, or an NPC corporation without a faction). None when the id
    is not an SDE station at all. Not cached: one read per Settings hint."""
    with connect() as conn:
        row = conn.execute(
            "SELECT s.station_name, s.corporation_id, c.faction_id FROM sde_stations s "
            "LEFT JOIN sde_npc_corporations c ON c.corporation_id = s.corporation_id "
            "WHERE s.station_id = ?", (int(station_id),),
        ).fetchone()
    if row is None:
        return None
    return {
        "station_name": row[0],
        "corporation_id": None if row[1] is None else int(row[1]),
        "faction_id": None if row[2] is None else int(row[2]),
    }


@lru_cache(maxsize=8)
def get_station_ids_in_region(region_id: int) -> frozenset:
    """Static SDE lookup - every NPC station_id in `region_id` (e.g. every
    station in The Forge, not just Jita itself). Confirmed with the user:
    own_orders.py's buyer-side location filter should accept a buy
    anywhere in the region, not just Jita's own solar system - a trader can
    legitimately buy from other Forge stations too."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT s.station_id FROM sde_stations s "
            "JOIN sde_solar_systems sys ON sys.solar_system_id = s.solar_system_id "
            "WHERE sys.region_id = ?", (region_id,),
        ).fetchall()
    return frozenset(r[0] for r in rows)


def load_sde_market_groups() -> list[tuple[int, Optional[int], str]]:
    """Returns (market_group_id, parent_group_id, market_group_name) for every
    cached market group - static data (see production/sde.py), used by
    candidate_discovery.py to build the candidate universe locally instead of
    walking ESI's market-group tree live."""
    with connect() as conn:
        return conn.execute(
            "SELECT market_group_id, parent_group_id, market_group_name FROM sde_market_groups"
        ).fetchall()


def load_sde_types_with_market_group() -> list[tuple[int, str, float, int, Optional[int], Optional[int]]]:
    """Returns (type_id, type_name, volume, market_group_id, meta_level,
    category_id) for every published, market-grouped type - static data, same
    use as load_sde_market_groups(). category_id (via sde_groups) lets
    candidate_discovery.guess_category classify by real SDE data
    (category_id == MODULE_CATEGORY_ID) instead of string-matching "module"/
    "rig" in the item name/market-group path."""
    with connect() as conn:
        return conn.execute(
            "SELECT t.type_id, t.type_name, t.volume, t.market_group_id, t.meta_level, g.category_id "
            "FROM sde_types t JOIN sde_groups g ON g.group_id = t.group_id "
            "WHERE t.published = 1 AND t.market_group_id IS NOT NULL"
        ).fetchall()


def sde_type_names(type_ids: Iterable[int]) -> dict[int, str]:
    """type_id -> type_name for whichever of `type_ids` exist in the local SDE
    cache - used to label a bare type_id list (e.g. Trading's Price History
    type picker) with real item names instead of raw numbers. A type_id with
    no SDE row simply isn't a key in the returned dict, not an error - the
    SDE cache is a subset (published, market-grouped types), so an id from
    another source (goonmetrics_history) can legitimately miss."""
    type_ids = list(type_ids)
    if not type_ids:
        return {}
    placeholders = ",".join("?" * len(type_ids))
    with connect() as conn:
        rows = conn.execute(
            f"SELECT type_id, type_name FROM sde_types WHERE type_id IN ({placeholders})", type_ids
        ).fetchall()
    return {r[0]: r[1] for r in rows}


def load_sde_type_groups() -> dict[int, int]:
    """type_id -> group_id for every SDE type - used by candidate_discovery.
    guess_category to tell Boosters/Drugs (group_id 746) apart from real
    Cyberimplants, which otherwise share category_id 20 "Implant" and can't
    be distinguished from category_id alone. Kept as its own function rather
    than widening load_sde_types_with_market_group()'s tuple shape, since
    that function already has several other callers/tests relying on its
    current shape."""
    with connect() as conn:
        rows = conn.execute("SELECT type_id, group_id FROM sde_types").fetchall()
    return {r[0]: r[1] for r in rows}


@lru_cache(maxsize=32)
def get_system_security(system_id: Optional[int]) -> Optional[float]:
    """Static per-system security status from the local SDE cache (never
    changes in-game, so no need to hit ESI for this) - used to scale rig
    ME/TE bonuses (see production/constants.py rig_security_multiplier).
    Cached: engine.py's recursive build-tree traversal calls this once per
    node (thousands of times for a large plan), but there are only ever 2-3
    distinct system_ids in play per run and the value never changes -
    invalidated by replace_sde_data() in case a fresh SDE import ever did
    change it (extremely rare in practice)."""
    if system_id is None:
        return None
    with connect() as conn:
        row = conn.execute(
            "SELECT security FROM sde_solar_systems WHERE solar_system_id = ?", (system_id,)
        ).fetchone()
    return row[0] if row else None


def get_solar_system_names(system_ids: Iterable[int]) -> dict[int, Optional[str]]:
    """Batched solar_system_id -> SDE name (None for an id the SDE cache does
    not know, e.g. before the first SDE refresh or a wormhole system)."""
    ids = list(dict.fromkeys(int(i) for i in system_ids))
    if not ids:
        return {}
    placeholders = ",".join("?" * len(ids))
    with connect() as conn:
        rows = conn.execute(
            f"SELECT solar_system_id, solar_system_name FROM sde_solar_systems "
            f"WHERE solar_system_id IN ({placeholders})",
            ids,
        ).fetchall()
    found = {int(r[0]): r[1] for r in rows}
    return {i: found.get(i) for i in ids}


def list_all_solar_systems() -> list[tuple[int, str]]:
    """Every SDE solar system (solar_system_id, solar_system_name), name-
    ordered - full candidate list for the system-name autocomplete
    (Production Settings' component/manufacturing system pickers), loaded
    once client-side rather than searched per keystroke. ~8.5k rows."""
    with connect() as conn:
        return conn.execute(
            "SELECT solar_system_id, solar_system_name FROM sde_solar_systems ORDER BY solar_system_name"
        ).fetchall()


def list_all_regions() -> list[tuple[int, str]]:
    """Every SDE region (region_id, region_name), name-ordered - feeds the
    region pickers in Trading/Module Reprocessing Settings (issue #223).
    Empty until the SDE has been refreshed once after sde_regions was added."""
    with connect() as conn:
        return conn.execute(
            "SELECT region_id, region_name FROM sde_regions ORDER BY region_name"
        ).fetchall()


# ----------------------------------------------------- Production: user settings
def upsert_stock_target(type_id: int, type_name: str, backup_stock: Optional[float] = None,
                         home_market_stock: Optional[float] = None,
                         jita_market_stock: Optional[float] = None) -> None:
    """Any of the three stock values left as None keeps whatever is already
    stored (falling back to 0 only for a brand-new row) - same COALESCE
    pattern as shortlist.meta_level - so e.g. editing just the home-market
    target doesn't silently reset backup stock to 0."""
    with connect() as conn:
        conn.execute(
            "INSERT INTO stock_targets (type_id, type_name, backup_stock, home_market_stock, jita_market_stock) "
            "VALUES (?,?,COALESCE(?, 0),?,?) "
            "ON CONFLICT(tenant_id, type_id) DO UPDATE SET type_name=excluded.type_name, "
            "backup_stock=CASE WHEN ?::real IS NULL THEN stock_targets.backup_stock ELSE excluded.backup_stock END, "
            "home_market_stock=COALESCE(excluded.home_market_stock, stock_targets.home_market_stock), "
            "jita_market_stock=COALESCE(excluded.jita_market_stock, stock_targets.jita_market_stock)",
            (type_id, type_name, backup_stock, home_market_stock, jita_market_stock, backup_stock),
        )


def delete_stock_target(type_id: int) -> None:
    """Also drops the item's frozen dynamic values in the same transaction
    (docs/DYNAMIC_STOCK_TARGETS_PLAN.md P-24 / E-20). The values table only
    exists once production_buy_list_schema.sql has been applied; a database
    without it simply has nothing to delete, so a missing table is skipped
    inside a savepoint instead of failing the delete."""
    with connect() as conn:
        conn.execute("DELETE FROM stock_targets WHERE type_id = ?", (type_id,))
        if _dynamic_values_table_exists(conn):
            conn.execute("DELETE FROM stock_target_dynamic_values WHERE type_id = ?", (type_id,))


def _dynamic_values_table_exists(conn) -> bool:
    row = conn.execute("SELECT to_regclass('stock_target_dynamic_values') IS NOT NULL").fetchone()
    return bool(row and row[0])


def load_stock_targets() -> list[tuple[int, str, float, Optional[float], Optional[float]]]:
    """Returns (type_id, type_name, backup_stock, home_market_stock, jita_market_stock).
    The *configured* values - the 5-tuple shape is deliberately unchanged
    (dozens of tests build it directly); dynamic rows are resolved on top of
    this in production/dynamic_targets.py."""
    with connect() as conn:
        return conn.execute(
            "SELECT type_id, type_name, backup_stock, home_market_stock, jita_market_stock FROM stock_targets"
        ).fetchall()


# ------------------------------------------------ Production: dynamic stock targets
# docs/DYNAMIC_STOCK_TARGETS_PLAN.md sections 4.1-4.3.
DYNAMIC_VALUE_COLUMNS = (
    "type_id", "day", "effective_qty", "smoothed_qty", "raw_qty", "velocity_own", "velocity_market",
    "velocity_used", "velocity_source", "margin", "margin_source", "factor", "reason", "gate_margin",
    "gate_blocked", "max_day_share", "region_id", "computed_at",
)
_DYNAMIC_VALUE_RETENTION_DAYS = 90


def load_stock_target_modes() -> dict[int, tuple[str, Optional[float], Optional[float]]]:
    """{type_id: (target_mode, dynamic_min, dynamic_max)} for every stock target."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT type_id, target_mode, dynamic_min, dynamic_max FROM stock_targets"
        ).fetchall()
    return {int(r[0]): (r[1], r[2], r[3]) for r in rows}


def set_stock_target_mode(type_id: int, mode: str, dynamic_min: Optional[float],
                           dynamic_max: Optional[float]) -> bool:
    """Returns False when the type has no stock target row. home_market_stock
    is never touched (a dynamic row keeps its last fixed value)."""
    with connect() as conn:
        cur = conn.execute(
            "UPDATE stock_targets SET target_mode = ?, dynamic_min = ?, dynamic_max = ? WHERE type_id = ?",
            (mode, dynamic_min, dynamic_max, type_id),
        )
        return (cur.rowcount or 0) > 0


def set_stock_target_modes_bulk(rows: list[tuple[int, str, Optional[float], Optional[float]]]) -> int:
    """One transaction for all (type_id, mode, dynamic_min, dynamic_max) rows
    (bulk "All to dynamic" / "All to fixed"). Returns the number of rows
    written."""
    if not rows:
        return 0
    with connect() as conn:
        conn.executemany(
            "UPDATE stock_targets SET target_mode = ?, dynamic_min = ?, dynamic_max = ? WHERE type_id = ?",
            [(mode, dmin, dmax, type_id) for type_id, mode, dmin, dmax in rows],
        )
    return len(rows)


def _dynamic_value_dict(row) -> dict:
    return dict(zip(DYNAMIC_VALUE_COLUMNS, row))


_DYNAMIC_VALUE_SELECT = "SELECT " + ", ".join(DYNAMIC_VALUE_COLUMNS) + " FROM stock_target_dynamic_values"


def freeze_dynamic_values(day, rows: list[dict]) -> int:
    """Upserts one frozen row per type for `day` (today may be recomputed,
    earlier days are never touched) and prunes rows older than 90 days, all in
    one transaction (P-23). Each dict carries the DYNAMIC_VALUE_COLUMNS keys
    except `day`/`computed_at`."""
    if not rows:
        return 0
    cols = [c for c in DYNAMIC_VALUE_COLUMNS if c not in ("day", "computed_at")]
    placeholders = ", ".join("?" for _ in cols)
    updates = ", ".join(f"{c}=excluded.{c}" for c in cols if c != "type_id")
    sql = (
        f"INSERT INTO stock_target_dynamic_values ({', '.join(cols)}, day, computed_at) "
        f"VALUES ({placeholders}, ?, now()) "
        f"ON CONFLICT(tenant_id, type_id, day) DO UPDATE SET {updates}, computed_at=now()"
    )
    with connect() as conn:
        conn.executemany(sql, [tuple(r.get(c) for c in cols) + (day,) for r in rows])
        conn.execute(
            "DELETE FROM stock_target_dynamic_values WHERE day < ?",
            (day - timedelta(days=_DYNAMIC_VALUE_RETENTION_DAYS),),
        )
    return len(rows)


def load_dynamic_values_for_day(day) -> dict[int, dict]:
    with connect() as conn:
        rows = conn.execute(_DYNAMIC_VALUE_SELECT + " WHERE day = ?", (day,)).fetchall()
    return {int(r[0]): _dynamic_value_dict(r) for r in rows}


def load_dynamic_values_on_or_before(day) -> dict[int, dict]:
    """Newest frozen row per type on or before `day` - what the cheap pages
    and the planners read."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT DISTINCT ON (type_id) " + ", ".join(DYNAMIC_VALUE_COLUMNS)
            + " FROM stock_target_dynamic_values WHERE day <= ? ORDER BY type_id, day DESC",
            (day,),
        ).fetchall()
    return {int(r[0]): _dynamic_value_dict(r) for r in rows}


def latest_dynamic_value_before(day) -> dict[int, dict]:
    """Newest frozen row per type strictly before `day` - the smoothing base
    (E-05: recomputing today never smooths twice)."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT DISTINCT ON (type_id) " + ", ".join(DYNAMIC_VALUE_COLUMNS)
            + " FROM stock_target_dynamic_values WHERE day < ? ORDER BY type_id, day DESC",
            (day,),
        ).fetchall()
    return {int(r[0]): _dynamic_value_dict(r) for r in rows}


def dynamic_value_history(type_id: int, days: int) -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            _DYNAMIC_VALUE_SELECT + " WHERE type_id = ? ORDER BY day DESC LIMIT ?", (type_id, int(days)),
        ).fetchall()
    return [_dynamic_value_dict(r) for r in rows]


def delete_dynamic_values_for_day(day, type_ids: Optional[list[int]] = None) -> int:
    """Drops one day's frozen rows (all, or only `type_ids`) - the next plan
    run computes them again."""
    with connect() as conn:
        if type_ids is None:
            cur = conn.execute("DELETE FROM stock_target_dynamic_values WHERE day = ?", (day,))
        elif not type_ids:
            return 0
        else:
            placeholders = ",".join("?" for _ in type_ids)
            cur = conn.execute(
                f"DELETE FROM stock_target_dynamic_values WHERE day = ? AND type_id IN ({placeholders})",
                (day, *[int(t) for t in type_ids]),
            )
        return cur.rowcount or 0


def upsert_manual_stock(type_id: int, count: float, location_id: int = 0) -> None:
    """`location_id=0` ("no location", the pre-phase-3 default - docs/
    MANUAL_TRACKING_PLAN.md decision 15) keeps every pre-existing caller
    working unchanged. Widened `ON CONFLICT` target matches the table's own
    widened PK (tenant_id, type_id, location_id)."""
    with connect() as conn:
        conn.execute(
            "INSERT INTO manual_stock (type_id, count, location_id) VALUES (?,?,?) "
            "ON CONFLICT(tenant_id, type_id, location_id) DO UPDATE SET count=excluded.count",
            (type_id, count, location_id),
        )


def delete_manual_stock(type_id: int, location_id: int = 0) -> None:
    with connect() as conn:
        conn.execute(
            "DELETE FROM manual_stock WHERE type_id = ? AND location_id = ?",
            (type_id, location_id),
        )


def apply_manual_stock_paste(location_id: int, rows: dict[int, float], mode: str) -> None:
    """Applies an already-parsed/resolved asset paste (docs/
    MANUAL_TRACKING_PLAN.md phase 4) at `location_id`, in one transaction
    (connect() itself commits once on successful exit - see its own
    docstring):
    - `mode == "replace"` (decision 11): first deletes every existing row
      *at this location* (other locations are untouched), then inserts
      every row in `rows` fresh.
    - `mode == "merge"`: upserts each row, adding to any existing count at
      that location rather than overwriting it.

    `rows` is `{type_id: quantity}` - already resolved from item names and
    already summed for duplicate names (production.actions._parse_asset_paste
    does both, then production.actions.do_commit_asset_paste calls this)."""
    with connect() as conn:
        if mode == "replace":
            conn.execute("DELETE FROM manual_stock WHERE location_id = ?", (location_id,))
        for type_id, count in rows.items():
            if mode == "merge":
                conn.execute(
                    "INSERT INTO manual_stock (type_id, count, location_id) VALUES (?, ?, ?) "
                    "ON CONFLICT(tenant_id, type_id, location_id) "
                    "DO UPDATE SET count = manual_stock.count + excluded.count",
                    (type_id, count, location_id),
                )
            else:
                conn.execute(
                    "INSERT INTO manual_stock (type_id, count, location_id) VALUES (?, ?, ?) "
                    "ON CONFLICT(tenant_id, type_id, location_id) DO UPDATE SET count = excluded.count",
                    (type_id, count, location_id),
                )


def load_manual_stock(exclude_location_ids: Optional[list[int]] = None) -> dict[int, float]:
    """Totals per type across every location (decision 16), so every
    existing caller (_current_stock and friends in production/engine.py)
    keeps working without knowing locations exist at all. See
    load_manual_stock_entries for the per-location breakdown and
    manual_stock_at_location for a single (type, location) lookup.

    `exclude_location_ids`: Production's excluded systems (None = every
    location). `location_id = 0` (no location) is in no system and stays."""
    loc_clause, loc_params = _exclude_locations_clause(exclude_location_ids, "location_id")
    where = f"WHERE TRUE{loc_clause} " if loc_clause else ""
    with connect() as conn:
        rows = conn.execute(
            f"SELECT type_id, SUM(count) FROM manual_stock {where}GROUP BY type_id",
            loc_params,
        ).fetchall()
    return {r[0]: r[1] for r in rows}


def load_manual_stock_entries() -> list[tuple[int, str, int, float]]:
    """Every manual-stock row, one per (type, location) - (type_id,
    type_name, location_id, count), for the Stock Targets page's own
    "Manual stock" table (docs/MANUAL_TRACKING_PLAN.md phase 3, decision 9 -
    a separate table from the existing per-type total column)."""
    with connect() as conn:
        return conn.execute(
            "SELECT m.type_id, t.type_name, m.location_id, m.count "
            "FROM manual_stock m JOIN sde_types t ON t.type_id = m.type_id "
            "ORDER BY t.type_name, m.location_id"
        ).fetchall()


def manual_stock_at_location(type_id: int, location_id: int) -> float:
    """A single (type, location) count, 0 if no row - for
    production/engine.py's _stock_at_location, which needs manual stock at
    one specific location (Logistics/Invention), not the type-wide total
    load_manual_stock already provides."""
    with connect() as conn:
        row = conn.execute(
            "SELECT count FROM manual_stock WHERE type_id = ? AND location_id = ?",
            (type_id, location_id),
        ).fetchone()
    return row[0] if row else 0.0


def manual_stock_at_location_by_type(location_id: int) -> dict[int, float]:
    """manual_stock_at_location for every type with a row, in one query."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT type_id, count FROM manual_stock WHERE location_id = ?", (location_id,)).fetchall()
    return {r[0]: r[1] for r in rows}


def manual_stock_at_location_bulk(type_ids: list[int], location_id: int) -> dict[int, float]:
    """manual_stock_at_location for many types in one query: {type_id: count}
    at `location_id`, 0.0 for a type with no row. Empty input is `{}` and
    opens no connection."""
    unique = list(dict.fromkeys(type_ids))
    if not unique:
        return {}
    out = {tid: 0.0 for tid in unique}
    with connect() as conn:
        rows = conn.execute(
            "SELECT type_id, count FROM manual_stock WHERE type_id = ANY(?) AND location_id = ?",
            (unique, location_id),
        ).fetchall()
    for tid, count in rows:
        if tid in out and count:
            out[tid] += count
    return out


def manual_stock_by_location_bulk(type_ids: list[int]) -> dict[int, dict[int, float]]:
    """{type_id: {location_id: count}} for `type_ids` - location_id 0 is the
    "no location" convention (docs/MANUAL_TRACKING_PLAN.md). Types with no
    manual stock map to {}."""
    unique = list(dict.fromkeys(type_ids))
    if not unique:
        return {}
    out: dict[int, dict[int, float]] = {tid: {} for tid in unique}
    with connect() as conn:
        rows = conn.execute(
            "SELECT type_id, location_id, count FROM manual_stock WHERE type_id = ANY(?)", (unique,),
        ).fetchall()
    for tid, location_id, count in rows:
        if tid in out and count:
            out[tid][location_id] = out[tid].get(location_id, 0.0) + count
    return out


# ------------------------------------------------------------- manual owned blueprints
def is_known_blueprint(type_id: int) -> bool:
    """Whether `type_id` is itself a blueprint (appears as a
    blueprint_type_id in sde_blueprint_products) - lets
    do_add_manual_owned_blueprint (docs/MANUAL_TRACKING_PLAN.md phase 5)
    tell "user typed the blueprint's own name" apart from "user typed the
    product's name" (get_blueprint_for_product handles the latter)."""
    with connect() as conn:
        row = conn.execute(
            "SELECT 1 FROM sde_blueprint_products WHERE blueprint_type_id = ? LIMIT 1", (type_id,)
        ).fetchone()
    return row is not None


def insert_manual_owned_blueprint(blueprint_type_id: int, is_original: bool, material_efficiency: int,
                                   time_efficiency: int, runs: Optional[int], quantity: int,
                                   location_id: int = 0) -> int:
    with connect() as conn:
        row = conn.execute(
            "INSERT INTO manual_owned_blueprints (blueprint_type_id, is_original, material_efficiency, "
            "time_efficiency, runs, quantity, location_id) VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING id",
            (blueprint_type_id, is_original, material_efficiency, time_efficiency, runs, quantity, location_id),
        ).fetchone()
    return int(row[0])


def update_manual_owned_blueprint(id_: int, material_efficiency: int, time_efficiency: int,
                                   runs: Optional[int], quantity: int) -> None:
    """Only the mutable fields - blueprint_type_id/is_original/location_id
    are this row's identity, not editable in place (remove + re-add)."""
    with connect() as conn:
        conn.execute(
            "UPDATE manual_owned_blueprints SET material_efficiency=?, time_efficiency=?, runs=?, quantity=? "
            "WHERE id=?",
            (material_efficiency, time_efficiency, runs, quantity, id_),
        )


def delete_manual_owned_blueprint(id_: int) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM manual_owned_blueprints WHERE id = ?", (id_,))


def get_manual_owned_blueprint(id_: int) -> Optional[tuple]:
    """(id, blueprint_type_id, is_original, material_efficiency,
    time_efficiency, runs, quantity, location_id) for one row, or None."""
    with connect() as conn:
        return conn.execute(
            "SELECT id, blueprint_type_id, is_original, material_efficiency, time_efficiency, runs, "
            "quantity, location_id FROM manual_owned_blueprints WHERE id = ?",
            (id_,),
        ).fetchone()


def load_manual_owned_blueprints() -> list[tuple]:
    """(id, blueprint_type_id, blueprint_type_name, is_original,
    material_efficiency, time_efficiency, runs, quantity, location_id),
    name-ordered - for the Blueprints page's own manual section
    (do_list_manual_owned_blueprints/do_list_owned_blueprints)."""
    with connect() as conn:
        return conn.execute(
            "SELECT b.id, b.blueprint_type_id, t.type_name, b.is_original, b.material_efficiency, "
            "b.time_efficiency, b.runs, b.quantity, b.location_id "
            "FROM manual_owned_blueprints b JOIN sde_types t ON t.type_id = b.blueprint_type_id "
            "ORDER BY t.type_name"
        ).fetchall()


def manual_bpo_best_me_te(bp_type_id: int,
                          exclude_location_ids: Optional[list[int]] = None) -> Optional[tuple[int, int]]:
    """Best (highest) ME/TE across every manually-registered BPO of
    `bp_type_id` - same "originals only" restriction as storage.
    get_owned_bpo_best_me_te's own ESI-side counterpart."""
    return manual_bpo_best_me_te_bulk(
        [bp_type_id], exclude_location_ids=exclude_location_ids).get(bp_type_id)


def manual_bpo_best_me_te_bulk(bp_type_ids: list[int],
                               exclude_location_ids: Optional[list[int]] = None,
                               ) -> dict[int, Optional[tuple[int, int]]]:
    """Best ME/TE per manually-registered BPO type_id. Missing ids map to
    None. Empty input is `{}` and opens no connection.
    `exclude_location_ids`: Production's excluded systems (None = all)."""
    unique = list(dict.fromkeys(bp_type_ids))
    if not unique:
        return {}
    out: dict[int, Optional[tuple[int, int]]] = {tid: None for tid in unique}
    loc_clause, loc_params = _exclude_locations_clause(exclude_location_ids, "location_id")
    with connect() as conn:
        rows = conn.execute(
            "SELECT blueprint_type_id, MAX(material_efficiency), MAX(time_efficiency) "
            "FROM manual_owned_blueprints "
            f"WHERE blueprint_type_id = ANY(?) AND is_original = ?{loc_clause} "
            "GROUP BY blueprint_type_id",
            (list(unique), True, *loc_params),
        ).fetchall()
    for tid, me, te in rows:
        if tid in out and me is not None and te is not None:
            out[tid] = (me, te)
    return out


def manual_bpc_runs(bp_type_id: int, location_id: Optional[int] = None,
                    exclude_location_ids: Optional[list[int]] = None) -> float:
    """SUM(runs * quantity) across manually-registered BPCs of `bp_type_id`
    - `location_id=None` sums every location (mirrors storage.
    available_blueprint_copies' own None branch), minus
    `exclude_location_ids` (Production's excluded systems)."""
    loc_clause, loc_params = _exclude_locations_clause(exclude_location_ids, "location_id")
    with connect() as conn:
        if location_id is None:
            row = conn.execute(
                "SELECT SUM(runs * quantity) FROM manual_owned_blueprints "
                f"WHERE blueprint_type_id = ? AND is_original = ?{loc_clause}",
                (bp_type_id, False, *loc_params),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT SUM(runs * quantity) FROM manual_owned_blueprints "
                "WHERE blueprint_type_id = ? AND is_original = ? AND location_id = ?",
                (bp_type_id, False, location_id),
            ).fetchone()
    return row[0] if row and row[0] is not None else 0.0


def manual_bpc_runs_by_type(exclude_location_ids: Optional[list[int]] = None) -> dict[int, float]:
    """manual_bpc_runs(type, None) for every type with a row, in one query."""
    loc_clause, loc_params = _exclude_locations_clause(exclude_location_ids, "location_id")
    with connect() as conn:
        rows = conn.execute(
            "SELECT blueprint_type_id, SUM(runs * quantity) FROM manual_owned_blueprints "
            f"WHERE is_original = ?{loc_clause} GROUP BY blueprint_type_id",
            (False, *loc_params),
        ).fetchall()
    return {r[0]: r[1] for r in rows if r[1] is not None}


def manual_has_bpo_at_location(bp_type_id: int, location_id: int) -> bool:
    with connect() as conn:
        row = conn.execute(
            "SELECT 1 FROM manual_owned_blueprints WHERE blueprint_type_id = ? AND is_original = ? "
            "AND location_id = ? LIMIT 1",
            (bp_type_id, True, location_id),
        ).fetchone()
    return row is not None


# ------------------------------------------------------------- manual industry jobs
def insert_manual_industry_job(product_type_id: int, activity_id: int, quantity: float,
                                runs: Optional[int], location_id: int = 0,
                                ready_at: Optional[str] = None) -> int:
    with connect() as conn:
        row = conn.execute(
            "INSERT INTO manual_industry_jobs (product_type_id, activity_id, quantity, runs, "
            "location_id, ready_at) VALUES (?, ?, ?, ?, ?, ?) RETURNING id",
            (product_type_id, activity_id, quantity, runs, location_id, ready_at),
        ).fetchone()
    return int(row[0])


def update_manual_industry_job(id_: int, quantity: float, runs: Optional[int], location_id: int,
                                ready_at: Optional[str]) -> None:
    with connect() as conn:
        conn.execute(
            "UPDATE manual_industry_jobs SET quantity=?, runs=?, location_id=?, ready_at=? WHERE id=?",
            (quantity, runs, location_id, ready_at, id_),
        )


def delete_manual_industry_job(id_: int) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM manual_industry_jobs WHERE id = ?", (id_,))


def get_manual_industry_job(id_: int) -> Optional[tuple]:
    """(id, product_type_id, activity_id, quantity, runs, location_id, ready_at)."""
    with connect() as conn:
        return conn.execute(
            "SELECT id, product_type_id, activity_id, quantity, runs, location_id, ready_at "
            "FROM manual_industry_jobs WHERE id = ?",
            (id_,),
        ).fetchone()


def load_manual_industry_jobs() -> list[tuple]:
    """(id, product_type_id, product_type_name, activity_id, quantity, runs,
    location_id, ready_at), name-ordered - production/jobs.py's
    list_current_jobs appends these to the ESI-synced job list."""
    with connect() as conn:
        return conn.execute(
            "SELECT j.id, j.product_type_id, t.type_name, j.activity_id, j.quantity, j.runs, "
            "j.location_id, j.ready_at FROM manual_industry_jobs j "
            "JOIN sde_types t ON t.type_id = j.product_type_id ORDER BY t.type_name"
        ).fetchall()


def manual_incoming_qty(product_type_id: int,
                        exclude_location_ids: Optional[list[int]] = None) -> float:
    """SUM(quantity) of every manual job producing `product_type_id` - added
    directly to production/engine.py's _current_stock, not multiplied by a
    product quantity (decision 2), since `quantity` here is already stored
    in finished-product units (see insert_manual_industry_job's own
    docstring/the table's own column comment)."""
    return manual_incoming_qty_bulk(
        [product_type_id], exclude_location_ids=exclude_location_ids).get(product_type_id, 0.0)


def manual_incoming_qty_bulk(product_type_ids: list[int],
                             exclude_location_ids: Optional[list[int]] = None) -> dict[int, float]:
    """One GROUP BY for every requested product_type_id. Missing ids map to
    0.0. Empty input is `{}` and opens no connection.
    `exclude_location_ids`: Production's excluded systems (None = all)."""
    unique = list(dict.fromkeys(product_type_ids))
    if not unique:
        return {}
    totals = {tid: 0.0 for tid in unique}
    loc_clause, loc_params = _exclude_locations_clause(exclude_location_ids, "location_id")
    with connect() as conn:
        rows = conn.execute(
            "SELECT product_type_id, COALESCE(SUM(quantity), 0) FROM manual_industry_jobs "
            f"WHERE product_type_id = ANY(?){loc_clause} GROUP BY product_type_id",
            (list(unique), *loc_params),
        ).fetchall()
    for tid, qty in rows:
        if tid in totals:
            totals[tid] = float(qty)
    return totals


def complete_manual_job(job_id: int, location_id: int) -> None:
    """Deletes the job and adds its quantity to manual_stock at
    `location_id`, in one transaction (connect() itself commits once on
    successful exit) - production/actions.do_complete_manual_industry_job
    resolves `location_id` (defaults to the job's own output location,
    decision 12) before calling this. A no-op if the job no longer exists
    (already completed/removed by a concurrent request)."""
    with connect() as conn:
        row = conn.execute(
            "SELECT product_type_id, quantity FROM manual_industry_jobs WHERE id = ?", (job_id,)
        ).fetchone()
        if row is None:
            return
        product_type_id, quantity = row
        conn.execute("DELETE FROM manual_industry_jobs WHERE id = ?", (job_id,))
        conn.execute(
            "INSERT INTO manual_stock (type_id, count, location_id) VALUES (?, ?, ?) "
            "ON CONFLICT(tenant_id, type_id, location_id) DO UPDATE SET count = manual_stock.count + excluded.count",
            (product_type_id, quantity, location_id),
        )


# ------------------------------------------------------------- manual listed stock
def upsert_manual_listed_stock(type_id: int, market: str, quantity: float) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO manual_listed_stock (type_id, market, quantity) VALUES (?, ?, ?) "
            "ON CONFLICT(tenant_id, type_id, market) DO UPDATE SET quantity=excluded.quantity, updated_at=now()",
            (type_id, market, quantity),
        )


def delete_manual_listed_stock(type_id: int, market: str) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM manual_listed_stock WHERE type_id = ? AND market = ?", (type_id, market))


def load_manual_listed_stock() -> dict[tuple[int, str], tuple[float, object]]:
    """{(type_id, market): (quantity, updated_at)} for every manually-set
    listed quantity of this tenant - the Stock Targets page's own "Listed
    Home/Jita (manual)" columns (docs/MANUAL_TRACKING_PLAN.md phase 7)."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT type_id, market, quantity, updated_at FROM manual_listed_stock"
        ).fetchall()
    return {(type_id, market): (quantity, updated_at) for type_id, market, quantity, updated_at in rows}


def manual_listed_stock_by_type(market: str) -> dict[int, float]:
    """manual_listed_stock_qty for every type with a row, in one query."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT type_id, quantity FROM manual_listed_stock WHERE market = ?", (market,)).fetchall()
    return {r[0]: r[1] for r in rows}


def manual_listed_stock_qty(type_id: int, market: str) -> float:
    """A single (type, market) quantity, 0 if unset - for production/
    engine.py's _total_missing/market_status, which add this to the ESI-
    derived open-sell-order volume (decision 7)."""
    with connect() as conn:
        row = conn.execute(
            "SELECT quantity FROM manual_listed_stock WHERE type_id = ? AND market = ?",
            (type_id, market),
        ).fetchone()
    return row[0] if row else 0.0


def candidate_structure_location_ids() -> set[int]:
    """Every distinct location_id this tenant's own data references
    anywhere - character/corp assets and blueprints, industry jobs' output
    location, the Logistik category locations (both the single per-category
    assignment and the saved quick-switch options), and manual stock/
    blueprint locations. Unfiltered (includes ordinary NPC station ids, not
    just structures) - admin.py's structure-resolution candidate collection
    (docs/MANUAL_TRACKING_PLAN.md phase 8) filters to `>= STRUCTURE_ID_MIN`
    itself and adds the config locations (home/distribution/invention),
    which live in the already-resolved ProductionConfig, not a table."""
    ids: set[int] = set()
    with connect() as conn:
        for table in ("character_assets", "corp_assets", "character_blueprints", "corp_blueprints"):
            for (loc,) in conn.execute(f"SELECT DISTINCT location_id FROM {table} WHERE location_id IS NOT NULL"):
                ids.add(loc)
        for table in ("character_industry_jobs", "corp_industry_jobs"):
            for (loc,) in conn.execute(
                f"SELECT DISTINCT output_location_id FROM {table} WHERE output_location_id IS NOT NULL"
            ):
                ids.add(loc)
        for (loc,) in conn.execute("SELECT DISTINCT location_id FROM job_category_locations"):
            ids.add(loc)
        for (loc,) in conn.execute("SELECT DISTINCT location_id FROM category_location_options"):
            ids.add(loc)
        for (loc,) in conn.execute("SELECT DISTINCT location_id FROM manual_stock"):
            ids.add(loc)
        for (loc,) in conn.execute("SELECT DISTINCT location_id FROM manual_owned_blueprints"):
            ids.add(loc)
    return ids


# (source label, table, column). Every place this tenant's data stores a
# location id, for the location diagnostics (docs/LOCATION_RESOLUTION_PLAN.md
# phase 1). candidate_structure_location_ids above covers only the first few.
LOCATION_ID_SOURCES: tuple[tuple[str, str, str], ...] = (
    ("character_assets", "character_assets", "location_id"),
    ("corp_assets", "corp_assets", "location_id"),
    ("character_blueprints", "character_blueprints", "location_id"),
    ("corp_blueprints", "corp_blueprints", "location_id"),
    ("character_industry_jobs", "character_industry_jobs", "output_location_id"),
    ("corp_industry_jobs", "corp_industry_jobs", "output_location_id"),
    ("sell_orders", "character_sell_orders", "location_id"),
    ("wallet_transactions", "esi_wallet_transactions", "location_id"),
    ("ledger_wallet_transactions", "ledger_wallet_transactions", "location_id"),
    ("ledger_market_orders", "ledger_market_orders", "location_id"),
    ("ledger_contracts_start", "ledger_contracts", "start_location_id"),
    ("ledger_contracts_end", "ledger_contracts", "end_location_id"),
    ("doctrine_contracts", "doctrine_contracts", "start_location_id"),
    ("jump_clones", "character_jump_clones", "location_id"),
    ("clone_home", "character_clone_meta", "home_location_id"),
    ("category_locations", "job_category_locations", "location_id"),
    ("category_location_options", "category_location_options", "location_id"),
    ("manual_stock", "manual_stock", "location_id"),
    ("manual_blueprints", "manual_owned_blueprints", "location_id"),
    ("manual_jobs", "manual_industry_jobs", "location_id"),
)


def location_id_sources() -> dict[str, set[int]]:
    """{source label: distinct non-zero location ids} for every table in
    LOCATION_ID_SOURCES, this tenant only (RLS)."""
    out: dict[str, set[int]] = {}
    with connect() as conn:
        for label, table, column in LOCATION_ID_SOURCES:
            rows = conn.execute(
                f"SELECT DISTINCT {column} FROM {table} WHERE {column} IS NOT NULL AND {column} <> 0"
            ).fetchall()
            out[label] = {int(r[0]) for r in rows}
    return out


def location_kind_hints(location_ids: Iterable[int]) -> tuple[set[int], set[int], set[int]]:
    """(NPC station ids, corp Office item ids, other asset item ids) among
    `location_ids`. An asset's raw location_id is its immediate parent, so it
    is often a container or ship item, which ESI cannot resolve as a structure;
    an Office is the corp special case (OFFICE_TYPE_ID)."""
    ids = sorted({int(i) for i in location_ids})
    if not ids:
        return set(), set(), set()
    with connect() as conn:
        stations = {int(r[0]) for r in conn.execute(
            "SELECT station_id FROM sde_stations WHERE station_id = ANY(?)", (ids,)).fetchall()}
        offices: set[int] = set()
        items: set[int] = set()
        for table in ("character_assets", "corp_assets"):
            for item_id, type_id in conn.execute(
                    f"SELECT item_id, type_id FROM {table} WHERE item_id = ANY(?)", (ids,)).fetchall():
                (offices if type_id == OFFICE_TYPE_ID else items).add(int(item_id))
    return stations, offices, items


def asset_item_parents(item_ids: Iterable[int]) -> dict[int, int]:
    """item_id -> the outermost real location it sits in (resolved_location_id,
    else its immediate parent), for asset items of both owner types. Used to
    resolve a corp Office or a container to the structure it stands in."""
    ids = sorted({int(i) for i in item_ids})
    out: dict[int, int] = {}
    if not ids:
        return out
    with connect() as conn:
        for table in ("character_assets", "corp_assets"):
            for item_id, parent in conn.execute(
                    f"SELECT item_id, COALESCE(resolved_location_id, location_id) FROM {table} "
                    "WHERE item_id = ANY(?)", (ids,)).fetchall():
                if parent is not None:
                    out[int(item_id)] = int(parent)
    return out


def save_latest_buy_list(rows: list[tuple[int, float]]) -> None:
    """Wholesale-replace this tenant's latest Production buy list
    (plan_production's own buy_list: type_id, quantity) - Sorting only needs
    the current list, not history, so a second save must drop types that are
    no longer on the buy list. Upsert-then-prune, not the DELETE-then-INSERT
    this used to be (matching replace_assets/replace_mineral_requirements'
    shape): do_refresh_production isn't migrated to pipeline_runner and has
    no concurrency guard, and a slow plan_production run outliving nginx's
    own 60s proxy timeout (the client/browser then retries) produces two
    overlapping calls here - confirmed live 2026-09-27, DELETE-then-INSERT
    let one call's INSERT race the other's and hit production_buy_list_pkey's
    UniqueViolation. ON CONFLICT DO UPDATE can only block on the row lock and
    then win-or-lose cleanly, never raise. Both statements stay tenant-scoped
    by RLS."""
    rows = [(int(type_id), float(qty)) for type_id, qty in rows if float(qty) > 0]
    with connect() as conn:
        if rows:
            conn.executemany(
                "INSERT INTO production_buy_list (type_id, quantity) VALUES (?,?) "
                "ON CONFLICT (tenant_id, type_id) DO UPDATE SET quantity = excluded.quantity",
                rows,
            )
            placeholders = ",".join(["?"] * len(rows))
            conn.execute(
                f"DELETE FROM production_buy_list WHERE type_id NOT IN ({placeholders})",
                tuple(type_id for type_id, _ in rows),
            )
        else:
            conn.execute("DELETE FROM production_buy_list")


def load_latest_buy_list() -> dict[int, float]:
    """Current Production buy-list quantities by type_id. Empty dict (not an
    error) if this tenant has never run plan_production, matching how
    latest_snapshot() is empty until the first Refresh Shortlist."""
    with connect() as conn:
        rows = conn.execute("SELECT type_id, quantity FROM production_buy_list").fetchall()
    return {int(type_id): float(qty) for type_id, qty in rows if qty and float(qty) > 0}


def upsert_manual_build_buy(type_id: int, decision: str) -> None:
    assert decision in ("Build", "Buy")
    with connect() as conn:
        conn.execute(
            "INSERT INTO manual_build_buy (type_id, decision) VALUES (?,?) "
            "ON CONFLICT(tenant_id, type_id) DO UPDATE SET decision=excluded.decision",
            (type_id, decision),
        )


def load_manual_build_buy() -> dict[int, str]:
    with connect() as conn:
        rows = conn.execute("SELECT type_id, decision FROM manual_build_buy").fetchall()
    return {r[0]: r[1] for r in rows}


def delete_manual_build_buy(type_id: int) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM manual_build_buy WHERE type_id = ?", (type_id,))


def upsert_selected_decryptor(type_id: int, decryptor: str) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO selected_decryptors (type_id, decryptor) VALUES (?,?) "
            "ON CONFLICT(tenant_id, type_id) DO UPDATE SET decryptor=excluded.decryptor",
            (type_id, decryptor),
        )


def load_selected_decryptors() -> dict[int, str]:
    with connect() as conn:
        rows = conn.execute("SELECT type_id, decryptor FROM selected_decryptors").fetchall()
    return {r[0]: r[1] for r in rows}


def delete_selected_decryptor(type_id: int) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM selected_decryptors WHERE type_id = ?", (type_id,))


def upsert_manual_blueprint_copy_cost(type_id: int, type_name: str, purchase_cost: float, runs: int) -> None:
    """GitHub issue #40 - registers/updates the purchase cost + included run
    count for a blueprint copy that must be bought outright (see
    manual_blueprint_copy_costs' own schema comment). `type_id` is the
    *product* built from that BPC, not the blueprint's own type_id."""
    with connect() as conn:
        conn.execute(
            "INSERT INTO manual_blueprint_copy_costs (type_id, type_name, purchase_cost, runs) VALUES (?,?,?,?) "
            "ON CONFLICT(tenant_id, type_id) DO UPDATE SET "
            "type_name=excluded.type_name, purchase_cost=excluded.purchase_cost, runs=excluded.runs",
            (type_id, type_name, purchase_cost, runs),
        )


def update_manual_blueprint_copy_cost(type_id: int, purchase_cost: float, runs: int) -> bool:
    """Updates purchase_cost/runs for an already-registered row, leaving
    type_name untouched. Returns False if no row exists for `type_id` (the
    caller should raise ActionError, not silently insert a name-less row)."""
    with connect() as conn:
        cur = conn.execute(
            "UPDATE manual_blueprint_copy_costs SET purchase_cost=?, runs=? WHERE type_id=?",
            (purchase_cost, runs, type_id),
        )
        return cur.rowcount > 0


def load_manual_blueprint_copy_costs() -> list[tuple]:
    """Returns [(type_id, type_name, purchase_cost, runs), ...]."""
    with connect() as conn:
        return conn.execute(
            "SELECT type_id, type_name, purchase_cost, runs FROM manual_blueprint_copy_costs ORDER BY type_name"
        ).fetchall()


def delete_manual_blueprint_copy_cost(type_id: int) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM manual_blueprint_copy_costs WHERE type_id = ?", (type_id,))


def get_manual_blueprint_copy_cost_per_run(type_id: int) -> Optional[float]:
    """GitHub issue #40 - amortized cost per run (purchase_cost / runs) for
    `type_id` if a manual BPC cost is registered, else None. Used by
    production/engine.py's _unit_cost to fold a bought-copy's cost into the
    modeled build cost for anyone building from it."""
    return get_manual_blueprint_copy_cost_per_run_bulk([type_id]).get(type_id)


def get_manual_blueprint_copy_cost_per_run_bulk(type_ids: list[int]) -> dict[int, Optional[float]]:
    """Amortized cost per run for every requested type_id. Missing ids and
    rows with runs=0 map to None. Empty input is `{}` and opens no
    connection."""
    unique = list(dict.fromkeys(type_ids))
    if not unique:
        return {}
    out: dict[int, Optional[float]] = {tid: None for tid in unique}
    with connect() as conn:
        rows = conn.execute(
            "SELECT type_id, purchase_cost, runs FROM manual_blueprint_copy_costs "
            "WHERE type_id = ANY(?)",
            (list(unique),),
        ).fetchall()
    for tid, cost, runs in rows:
        if tid in out and runs:
            out[tid] = cost / runs
    return out


def upsert_manual_blueprint_me_te_override(type_id: int, type_name: str, material_efficiency: int, time_efficiency: int) -> None:
    """Confirmed with the user 2026-09-16 - registers/updates a fixed ME/TE
    for a blueprint's product (see manual_blueprint_me_te_overrides' own
    schema comment). `type_id` is the *product* built from that blueprint,
    not the blueprint's own type_id."""
    with connect() as conn:
        conn.execute(
            "INSERT INTO manual_blueprint_me_te_overrides (type_id, type_name, material_efficiency, time_efficiency) VALUES (?,?,?,?) "
            "ON CONFLICT(tenant_id, type_id) DO UPDATE SET "
            "type_name=excluded.type_name, material_efficiency=excluded.material_efficiency, time_efficiency=excluded.time_efficiency",
            (type_id, type_name, material_efficiency, time_efficiency),
        )


def update_manual_blueprint_me_te_override(type_id: int, material_efficiency: int, time_efficiency: int) -> bool:
    """Updates material_efficiency/time_efficiency for an already-registered
    row, leaving type_name untouched. Returns False if no row exists for
    `type_id` (the caller should raise ActionError, not silently insert a
    name-less row)."""
    with connect() as conn:
        cur = conn.execute(
            "UPDATE manual_blueprint_me_te_overrides SET material_efficiency=?, time_efficiency=? WHERE type_id=?",
            (material_efficiency, time_efficiency, type_id),
        )
        return cur.rowcount > 0


def load_manual_blueprint_me_te_overrides() -> list[tuple]:
    """Returns [(type_id, type_name, material_efficiency, time_efficiency), ...]."""
    with connect() as conn:
        return conn.execute(
            "SELECT type_id, type_name, material_efficiency, time_efficiency "
            "FROM manual_blueprint_me_te_overrides ORDER BY type_name"
        ).fetchall()


def delete_manual_blueprint_me_te_override(type_id: int) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM manual_blueprint_me_te_overrides WHERE type_id = ?", (type_id,))


def upsert_category_location(category: str, location_id: int) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO job_category_locations (category, location_id) VALUES (?,?) "
            "ON CONFLICT(tenant_id, category) DO UPDATE SET location_id=excluded.location_id",
            (category, location_id),
        )


def load_category_locations() -> dict[str, int]:
    with connect() as conn:
        rows = conn.execute("SELECT category, location_id FROM job_category_locations").fetchall()
    return {r[0]: r[1] for r in rows}


def delete_category_location(category: str) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM job_category_locations WHERE category = ?", (category,))


def upsert_category_cost_index_override(category: str, cost_index_override: float) -> None:
    """Per-category ISK job-cost-index override (confirmed with the user
    2026-09-16) - finer-grained than ProductionConfig's flat reaction_/
    component_/manufacturing_cost_index_override fields, which this doesn't
    replace (see engine.py's _job_cost_rate for the priority order both
    slot into). Same upsert shape as upsert_category_location above."""
    with connect() as conn:
        conn.execute(
            "INSERT INTO job_category_cost_index_overrides (category, cost_index_override) VALUES (?,?) "
            "ON CONFLICT(tenant_id, category) DO UPDATE SET cost_index_override=excluded.cost_index_override",
            (category, cost_index_override),
        )


def load_category_cost_index_overrides() -> dict[str, float]:
    with connect() as conn:
        rows = conn.execute("SELECT category, cost_index_override FROM job_category_cost_index_overrides").fetchall()
    return {r[0]: r[1] for r in rows}


def delete_category_cost_index_override(category: str) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM job_category_cost_index_overrides WHERE category = ?", (category,))


def load_category_facilities() -> dict[str, dict]:
    """{category: {structure_type, rig_tier_basic, rig_tier_advanced,
    te_rig_tier_basic, te_rig_tier_advanced, facility_tax_rate}} - each value
    None when not set (see docs/job_category_cost_index_overrides_schema.sql's
    job_category_facilities)."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT category, structure_type, rig_tier_basic, rig_tier_advanced, facility_tax_rate, "
            "te_rig_tier_basic, te_rig_tier_advanced FROM job_category_facilities"
        ).fetchall()
    return {
        r[0]: {"structure_type": r[1], "rig_tier_basic": r[2], "rig_tier_advanced": r[3],
               "facility_tax_rate": r[4], "te_rig_tier_basic": r[5], "te_rig_tier_advanced": r[6]}
        for r in rows
    }


def load_rig_sheet() -> Optional[dict]:
    """The tenant's stored rig sheet state, or None: {source_key, fetched_at
    (datetime or None), systems, duplicates, last_error, last_error_at}."""
    with connect() as conn:
        row = conn.execute(
            "SELECT source_key, fetched_at, systems, duplicates, last_error, last_error_at "
            "FROM production_rig_sheet"
        ).fetchone()
    if row is None:
        return None
    return {"source_key": row[0], "fetched_at": row[1], "systems": row[2] or {},
            "duplicates": row[3] or [], "last_error": row[4], "last_error_at": row[5]}


def save_rig_sheet_success(source_key: str, systems: dict, duplicates: list) -> None:
    """Replaces the stored state with a freshly parsed sheet and clears the error."""
    with connect() as conn:
        conn.execute(
            "INSERT INTO production_rig_sheet (source_key, fetched_at, systems, duplicates, last_error, "
            "last_error_at) VALUES (?, now(), ?, ?, NULL, NULL) "
            "ON CONFLICT(tenant_id) DO UPDATE SET source_key=excluded.source_key, fetched_at=excluded.fetched_at, "
            "systems=excluded.systems, duplicates=excluded.duplicates, last_error=NULL, last_error_at=NULL",
            (source_key, Jsonb(systems), Jsonb(duplicates)),
        )


def save_rig_sheet_error(source_key: str, error: str) -> None:
    """Records a failed fetch. The stored rows stay when they came from the
    same sheet; rows of another sheet are dropped, they must not be read."""
    with connect() as conn:
        conn.execute(
            "INSERT INTO production_rig_sheet (source_key, last_error, last_error_at) VALUES (?, ?, now()) "
            "ON CONFLICT(tenant_id) DO UPDATE SET "
            "fetched_at = CASE WHEN production_rig_sheet.source_key = excluded.source_key "
            "THEN production_rig_sheet.fetched_at ELSE NULL END, "
            "systems = CASE WHEN production_rig_sheet.source_key = excluded.source_key "
            "THEN production_rig_sheet.systems ELSE '{}'::jsonb END, "
            "duplicates = CASE WHEN production_rig_sheet.source_key = excluded.source_key "
            "THEN production_rig_sheet.duplicates ELSE '[]'::jsonb END, "
            "source_key = excluded.source_key, last_error = excluded.last_error, "
            "last_error_at = excluded.last_error_at",
            (source_key, error),
        )


def delete_rig_sheet() -> None:
    with connect() as conn:
        conn.execute("DELETE FROM production_rig_sheet")


def get_system_name(system_id: Optional[int]) -> Optional[str]:
    """Solar system name from the local SDE cache."""
    if system_id is None:
        return None
    with connect() as conn:
        row = conn.execute(
            "SELECT solar_system_name FROM sde_solar_systems WHERE solar_system_id = ?", (system_id,)
        ).fetchone()
    return row[0] if row else None


def upsert_category_facility(category: str, structure_type: Optional[str],
                             rig_tier_basic: Optional[str], rig_tier_advanced: Optional[str],
                             facility_tax_rate: Optional[float] = None,
                             te_rig_tier_basic: Optional[str] = None,
                             te_rig_tier_advanced: Optional[str] = None) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO job_category_facilities "
            "(category, structure_type, rig_tier_basic, rig_tier_advanced, facility_tax_rate, "
            "te_rig_tier_basic, te_rig_tier_advanced) "
            "VALUES (?,?,?,?,?,?,?) ON CONFLICT(tenant_id, category) DO UPDATE SET "
            "structure_type=excluded.structure_type, rig_tier_basic=excluded.rig_tier_basic, "
            "rig_tier_advanced=excluded.rig_tier_advanced, facility_tax_rate=excluded.facility_tax_rate, "
            "te_rig_tier_basic=excluded.te_rig_tier_basic, te_rig_tier_advanced=excluded.te_rig_tier_advanced",
            (category, structure_type, rig_tier_basic, rig_tier_advanced, facility_tax_rate,
             te_rig_tier_basic, te_rig_tier_advanced),
        )


def delete_category_facility(category: str) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM job_category_facilities WHERE category = ?", (category,))


def add_category_location_option(category: str, location_id: int) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO category_location_options (category, location_id) VALUES (?,?) "
            "ON CONFLICT(tenant_id, category, location_id) DO NOTHING",
            (category, location_id),
        )


def load_category_location_options() -> dict[str, list[int]]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT category, location_id FROM category_location_options ORDER BY category, location_id"
        ).fetchall()
    result: dict[str, list[int]] = {}
    for category, location_id in rows:
        result.setdefault(category, []).append(location_id)
    return result


def delete_category_location_option(category: str, location_id: int) -> None:
    with connect() as conn:
        conn.execute(
            "DELETE FROM category_location_options WHERE category = ? AND location_id = ?",
            (category, location_id),
        )


def get_cached_structure_name(location_id: int) -> tuple[bool, Optional[str]]:
    """Returns (was_cached, name) from the location registry
    (docs/LOCATION_RESOLUTION_PLAN.md). was_cached=False means no lookup was
    ever made or recorded for this id; was_cached=True with name=None means a
    lookup was made and failed."""
    return get_cached_structure_names([location_id])[location_id]


def get_cached_structure_names(location_ids: list[int]) -> dict[int, tuple[bool, Optional[str]]]:
    """Batched form of get_cached_structure_name: {location_id: (was_cached,
    name)} for every id, one query. A registry row that is still `pending`
    without a name was registered but never looked up, so it does not count as
    cached."""
    ids = [int(i) for i in location_ids]
    if not ids:
        return {}
    with connect() as conn:
        rows = conn.execute(
            "SELECT location_id, name, status FROM location_registry WHERE location_id = ANY(?)", (ids,),
        ).fetchall()
    found = {int(loc): (name, status) for loc, name, status in rows}
    out = {}
    for loc_id in ids:
        name, status = found.get(loc_id, (None, None))
        out[loc_id] = (name is not None or (status is not None and status != "pending"), name)
    return out


def get_location_names(location_ids: Iterable[int]) -> dict[int, Optional[str]]:
    """Batched location_id -> display name. Delegates to the central reader
    (locations.reader.describe, docs/LOCATION_RESOLUTION_PLAN.md): the
    location registry, the shared global names, the tenant's manual names and
    SDE stations; an Office or container shows the name of the structure it
    stands in."""
    from .locations import reader

    ids = list(location_ids)
    if not ids:
        return {}
    info = reader.describe(ids)
    return {loc_id: info[int(loc_id)].name for loc_id in ids}


# ------------------------------------------------------------- global structure cache
def get_global_structure_names(location_ids: list[int]) -> dict[int, tuple[str, Optional[int]]]:
    """Every tenant's successful structure-name resolution (docs/
    MANUAL_TRACKING_PLAN.md phase 2, `global_structure_names`) - unscoped,
    same reasoning as tool_grants (see docs/admin_schema.sql's own comment
    on that table): every successful resolution by any tenant is
    deliberately shared across tenants, since a structure's real-world name
    isn't tenant-private data (decision Q2). Only successful resolutions
    are ever stored here - a location_id absent from the result was either
    never resolved anywhere, or only resolved as a failure (which is never
    written to this table at all, unlike this tenant's own location
    registry)."""
    if not location_ids:
        return {}
    placeholders = ",".join("?" * len(location_ids))
    with connect_unscoped() as conn:
        rows = conn.execute(
            f"SELECT location_id, name, solar_system_id FROM global_structure_names "
            f"WHERE location_id IN ({placeholders})",
            location_ids,
        ).fetchall()
    return {location_id: (name, solar_system_id) for location_id, name, solar_system_id in rows}


def upsert_global_structure_name(location_id: int, name: str, solar_system_id: Optional[int] = None) -> None:
    """Writes a successful resolution into the global cache - called from
    every path that successfully resolves a structure name
    (production.actions.do_resolve_structure_name, production.esi_sync.
    _discover_structure_names), including a regular tenant resolving with
    its own characters (decision Q2: every successful resolution becomes
    globally visible, not just the operator-fallback tier's own
    resolutions). `name` is expected non-None - callers only call this on a
    successful resolution, matching the table's own `name TEXT NOT NULL`
    (see docs/admin_schema.sql's column comment)."""
    with connect_unscoped() as conn:
        conn.execute(
            "INSERT INTO global_structure_names (location_id, name, solar_system_id) VALUES (?, ?, ?) "
            "ON CONFLICT (location_id) DO UPDATE SET name = excluded.name, "
            "solar_system_id = COALESCE(excluded.solar_system_id, global_structure_names.solar_system_id), "
            "resolved_at = now()",
            (location_id, name, solar_system_id),
        )


# ------------------------------------------------------------- manual location names
def list_manual_location_names() -> list[tuple[int, str]]:
    """Every location_id this tenant has given its own manual name (docs/
    MANUAL_TRACKING_PLAN.md phase 2, decision 8 - per-tenant, never
    global)."""
    with connect() as conn:
        return conn.execute("SELECT location_id, name FROM manual_location_names ORDER BY name").fetchall()


def set_manual_location_name(location_id: int, name: str) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO manual_location_names (location_id, name) VALUES (?, ?) "
            "ON CONFLICT(tenant_id, location_id) DO UPDATE SET name = excluded.name",
            (location_id, name),
        )


def remove_manual_location_name(location_id: int) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM manual_location_names WHERE location_id = ?", (location_id,))


def search_locations(query: str, limit: int = 20) -> list[tuple[int, str, str]]:
    """The LocationPicker's own type-ahead (docs/MANUAL_TRACKING_PLAN.md
    phase 2) - NPC stations (sde_stations, shared/no tenant_id), this tenant's
    own resolved structures (location_registry) and this tenant's own manual
    names (manual_location_names). The global structure cache is deliberately
    NOT searched here - only pick-by-ID surfaces it, so a structure another
    tenant resolved can't be *browsed* by name, only reached if you already
    know its numeric ID.

    Returns (location_id, name, kind) tuples, kind in {"station",
    "structure", "manual"}, name-ordered (an exact case-insensitive match
    sorts first), deduplicated by location_id - a structure resolved via ESI
    and also given a manual name keeps only its ESI-resolved row (same
    precedence as get_location_names)."""
    query = query.strip()
    if not query:
        return []
    like = f"%{query}%"
    with connect() as conn:
        rows = conn.execute(
            "SELECT location_id, name, kind FROM ("
            "  SELECT location_id, name, 'structure' AS kind, 1 AS pref FROM location_registry "
            "  WHERE kind = 'structure' AND name IS NOT NULL AND name ILIKE ? "
            "  UNION ALL "
            "  SELECT station_id, station_name, 'station', 2 FROM sde_stations "
            "  WHERE station_name ILIKE ? "
            "  UNION ALL "
            "  SELECT location_id, name, 'manual', 3 FROM manual_location_names "
            "  WHERE name ILIKE ? "
            ") AS combined "
            "ORDER BY (LOWER(name) <> LOWER(?)), pref, name LIMIT ?",
            (like, like, like, query, limit),
        ).fetchall()
    seen: set[int] = set()
    result: list[tuple[int, str, str]] = []
    for location_id, name, kind in rows:
        if location_id in seen:
            continue
        seen.add(location_id)
        result.append((location_id, name, kind))
    return result


def list_cached_structure_names() -> list[tuple[int, Optional[str]]]:
    """Every structure id this tenant has looked up (RLS-scoped), success or
    failure - name is None for a failed lookup (see get_cached_structure_name).
    Backs GET /logistics/structure-names and the structure-ID picker's option
    list. Read from the location registry; ids registered but never looked up
    are left out."""
    with connect() as conn:
        return conn.execute(
            "SELECT location_id, name FROM location_registry "
            "WHERE kind = 'structure' AND (name IS NOT NULL OR status <> 'pending') ORDER BY name"
        ).fetchall()


def list_structure_system_ids() -> list[tuple[int, Optional[int]]]:
    """Every structure id this tenant has looked up, with whatever
    solar_system_id (GitHub issue #12) was captured for it - None when the
    lookup failed or the response had none. Backs GET /logistics/
    structure-system-ids, which the Logistik page uses to tell "fully
    resolved" apart from "name known, system still missing" (confirmed live,
    2026-09-16 - see do_resolve_structure_name's own `force` docstring)."""
    with connect() as conn:
        return conn.execute(
            "SELECT location_id, solar_system_id FROM location_registry "
            "WHERE kind = 'structure' AND (name IS NOT NULL OR status <> 'pending')"
        ).fetchall()


def set_cached_structure_name(location_id: int, name: Optional[str], solar_system_id: Optional[int] = None) -> None:
    """Records a lookup result for a structure in the location registry: a
    name marks it resolved, None marks a failed lookup (due again at once - no
    error class is known here). solar_system_id (GitHub issue #12) is
    best-effort and only ever overwritten with a non-None value, so a later
    call without one can't blow away a value an earlier call captured. The
    resolver records its own results with error classes and retry dates
    (locations.store); this stays for callers that only know name or none."""
    status = "resolved" if name is not None else "transient"
    with connect() as conn:
        conn.execute(
            "INSERT INTO location_registry (location_id, kind, name, solar_system_id, status, "
            "last_attempt_at, resolved_at) VALUES (?, 'structure', ?, ?, ?, now(), "
            "CASE WHEN ? THEN now() END) "
            "ON CONFLICT (tenant_id, location_id) DO UPDATE SET name = excluded.name, "
            "solar_system_id = COALESCE(excluded.solar_system_id, location_registry.solar_system_id), "
            "status = excluded.status, last_attempt_at = excluded.last_attempt_at, "
            "resolved_at = COALESCE(excluded.resolved_at, location_registry.resolved_at)",
            (location_id, name, solar_system_id, status, name is not None),
        )


def get_structure_system_id(location_id: int) -> Optional[int]:
    """solar_system_id recorded for `location_id` (see
    set_cached_structure_name), None if none was captured."""
    with connect() as conn:
        row = conn.execute(
            "SELECT solar_system_id FROM location_registry WHERE location_id = ?", (location_id,)
        ).fetchone()
    return row[0] if row else None


def load_category_system_ids() -> dict[str, int]:
    """{job_category: solar_system_id} for every job_category_locations entry
    whose structure's solar_system_id is known (location registry) -
    categories with no assigned structure, or one whose system isn't known
    yet, are simply absent (the caller, production/engine.py's _PlanContext,
    falls back to the flat component/manufacturing system split for those).
    GitHub issue #12: "the cost index should be calculated by the system where
    the specific item is being built... can use the systems that are specified
    in logistics" - this is that lookup, one query instead of N."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT jcl.category, r.solar_system_id FROM job_category_locations jcl "
            "JOIN location_registry r ON r.location_id = jcl.location_id "
            "WHERE r.solar_system_id IS NOT NULL"
        ).fetchall()
    return {category: system_id for category, system_id in rows}


def _resolve_locations(rows: list[tuple], location_index: int = 2, owner_index: int = 6) -> list[int]:
    """For each row, walks its own location_id (at `location_index`) up
    through however many nested containers (ship cargo, corp Office,
    personal/station container, ...) it's parented under, to the outermost
    station/structure id - the general fix for GitHub issues #4/#20 (stock
    at a resolved-one-level-only location_id, e.g. a container inside a corp
    hangar, used to read as invisible). `rows` supplies its own parent map
    (`(item_id, owner_name)` at indices 0/`owner_index` -> location_id at
    `location_index`) - correct as long as every container a row could be
    nested under is itself present in `rows`, true for character_assets/
    corp_assets (containers are ordinary assets in the same per-owner table)
    but not for blueprints, whose immediate container lives in the *asset*
    table instead (see replace_blueprints, which builds parent_of from there
    instead).

    Keyed on `(item_id, owner_name)`, not item_id alone: confirmed live
    (2026-09-08) - CCP's item_id for a non-singleton (stackable) asset is
    NOT guaranteed globally unique across different owners at the same
    location, only that this app's own schema comments assumed it was
    (phase1_schema.sql's "column-only bucket" note) - two real characters
    both had a "Hangar" stack of the same type_id at C-J sharing one
    item_id (different quantities, so genuinely two different stacks, not
    a duplicate fetch). A container can only ever be the parent of items
    the *same* owner's own asset list references, so scoping the lookup to
    (item_id, owner_name) can't pick up the wrong owner's colliding id.

    Capped at 10 hops as a defensive bound against a cyclical edge case, not
    a realistic EVE nesting depth (mirrors the walk this replaces, formerly
    duplicated per-query in esi_stock_at_location)."""
    parent_of = {(row[0], row[owner_index]): row[location_index] for row in rows}
    resolved = []
    for row in rows:
        owner = row[owner_index]
        root = row[location_index]
        hops = 0
        while (root, owner) in parent_of and hops < 10:
            root = parent_of[(root, owner)]
            hops += 1
        resolved.append(root)
    return resolved


def _resolve_hangar_flags(rows: list[tuple], location_index: int = 2, flag_index: int = 3,
                           type_index: int = 1, owner_index: int = 6) -> list[str]:
    """For each row, the *hangar-division* location_flag it should be
    counted under for allowed_flags/assets_at_flag filtering - NOT simply
    the row's own raw location_flag, which is meaningless once an item is
    nested inside a container/ship (e.g. "Unlocked"): a container itself
    carries the real division flag (e.g. "CorpSAG1"), and everything placed
    inside it inherits that division without its own row ever mentioning it.
    Filtering on the raw column (the original allowed_flags implementation)
    silently dropped anything nested one level deeper than the flagged
    container - the exact same bug class _resolve_locations/resolved_location_id
    already fixed for GitHub issue #4/#20, reintroduced here because
    allowed_flags shipped without going through the same resolution.

    Walks the same (item_id, owner_name)-keyed parent_of chain as
    _resolve_locations (see its own docstring for why owner_name is part of
    the key - item_id alone can collide across different owners), but
    instead of returning the outermost id, returns the *flag* of the row
    one level inside the outermost tracked ancestor when that ancestor is a
    corp Office (OFFICE_TYPE_ID) - a corp Office's own row flag is always
    the fixed system value "OfficeFolder", never a real division; the row
    parented directly under the Office (CorpSAG1..7) is what actually names
    the division, and everything nested deeper than that inherits it. For a
    personal hangar (no Office involved), the outermost tracked ancestor's
    own flag ("Hangar") already *is* the answer - it isn't Office-anchored,
    so no back-off needed. An un-nested row (already the outermost ancestor)
    simply returns its own flag either way, identical to today's raw-column
    behaviour - only nested rows differ."""
    by_item = {(row[0], row[owner_index]): row for row in rows}
    resolved = []
    for row in rows:
        owner = row[owner_index]
        current = row
        previous = row
        hops = 0
        while (current[location_index], owner) in by_item and hops < 10:
            previous = current
            current = by_item[(current[location_index], owner)]
            hops += 1
        if current[type_index] == OFFICE_TYPE_ID and previous is not current:
            resolved.append(previous[flag_index])
        else:
            resolved.append(current[flag_index])
    return resolved


# --------------------------------------------------- Production: ESI-derived stock
# Character-centric ESI access Phase 2: every per-owner snapshot write
# deletes only that owner's partition, then inserts that owner's rows
# (with owner-id columns populated). Never `DELETE FROM {table}` with no
# owner predicate. Failed fetch is the caller's job: do not call these
# (decision 6). replace_character_slots stays an UPSERT (#39).

_CHAR_ASSET_TABLES = frozenset({
    "character_assets",
})
_CORP_ASSET_TABLES = frozenset({
    "corp_assets",
})
_ASSET_TABLES = _CHAR_ASSET_TABLES | _CORP_ASSET_TABLES
_CHAR_JOB_TABLES = frozenset({"character_industry_jobs"})
_CORP_JOB_TABLES = frozenset({"corp_industry_jobs"})
_JOB_TABLES = _CHAR_JOB_TABLES | _CORP_JOB_TABLES
_CHAR_BP_TABLES = frozenset({"character_blueprints"})
_CORP_BP_TABLES = frozenset({"corp_blueprints"})
_BP_TABLES = _CHAR_BP_TABLES | _CORP_BP_TABLES


def _int_in_clause(ids: list[int]) -> tuple[str, list[int]]:
    if not ids:
        return "", []
    return "(" + ",".join("?" * len(ids)) + ")", list(ids)


def _remove_moved_items(conn, table: str, items: list[tuple]) -> list[tuple]:
    """Delete rows of `table` that are the same physical item as one of
    `items` `(item_id, type_id, quantity, singleton)` and return their
    `(owner_character_id, owner_corporation_id)`.

    Call it after the syncing owner's own partition is gone, so every match
    belongs to another owner whose snapshot is older than this ESI read.
    Same item = same item_id and type_id, and either a singleton (a ship, a
    fitted module, a blueprint original or copy) or the same quantity (a
    stack moved whole, e.g. a moved ship's cargo). A stack with another
    quantity is left alone: c25e265 saw two owners' stacks share one item_id
    with different quantities (docs/phase1_schema.sql, character_assets)."""
    removed: list[tuple] = []
    chunk = 2000
    for start in range(0, len(items), chunk):
        part = items[start:start + chunk]
        values = ",".join("(?::bigint, ?::integer, ?::bigint, ?::boolean)" for _ in part)
        params: list = []
        for item_id, type_id, quantity, singleton in part:
            params += [int(item_id), type_id, quantity, bool(singleton)]
        removed += conn.execute(
            f"DELETE FROM {table} t USING (VALUES {values}) AS v(item_id, type_id, quantity, singleton) "
            "WHERE t.item_id = v.item_id AND t.type_id = v.type_id "
            "AND (v.singleton OR t.quantity = v.quantity) "
            "RETURNING t.owner_character_id, t.owner_corporation_id",
            params,
        ).fetchall()
    return removed


def _request_owner_refresh(conn, owners: list[tuple], data_kind: str) -> None:
    """Mark `data_kind` due for the owners whose rows a newer sync took over:
    their snapshot is known to be stale, so the scheduler fetches it at the
    next tick instead of after the tier interval (esi_data/orchestrator.py
    `_kind_is_due`). Legacy rows without an owner id are skipped."""
    keys = {
        ("character", int(char_id)) if char_id is not None else ("corporation", int(corp_id))
        for char_id, corp_id in owners
        if char_id is not None or corp_id is not None
    }
    for owner_type, owner_id in sorted(keys):
        conn.execute(
            "UPDATE esi_freshness SET refresh_requested_at = now() "
            "WHERE owner_type = ? AND owner_id = ? AND data_kind = ?",
            (owner_type, owner_id, data_kind),
        )


def _delete_owner_partition(
    conn,
    table: str,
    *,
    id_column: str,
    owner_id: Optional[int],
    name_column: Optional[str] = None,
    owner_name: Optional[str] = None,
    null_pk_column: Optional[str] = None,
    null_pk_values: Optional[list[int]] = None,
) -> None:
    """Delete this owner's rows, including pre-Phase-1 NULL-id rows that
    can be attributed to them without touching another owner.

    Identity for NULL-id rows is `name_column = owner_name` (assets,
    sell orders, character jobs via installer_id) and/or incoming
    primary keys (`null_pk_column IN (...)`) for tables that have no
    name (blueprints, corp jobs) — that second arm only prevents the
    insert colliding; vanished NULL-id rows on those tables cannot be
    attributed safely.
    """
    if owner_id is None and owner_name is None and not null_pk_values:
        raise ValueError(f"refusing unqualified DELETE FROM {table}")
    clauses: list[str] = []
    params: list = []
    if owner_id is not None:
        clauses.append(f"{id_column} = ?")
        params.append(owner_id)
    # `owner_name` is the identity value: a string (assets, orders,
    # source_role; empty string is a real stored owner_name) or an int
    # (character jobs' installer_id).
    if name_column and owner_name is not None:
        if owner_id is not None:
            clauses.append(f"({id_column} IS NULL AND {name_column} = ?)")
        else:
            clauses.append(f"{name_column} = ?")
        params.append(owner_name)
    if null_pk_column and null_pk_values:
        in_sql, in_params = _int_in_clause(null_pk_values)
        if owner_id is not None:
            clauses.append(f"({id_column} IS NULL AND {null_pk_column} IN {in_sql})")
        else:
            clauses.append(f"{null_pk_column} IN {in_sql}")
        params.extend(in_params)
    if not clauses:
        raise ValueError(f"refusing unqualified DELETE FROM {table}")
    conn.execute(f"DELETE FROM {table} WHERE {' OR '.join(clauses)}", params)


def _delete_doctrine_contract_partition(
    conn,
    *,
    owner_character_id: Optional[int] = None,
    owner_corporation_id: Optional[int] = None,
    owner_name: Optional[str] = None,
    incoming_ids: Optional[list[int]] = None,
    for_corporation: Optional[bool] = None,
) -> None:
    """Delete one owner's doctrine_contracts rows and their items/deviations.

    Character identity for NULL-id rows is `source_role`; corp NULL-id rows
    also match incoming contract_ids so the insert cannot collide. Vanished
    NULL-id corp contracts with a different source_role cannot be attributed
    without touching another owner.
    """
    incoming_ids = incoming_ids or []
    clauses: list[str] = []
    params: list = []
    if owner_character_id is not None:
        clauses.append("owner_character_id = ?")
        params.append(owner_character_id)
        if owner_name:
            clauses.append(
                "(owner_character_id IS NULL AND source_role = ? AND for_corporation = false)"
            )
            params.append(owner_name)
    elif owner_corporation_id is not None:
        clauses.append("owner_corporation_id = ?")
        params.append(owner_corporation_id)
        if owner_name:
            clauses.append(
                "(owner_corporation_id IS NULL AND source_role = ? AND for_corporation = true)"
            )
            params.append(owner_name)
        if incoming_ids:
            in_sql, in_params = _int_in_clause(incoming_ids)
            clauses.append(f"(owner_corporation_id IS NULL AND contract_id IN {in_sql})")
            params.extend(in_params)
    elif owner_name:
        if for_corporation is True:
            clauses.append("source_role = ? AND for_corporation = true")
        elif for_corporation is False:
            clauses.append("source_role = ? AND for_corporation = false")
        else:
            clauses.append("source_role = ?")
        params.append(owner_name)
    else:
        raise ValueError("refusing unqualified DELETE FROM doctrine_contracts")
    if not clauses:
        raise ValueError("refusing unqualified DELETE FROM doctrine_contracts")
    where = " OR ".join(clauses)
    conn.execute(
        "DELETE FROM doctrine_contract_deviations WHERE contract_id IN "
        f"(SELECT contract_id FROM doctrine_contracts WHERE {where})",
        params,
    )
    conn.execute(
        "DELETE FROM doctrine_contract_items WHERE contract_id IN "
        f"(SELECT contract_id FROM doctrine_contracts WHERE {where})",
        params,
    )
    conn.execute(f"DELETE FROM doctrine_contracts WHERE {where}", params)


def delete_owner_snapshot_rows(
    table: str,
    *,
    owner_character_id: Optional[int] = None,
    owner_corporation_id: Optional[int] = None,
    owner_name: Optional[str] = None,
) -> None:
    """Clear one owner's partition (age-limit stale clear, tests)."""
    allowed = _ASSET_TABLES | _JOB_TABLES | _BP_TABLES | {
        "character_sell_orders", "esi_wallet_transactions", "esi_wallet_journal",
        "doctrine_contracts", "character_wallet_balances", "corp_wallet_balances",
        "character_standings", "character_loyalty_points",
        "character_skills", "character_attributes", "character_skillqueue", "character_pi_colonies",
        "character_clone_meta", "character_jump_clones", "character_jump_clone_implants", "character_implants",
        "character_notifications", "character_notification_reads", "corp_divisions",
    }
    if table not in allowed:
        raise ValueError(f"not a per-owner snapshot table: {table}")
    with connect() as conn:
        if table in ("esi_wallet_transactions", "esi_wallet_journal",
                      "character_wallet_balances", "corp_wallet_balances",
                      "character_standings", "character_loyalty_points",
                      "character_skills", "character_attributes", "character_skillqueue", "character_pi_colonies",
                      "character_clone_meta", "character_jump_clones", "character_jump_clone_implants", "character_implants",
                      "character_notifications", "character_notification_reads", "corp_divisions"):
            col = "owner_character_id" if owner_character_id is not None else "owner_corporation_id"
            oid = owner_character_id if owner_character_id is not None else owner_corporation_id
            if oid is None:
                raise ValueError(f"refusing unqualified DELETE FROM {table}")
            conn.execute(f"DELETE FROM {table} WHERE {col} = ?", (oid,))
            return
        if table == "doctrine_contracts":
            _delete_doctrine_contract_partition(
                conn,
                owner_character_id=owner_character_id,
                owner_corporation_id=owner_corporation_id,
                owner_name=owner_name,
                incoming_ids=[],
            )
            return
        is_character = (
            table in _CHAR_ASSET_TABLES
            or table in _CHAR_JOB_TABLES
            or table in _CHAR_BP_TABLES
            or (table == "character_sell_orders" and owner_corporation_id is None)
        )
        id_column = "owner_character_id" if is_character else "owner_corporation_id"
        owner_id = owner_character_id if is_character else owner_corporation_id
        if table in _CHAR_JOB_TABLES:
            name_column: Optional[str] = "installer_id"
            name_value: Optional[object] = owner_character_id
        elif table in _ASSET_TABLES:
            name_column, name_value = "owner_name", owner_name
        elif table == "character_sell_orders":
            name_column, name_value = "character_name", owner_name
        else:
            name_column, name_value = None, None
        _delete_owner_partition(
            conn, table, id_column=id_column, owner_id=owner_id,
            name_column=name_column, owner_name=name_value,
        )


def replace_assets(
    table: str,
    rows: list[tuple],
    *,
    owner_character_id: Optional[int] = None,
    owner_corporation_id: Optional[int] = None,
    owner_name: Optional[str] = None,
) -> None:
    """`rows`: (item_id, type_id, location_id, location_flag, quantity,
    is_blueprint_copy, owner_name[, is_singleton[, item_name]]) -
    is_singleton defaults to False and item_name (ESI /assets/names,
    docs/ASSET_MANAGER_PLAN.md D6) to None when omitted; assembled_or_fitted (see assembled_or_fitted_flags)
    is computed here from it. resolved_location_id (GitHub issue #4/
    #20) and resolved_hangar_flag (the corp-hangar-division flag a nested
    item should actually be counted under - see _resolve_hangar_flags) are
    both computed here, not by the caller, so every existing/future caller
    (esi_sync.py, tests) gets them automatically just by going through this
    one function.

    Partitioned by owner (Phase 2). `owner_character_id` /
    `owner_corporation_id` are stamped on every insert so the table
    converges after one successful sync per owner. NULL-id pre-deploy
    rows for *this* owner are included in the delete via `owner_name`;
    another owner's NULL-id rows are not.
    """
    assert table in _ASSET_TABLES
    is_character = table in _CHAR_ASSET_TABLES
    if owner_character_id is None and owner_corporation_id is None:
        if not rows:
            raise ValueError(f"refusing unqualified DELETE FROM {table}")
        by_name: dict[str, list[tuple]] = {}
        for row in rows:
            by_name.setdefault(row[6] or "", []).append(row)
        for name, group in by_name.items():
            _replace_assets_one(
                table, group, is_character=is_character,
                owner_character_id=None, owner_corporation_id=None, owner_name=name,
            )
        return
    if owner_name is None and rows:
        owner_name = rows[0][6]
    _replace_assets_one(
        table, rows, is_character=is_character,
        owner_character_id=owner_character_id,
        owner_corporation_id=owner_corporation_id,
        owner_name=owner_name,
    )


def count_owner_snapshot_rows(table: str, owner_id: int) -> int:
    """Rows currently stored for one owner in an asset or blueprint snapshot
    table (rows with the owner id only, legacy NULL-id rows are not counted)."""
    assert table in _ASSET_TABLES or table in _BP_TABLES
    is_character = table in _CHAR_ASSET_TABLES or table in _CHAR_BP_TABLES
    id_column = "owner_character_id" if is_character else "owner_corporation_id"
    with connect() as conn:
        row = conn.execute(
            f"SELECT COUNT(*) FROM {table} WHERE {id_column} = ?", (owner_id,),
        ).fetchone()
    return int(row[0])


def _replace_assets_one(
    table: str,
    rows: list[tuple],
    *,
    is_character: bool,
    owner_character_id: Optional[int],
    owner_corporation_id: Optional[int],
    owner_name: Optional[str],
) -> None:
    singletons = [bool(row[7]) if len(row) > 7 else False for row in rows]
    item_names = [row[8] if len(row) > 8 else None for row in rows]
    rows = [tuple(row[:7]) for row in rows]
    resolved_locations = _resolve_locations(rows, location_index=2) if rows else []
    resolved_flags = _resolve_hangar_flags(rows, location_index=2, flag_index=3, type_index=1) if rows else []
    excluded = assembled_or_fitted_flags(
        [(row[1], row[3], singleton) for row, singleton in zip(rows, singletons)]) if rows else []
    id_column = "owner_character_id" if is_character else "owner_corporation_id"
    owner_id = owner_character_id if is_character else owner_corporation_id
    insert_char = owner_character_id if is_character else None
    insert_corp = owner_corporation_id if not is_character else None
    with connect() as conn:
        _delete_owner_partition(
            conn, table, id_column=id_column, owner_id=owner_id,
            name_column="owner_name", owner_name=owner_name,
        )
        # An item moved here from another owner of the tenant is still in
        # that owner's older snapshot until it syncs again, and would count
        # twice (valuation, Asset Manager). This read is the newest.
        moved = [
            (int(row[0]), row[1], row[4], singleton)
            for row, singleton in zip(rows, singletons)
        ]
        displaced: list[tuple] = []
        for other_table in ("character_assets", "corp_assets"):
            displaced += _remove_moved_items(conn, other_table, moved)
        _request_owner_refresh(conn, displaced, "assets")
        conn.executemany(
            f"INSERT INTO {table} (item_id, type_id, location_id, location_flag, quantity, "
            "is_blueprint_copy, owner_name, resolved_location_id, resolved_hangar_flag, "
            "owner_character_id, owner_corporation_id, is_singleton, assembled_or_fitted, item_name) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                row + (loc, flag, insert_char, insert_corp, singleton, skip, name)
                for row, loc, flag, singleton, skip, name in zip(
                    rows, resolved_locations, resolved_flags, singletons, excluded, item_names)
            ],
        )


def replace_industry_jobs(
    table: str,
    rows: list[tuple],
    *,
    owner_character_id: Optional[int] = None,
    owner_corporation_id: Optional[int] = None,
) -> None:
    """`rows`: (job_id, activity_id, blueprint_type_id, product_type_id, runs,
    output_location_id, status, end_date, start_date, installer_id,
    installer_name[, probability]) - probability (ESI's invention success
    chance) is optional so older 11-field callers keep working."""
    assert table in _JOB_TABLES
    rows = [tuple(r) if len(r) == 12 else tuple(r) + (None,) for r in rows]
    is_character = table in _CHAR_JOB_TABLES
    if owner_character_id is None and owner_corporation_id is None and rows:
        if is_character:
            by_installer: dict[int, list[tuple]] = {}
            for row in rows:
                by_installer.setdefault(int(row[9]), []).append(row)
            for installer_id, group in by_installer.items():
                replace_industry_jobs(
                    table, group, owner_character_id=installer_id,
                )
            return
        raise ValueError("replace_industry_jobs on corp tables requires owner_corporation_id")
    id_column = "owner_character_id" if is_character else "owner_corporation_id"
    owner_id = owner_character_id if is_character else owner_corporation_id
    insert_char = owner_character_id if is_character else None
    insert_corp = owner_corporation_id if not is_character else None
    with connect() as conn:
        if is_character:
            _delete_owner_partition(
                conn, table, id_column=id_column, owner_id=owner_id,
                name_column="installer_id", owner_name=owner_character_id,
            )
        else:
            _delete_owner_partition(
                conn, table, id_column=id_column, owner_id=owner_id,
                null_pk_column="job_id",
                null_pk_values=[int(r[0]) for r in rows],
            )
        conn.executemany(
            f"INSERT INTO {table} (job_id, activity_id, blueprint_type_id, product_type_id, runs, "
            "output_location_id, status, end_date, start_date, installer_id, installer_name, "
            "probability, owner_character_id, owner_corporation_id) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [row + (insert_char, insert_corp) for row in rows],
        )


def replace_character_slots(rows: list[tuple]) -> None:
    """rows: [(character_name, manufacturing_slots, reaction_slots, science_slots), ...].

    GitHub issue #39: UPSERT instead of the old delete-then-reinsert, so a
    character's excluded_from_planning flag (see set_character_slot_excluded
    below) survives every ESI re-sync instead of silently resetting to the
    column default each time - delete+reinsert would otherwise blow the flag
    away, the same bug class resolved_location_id/solar_system_id already
    hit for other synced tables. Still removes rows for characters no
    longer registered (same end result delete+reinsert had for anyone not
    in `rows`), just via an explicit NOT IN delete instead of wiping
    everything first.

    Phase 2 partitioned writes do NOT convert this to delete-by-owner: a
    rewrite that made slots "consistent with the other tables" would
    re-break #39. Skills still update slot counts; they must not recreate
    the row."""
    with connect() as conn:
        names = [r[0] for r in rows]
        if names:
            placeholders = ",".join("?" * len(names))
            conn.execute(f"DELETE FROM character_slots WHERE character_name NOT IN ({placeholders})", names)
        else:
            conn.execute("DELETE FROM character_slots")
        conn.executemany(
            "INSERT INTO character_slots (character_name, manufacturing_slots, reaction_slots, science_slots) "
            "VALUES (?,?,?,?) "
            "ON CONFLICT (tenant_id, character_name) DO UPDATE SET "
            "manufacturing_slots=excluded.manufacturing_slots, reaction_slots=excluded.reaction_slots, "
            "science_slots=excluded.science_slots",
            rows,
        )


def load_character_slots() -> list[tuple]:
    """Returns [(character_name, manufacturing_slots, reaction_slots, science_slots,
    excluded_from_planning), ...]."""
    with connect() as conn:
        return conn.execute(
            "SELECT character_name, manufacturing_slots, reaction_slots, science_slots, excluded_from_planning "
            "FROM character_slots ORDER BY character_name"
        ).fetchall()


def set_character_slot_excluded(character_name: str, excluded: bool) -> None:
    """Toggles GitHub issue #39's per-character exclusion flag - a no-op if
    `character_name` isn't a currently-synced producer character (matches
    this app's general preference for idempotent, non-raising toggles over
    an ActionError for a purely cosmetic "nothing to update" case)."""
    with connect() as conn:
        conn.execute(
            "UPDATE character_slots SET excluded_from_planning = ? WHERE character_name = ?",
            (excluded, character_name),
        )


def get_manufactured_product_of_blueprint(blueprint_type_id: int) -> Optional[int]:
    """The one product a blueprint/formula makes (manufacturing or reaction),
    or None when `blueprint_type_id` is not a blueprint or makes more than one
    product. Used where a user typed a blueprint's name but the row is keyed
    by the product (manual blueprint copy costs)."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT DISTINCT product_type_id FROM sde_blueprint_products "
            "WHERE blueprint_type_id = ? AND activity_id IN (1, 11)",
            (blueprint_type_id,),
        ).fetchall()
    return int(rows[0][0]) if len(rows) == 1 else None


@lru_cache(maxsize=None)
def get_product_quantity(blueprint_type_id: int, activity_id: int, product_type_id: int) -> Optional[float]:
    """Static SDE data, cached like the other SDE lookups and cleared by
    replace_sde_data()."""
    with connect() as conn:
        row = conn.execute(
            "SELECT quantity FROM sde_blueprint_products "
            "WHERE blueprint_type_id = ? AND activity_id = ? AND product_type_id = ?",
            (blueprint_type_id, activity_id, product_type_id),
        ).fetchone()
    return row[0] if row else None


def list_industry_jobs(owner_character_ids: Optional[list[int]] = None,
                        owner_corporation_ids: Optional[list[int]] = None) -> list[tuple]:
    """Returns every active character + corp industry job, each with the
    product's type_name joined in: (job_id, activity_id, blueprint_type_id,
    product_type_id, type_name, runs, output_location_id, status, end_date,
    start_date, installer_name).

    `owner_character_ids`/`owner_corporation_ids`: see `_owner_id_clause` -
    both None (the default) is unfiltered."""
    with connect() as conn:
        rows = []
        for table in ("character_industry_jobs", "corp_industry_jobs"):
            id_clause, id_params = _owner_id_clause(table, owner_character_ids, owner_corporation_ids)
            where_clause = f"WHERE {id_clause[5:]}" if id_clause else ""
            rows.extend(conn.execute(
                f"SELECT j.job_id, j.activity_id, j.blueprint_type_id, j.product_type_id, "
                f"t.type_name, j.runs, j.output_location_id, j.status, j.end_date, "
                f"j.start_date, j.installer_name "
                f"FROM {table} j LEFT JOIN sde_types t ON t.type_id = j.product_type_id "
                f"{where_clause}",
                id_params,
            ).fetchall())
    return rows


def replace_blueprints(
    table: str,
    rows: list[tuple],
    *,
    owner_character_id: Optional[int] = None,
    owner_corporation_id: Optional[int] = None,
) -> None:
    """`rows`: (item_id, type_id, location_id, location_flag, quantity,
    material_efficiency, time_efficiency, runs). resolved_location_id
    (GitHub issue #20 - a BPC sitting inside a container read as "missing"
    from Invention Logistics, since only the container's own item_id was
    stored) is resolved against the *matching asset table*
    (character_assets for character_blueprints, corp_assets for
    corp_blueprints) - a blueprint's immediate container is always a
    regular asset there, never another blueprint. Depends on that asset
    table already being synced for this run; production/esi_sync.py's
    sync_esi already calls replace_assets before replace_blueprints for
    each of character/corp, so this is always fresh, not stale, in the one
    real caller. If the matching asset table is empty (e.g. this function
    called standalone, as in tests), every row simply resolves to its own
    unwrapped location_id - never worse than the pre-fix behavior.

    Partitioned by owner (Phase 2). Blueprints have no owner_name; NULL-id
    rows that collide with an incoming item_id are deleted, but vanished
    NULL-id rows cannot be attributed without touching another owner."""
    assert table in _BP_TABLES
    is_character = table in _CHAR_BP_TABLES
    asset_table = "character_assets" if is_character else "corp_assets"
    id_column = "owner_character_id" if is_character else "owner_corporation_id"
    owner_id = owner_character_id if is_character else owner_corporation_id
    insert_char = owner_character_id if is_character else None
    insert_corp = owner_corporation_id if not is_character else None
    # ESI can repeat an item at a page boundary; the PK is (tenant_id,
    # item_id), so keep the last copy of each.
    rows = list({int(r[0]): r for r in rows}.values())
    incoming_ids = [int(r[0]) for r in rows]
    with connect() as conn:
        parent_of = dict(conn.execute(f"SELECT item_id, location_id FROM {asset_table}").fetchall())
        _delete_owner_partition(
            conn, table, id_column=id_column, owner_id=owner_id,
            null_pk_column="item_id",
            null_pk_values=incoming_ids,
        )
        # A blueprint moved to this owner from another owner of the same
        # tenant is still in that owner's older snapshot. The PK has no owner
        # column, so the insert would fail - and two stale snapshots holding
        # each other's items would then block both owners for good. This
        # sync's ESI read is the newest, so the item belongs to this owner.
        displaced: list[tuple] = []
        for start in range(0, len(incoming_ids), 5000):
            in_sql, in_params = _int_in_clause(incoming_ids[start:start + 5000])
            displaced += conn.execute(
                f"DELETE FROM {table} WHERE item_id IN {in_sql} "
                "RETURNING owner_character_id, owner_corporation_id", in_params,
            ).fetchall()
        # A move between a character and a corporation crosses tables.
        # quantity -1 / -2 is an original / copy, i.e. one physical item.
        other_table = "corp_blueprints" if is_character else "character_blueprints"
        displaced += _remove_moved_items(conn, other_table, [
            (int(r[0]), r[1], r[4], r[4] is not None and int(r[4]) < 0) for r in rows
        ])
        _request_owner_refresh(conn, displaced, "blueprints")
        resolved_rows = []
        for row in rows:
            root = row[2]  # location_id
            hops = 0
            while root in parent_of and hops < 10:
                root = parent_of[root]
                hops += 1
            resolved_rows.append(row + (root, insert_char, insert_corp))
        conn.executemany(
            f"INSERT INTO {table} (item_id, type_id, location_id, location_flag, quantity, "
            "material_efficiency, time_efficiency, runs, resolved_location_id, "
            "owner_character_id, owner_corporation_id) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            resolved_rows,
        )


def replace_sell_orders(
    rows: list[tuple],
    *,
    owner_character_id: Optional[int] = None,
    owner_corporation_id: Optional[int] = None,
    owner_name: Optional[str] = None,
) -> None:
    """`rows`: (order_id, type_id, location_id, region_id, volume_remain,
    character_name). Corp orders use `character_name = "{corp} (corp)"` and
    `    owner_corporation_id`. Partitioned by owner (Phase 2)."""
    if owner_character_id is None and owner_corporation_id is None:
        if not rows:
            raise ValueError("refusing unqualified DELETE FROM character_sell_orders")
        by_name: dict[str, list[tuple]] = {}
        for row in rows:
            by_name.setdefault(row[5] or "", []).append(row)
        for name, group in by_name.items():
            _replace_sell_orders_one(
                group, owner_character_id=None, owner_corporation_id=None,
                owner_name=name,
            )
        return
    if owner_name is None and rows:
        owner_name = rows[0][5]
    _replace_sell_orders_one(
        rows, owner_character_id=owner_character_id,
        owner_corporation_id=owner_corporation_id, owner_name=owner_name,
    )


def _replace_sell_orders_one(
    rows: list[tuple],
    *,
    owner_character_id: Optional[int],
    owner_corporation_id: Optional[int],
    owner_name: Optional[str],
) -> None:
    is_character = owner_corporation_id is None
    id_column = "owner_character_id" if is_character else "owner_corporation_id"
    owner_id = owner_character_id if is_character else owner_corporation_id
    insert_char = owner_character_id if is_character else None
    insert_corp = owner_corporation_id if not is_character else None
    with connect() as conn:
        _delete_owner_partition(
            conn, "character_sell_orders", id_column=id_column, owner_id=owner_id,
            name_column="character_name", owner_name=owner_name,
        )
        conn.executemany(
            "INSERT INTO character_sell_orders (order_id, type_id, location_id, region_id, "
            "volume_remain, character_name, owner_character_id, owner_corporation_id) "
            "VALUES (?,?,?,?,?,?,?,?)",
            [row + (insert_char, insert_corp) for row in rows],
        )


def list_esi_sharing(tool_key: Optional[str] = None) -> list[tuple[str, int, str, str]]:
    """`(owner_type, owner_id, data_kind, tool_key)` for the current tenant.

    `tool_key` None returns every sharing row. The accessor filters with the
    same columns; this listing is the orchestrator's "what to refresh".
    """
    with connect() as conn:
        if tool_key is None:
            rows = conn.execute(
                "SELECT owner_type, owner_id, data_kind, tool_key FROM esi_sharing "
                "ORDER BY owner_type, owner_id, data_kind, tool_key"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT owner_type, owner_id, data_kind, tool_key FROM esi_sharing "
                "WHERE tool_key = ? "
                "ORDER BY owner_type, owner_id, data_kind",
                (tool_key,),
            ).fetchall()
    return [(r[0], int(r[1]), r[2], r[3]) for r in rows]


def upsert_esi_sharing(
    owner_type: str, owner_id: int, data_kind: str, tool_key: str,
) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO esi_sharing (owner_type, owner_id, data_kind, tool_key) "
            "VALUES (?,?,?,?) ON CONFLICT DO NOTHING",
            (owner_type, owner_id, data_kind, tool_key),
        )


def delete_esi_sharing(
    owner_type: str, owner_id: int, data_kind: str, tool_key: str,
) -> None:
    with connect() as conn:
        conn.execute(
            "DELETE FROM esi_sharing "
            "WHERE owner_type = ? AND owner_id = ? AND data_kind = ? AND tool_key = ?",
            (owner_type, owner_id, data_kind, tool_key),
        )


def list_esi_freshness() -> list[tuple]:
    """`(owner_type, owner_id, data_kind, last_success_at, last_attempt_at,
    last_error, data_as_of)`. `data_as_of` falls back to `last_success_at`
    for rows written before the column existed."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT owner_type, owner_id, data_kind, last_success_at, "
            "last_attempt_at, last_error, COALESCE(data_as_of, last_success_at) "
            "FROM esi_freshness ORDER BY owner_type, owner_id, data_kind"
        ).fetchall()

    def _iso(value):
        return value.isoformat() if hasattr(value, "isoformat") else value

    return [
        (r[0], int(r[1]), r[2], _iso(r[3]), _iso(r[4]), r[5], _iso(r[6]))
        for r in rows
    ]


def list_esi_next_fetch_after() -> dict[tuple[str, int, str], datetime]:
    """`{(owner_type, owner_id, data_kind): next_fetch_after}` (aware UTC) for
    rows that carry an `Expires` lower bound."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT owner_type, owner_id, data_kind, next_fetch_after "
            "FROM esi_freshness WHERE next_fetch_after IS NOT NULL"
        ).fetchall()
    return {(r[0], int(r[1]), r[2]): r[3] for r in rows}


def list_esi_refresh_requests() -> dict[tuple[str, int, str], datetime]:
    """`{(owner_type, owner_id, data_kind): refresh_requested_at}` (aware UTC)
    for pairs whose request is newer than their last attempt."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT owner_type, owner_id, data_kind, refresh_requested_at "
            "FROM esi_freshness WHERE refresh_requested_at IS NOT NULL "
            "AND (last_attempt_at IS NULL OR refresh_requested_at > last_attempt_at)"
        ).fetchall()
    return {(r[0], int(r[1]), r[2]): r[3] for r in rows}


def list_esi_failure_counts() -> dict[tuple[str, int, str], int]:
    """`{(owner_type, owner_id, data_kind): consecutive_failures}` for rows with
    at least one transient failure in a row."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT owner_type, owner_id, data_kind, consecutive_failures "
            "FROM esi_freshness WHERE consecutive_failures > 0"
        ).fetchall()
    return {(r[0], int(r[1]), r[2]): int(r[3]) for r in rows}


def list_esi_character_capabilities() -> list[tuple[int, str]]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT character_id, capability_key FROM esi_character_capabilities "
            "ORDER BY character_id, capability_key"
        ).fetchall()
    return [(int(r[0]), r[1]) for r in rows]


def mark_esi_character_removed(character_id: int) -> None:
    """Remember that `character_id` was removed on the Characters page (its
    sharing rows stay). Removing it again moves `removed_at` forward."""
    with connect() as conn:
        conn.execute(
            "INSERT INTO esi_removed_characters (character_id, removed_at) VALUES (?, now()) "
            "ON CONFLICT (tenant_id, character_id) DO UPDATE SET removed_at = EXCLUDED.removed_at",
            (int(character_id),),
        )


def list_esi_removed_characters() -> dict[int, object]:
    """character_id -> removed_at for the current tenant."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT character_id, removed_at FROM esi_removed_characters ORDER BY character_id"
        ).fetchall()
    return {int(r[0]): r[1] for r in rows}


def upsert_esi_character_capability(character_id: int, capability_key: str) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO esi_character_capabilities (character_id, capability_key) "
            "VALUES (?,?) ON CONFLICT DO NOTHING",
            (character_id, capability_key),
        )


def delete_esi_character_capability(character_id: int, capability_key: str) -> None:
    with connect() as conn:
        conn.execute(
            "DELETE FROM esi_character_capabilities "
            "WHERE character_id = ? AND capability_key = ?",
            (character_id, capability_key),
        )


def upsert_esi_freshness(
    owner_type: str,
    owner_id: int,
    data_kind: str,
    *,
    success: bool,
    error: Optional[str] = None,
    now: Optional[str] = None,
    data_as_of: Optional[datetime] = None,
    transient: bool = False,
    next_fetch_after: Optional[datetime] = None,
) -> None:
    """Per-(owner, kind) freshness (decision 5). `transient` marks a failure
    as a short-lived ESI problem: it adds one to `consecutive_failures`; any
    other outcome resets that count to 0. Success advances
    `last_success_at` and clears `last_error`. Failure records `last_error`
    and leaves `last_success_at` unchanged so the age-limit clear still
    measures time since the last good fetch (decision 6).

    `data_as_of` is when ESI generated the fetched data (its `Last-Modified`).
    A success without one stores the fetch time; it is never later than the
    fetch time. A failure leaves it unchanged.

    `next_fetch_after` is the latest `Expires` of that fetch. A success
    replaces it (None = no usable header, so the old value must not keep
    blocking); a failure leaves it unchanged."""
    ts = now or datetime.now(timezone.utc).isoformat()
    last_success = ts if success else None
    last_error = None if success else (error or "fetch failed")
    as_of = None
    if success:
        fetched = datetime.fromisoformat(ts)
        as_of = min(data_as_of, fetched) if data_as_of is not None else fetched
    with connect() as conn:
        conn.execute(
            "INSERT INTO esi_freshness "
            "(owner_type, owner_id, data_kind, last_success_at, last_attempt_at, last_error, "
            "data_as_of, consecutive_failures, next_fetch_after) "
            "VALUES (?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT (tenant_id, owner_type, owner_id, data_kind) DO UPDATE SET "
            "last_attempt_at = excluded.last_attempt_at, "
            "last_success_at = COALESCE(excluded.last_success_at, esi_freshness.last_success_at), "
            "last_error = excluded.last_error, "
            "data_as_of = COALESCE(excluded.data_as_of, esi_freshness.data_as_of), "
            "consecutive_failures = CASE WHEN ? THEN esi_freshness.consecutive_failures + 1 "
            "ELSE 0 END, "
            "next_fetch_after = CASE WHEN ? THEN excluded.next_fetch_after "
            "ELSE esi_freshness.next_fetch_after END",
            (owner_type, owner_id, data_kind, last_success, ts, last_error, as_of,
             1 if (transient and not success) else 0,
             next_fetch_after if success else None,
             bool(transient and not success), bool(success)),
        )


def record_esi_attempt(
    owner_type: str, owner_id: int, data_kind: str, *, now: Optional[str] = None,
) -> None:
    """Stamp `last_attempt_at` only - success timestamp and `last_error` are
    left untouched. Used for kinds the orchestrator could not even try (no
    token holds the scope yet), so the scheduler's failure backoff applies to
    them without surfacing a fake fetch error (SCHEDULER_REWORK_PLAN.md,
    decision 6)."""
    from datetime import datetime, timezone
    ts = now or datetime.now(timezone.utc).isoformat()
    with connect() as conn:
        conn.execute(
            "INSERT INTO esi_freshness "
            "(owner_type, owner_id, data_kind, last_success_at, last_attempt_at, last_error) "
            "VALUES (?,?,?,NULL,?,NULL) "
            "ON CONFLICT (tenant_id, owner_type, owner_id, data_kind) DO UPDATE SET "
            "last_attempt_at = excluded.last_attempt_at, consecutive_failures = 0",
            (owner_type, owner_id, data_kind, ts),
        )


def get_esi_freshness_success_at(
    owner_type: str, owner_id: int, data_kind: str,
) -> Optional[str]:
    """`last_success_at` for this owner × kind, or None if missing / never succeeded."""
    with connect() as conn:
        row = conn.execute(
            "SELECT last_success_at FROM esi_freshness "
            "WHERE owner_type = ? AND owner_id = ? AND data_kind = ?",
            (owner_type, owner_id, data_kind),
        ).fetchone()
    if row is None or row[0] is None:
        return None
    ts = row[0]
    return ts.isoformat() if hasattr(ts, "isoformat") else str(ts)


def newest_esi_freshness_success_at() -> Optional[str]:
    """Newest `last_success_at` across every (owner, kind) for this tenant.

    None when there are no freshness rows, or none have ever succeeded.
    RLS-scoped via `connect()`. Used by the scheduler status readout so
    "ESI data sync — last run" is an actual fetch, not the five-minute tick.
    """
    with connect() as conn:
        row = conn.execute("SELECT MAX(last_success_at) FROM esi_freshness").fetchone()
    if row is None or row[0] is None:
        return None
    ts = row[0]
    return ts.isoformat() if hasattr(ts, "isoformat") else str(ts)


def newest_esi_freshness_attempt_at() -> tuple:
    """(newest `last_attempt_at`, row count) over this tenant's freshness
    rows - a cheap change marker: every sync stamps an attempt, so a cache
    keyed on this sees each new snapshot."""
    with connect() as conn:
        row = conn.execute("SELECT MAX(last_attempt_at), COUNT(*) FROM esi_freshness").fetchone()
    return (row[0], int(row[1] or 0)) if row else (None, 0)


def newest_esi_freshness_success_for_tool(
    tool_key: str, data_kinds: Optional[Iterable[str]] = None,
    owner_type: Optional[str] = None,
) -> Optional[str]:
    """Newest data state (`data_as_of`, else `last_success_at`) over the
    (owner, kind) pairs shared with `tool_key`, optionally narrowed to
    `data_kinds` and to one `owner_type` ("character" | "corporation").

    A tool's "last ESI sync" readout: it moves no matter who fetched the
    data - the tool's own button, Sync all, the scheduler, or another tool
    sharing the same kind - since every fetch stamps esi_freshness. It
    shows when ESI generated the data, so a re-fetch inside ESI's cache
    window does not move it. None when nothing shared with the tool has
    ever succeeded."""
    kinds = list(data_kinds) if data_kinds is not None else None
    kind_clause = " AND f.data_kind = ANY(?)" if kinds is not None else ""
    owner_clause = " AND f.owner_type = ?" if owner_type is not None else ""
    params: list = [tool_key]
    if kinds is not None:
        params.append(kinds)
    if owner_type is not None:
        params.append(owner_type)
    with connect() as conn:
        row = conn.execute(
            "SELECT MAX(COALESCE(f.data_as_of, f.last_success_at)) FROM esi_freshness f "
            "JOIN esi_sharing s ON s.tenant_id = f.tenant_id AND s.owner_type = f.owner_type "
            "AND s.owner_id = f.owner_id AND s.data_kind = f.data_kind "
            f"WHERE s.tool_key = ?{kind_clause}{owner_clause}",
            tuple(params),
        ).fetchone()
    if row is None or row[0] is None:
        return None
    ts = row[0]
    return ts.isoformat() if hasattr(ts, "isoformat") else str(ts)


def esi_freshness_by_kind_for_tool(tool_key: str) -> dict[str, tuple[Optional[str], int, int]]:
    """Per data kind shared with `tool_key`: `(newest data state, owners
    sharing it, owners whose last attempt failed)`. The data state is the
    same as `newest_esi_freshness_success_for_tool` (`data_as_of`, else
    `last_success_at`), so that header readout equals the newest kind here.
    A kind nobody shares with the tool is absent; a shared kind that never
    succeeded has None."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT s.data_kind, MAX(COALESCE(f.data_as_of, f.last_success_at)), COUNT(*), "
            "COUNT(*) FILTER (WHERE f.last_error IS NOT NULL) "
            "FROM esi_sharing s LEFT JOIN esi_freshness f ON f.tenant_id = s.tenant_id "
            "AND f.owner_type = s.owner_type AND f.owner_id = s.owner_id AND f.data_kind = s.data_kind "
            "WHERE s.tool_key = ? GROUP BY s.data_kind",
            (tool_key,),
        ).fetchall()
    out = {}
    for kind, newest, shared, failing in rows:
        if newest is not None and hasattr(newest, "isoformat"):
            newest = newest.isoformat()
        out[kind] = (newest, int(shared), int(failing))
    return out


def _wallet_corp_divisions_to_replace(
    rows: list[tuple], divisions: Optional[list[int]],
) -> list[int]:
    """Corp wallet DELETE is scoped to the divisions this write covers.
    Infer from `rows` when the caller did not pass an explicit list (empty
    readable-but-empty divisions must be passed explicitly, or they would
    be left untouched). An empty result means "write nothing": do not
    DELETE the corp's other divisions."""
    if divisions is not None:
        return list(divisions)
    seen: dict[int, None] = {}
    for row in rows:
        seen.setdefault(int(row[0]), None)
    return list(seen)


def replace_wallet_transactions(
    rows: list[tuple],
    *,
    owner_type: str,
    owner_id: int,
    divisions: Optional[list[int]] = None,
) -> None:
    """`rows`: (division, transaction_id, date, type_id, location_id,
    unit_price, quantity, is_buy, journal_ref_id). Partitioned by owner.
    Character rows use division 0; corp rows use ESI divisions 1-7.

    Character owners always replace the whole partition (division 0).
    Corporation owners replace only `divisions` (or the divisions present
    in `rows` when that is omitted) so an unread division keeps its
    existing snapshot.
    """
    is_character = owner_type == "character"
    insert_char = owner_id if is_character else None
    insert_corp = None if is_character else owner_id
    id_column = "owner_character_id" if is_character else "owner_corporation_id"
    with connect() as conn:
        if is_character:
            conn.execute(
                f"DELETE FROM esi_wallet_transactions WHERE {id_column} = ?",
                (owner_id,),
            )
        else:
            target = _wallet_corp_divisions_to_replace(rows, divisions)
            if not target:
                return
            conn.execute(
                f"DELETE FROM esi_wallet_transactions WHERE {id_column} = ? "
                "AND division = ANY(?)",
                (owner_id, target),
            )
        conn.executemany(
            "INSERT INTO esi_wallet_transactions ("
            "owner_type, owner_id, division, transaction_id, date, type_id, "
            "location_id, unit_price, quantity, is_buy, journal_ref_id, "
            "owner_character_id, owner_corporation_id) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (owner_type, owner_id, r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7], r[8],
                 insert_char, insert_corp)
                for r in rows
            ],
        )


def replace_wallet_journal(
    rows: list[tuple],
    *,
    owner_type: str,
    owner_id: int,
    divisions: Optional[list[int]] = None,
) -> None:
    """`rows`: (division, journal_id, date, ref_type, amount[, context_id,
    context_id_type, first_party_id, second_party_id, description, tax,
    tax_receiver_id]). Extra context fields are optional so older 5-field
    callers keep working; Production ledger Phase 1 always sends them.

    Same character-vs-corp DELETE scoping as `replace_wallet_transactions`.
    """
    is_character = owner_type == "character"
    insert_char = owner_id if is_character else None
    insert_corp = None if is_character else owner_id
    id_column = "owner_character_id" if is_character else "owner_corporation_id"

    def _pad(r: tuple) -> tuple:
        if len(r) >= 12:
            return tuple(r[:12])
        return tuple(r) + (None,) * (12 - len(r))

    with connect() as conn:
        if is_character:
            conn.execute(
                f"DELETE FROM esi_wallet_journal WHERE {id_column} = ?",
                (owner_id,),
            )
        else:
            target = _wallet_corp_divisions_to_replace(rows, divisions)
            if not target:
                return
            conn.execute(
                f"DELETE FROM esi_wallet_journal WHERE {id_column} = ? "
                "AND division = ANY(?)",
                (owner_id, target),
            )
        conn.executemany(
            "INSERT INTO esi_wallet_journal ("
            "owner_type, owner_id, division, journal_id, date, ref_type, amount, "
            "context_id, context_id_type, first_party_id, second_party_id, "
            "description, tax, tax_receiver_id, "
            "owner_character_id, owner_corporation_id) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (owner_type, owner_id, p[0], p[1], p[2], p[3], p[4],
                 p[5], p[6], p[7], p[8], p[9], p[10], p[11],
                 insert_char, insert_corp)
                for p in (_pad(r) for r in rows)
            ],
        )


def upsert_character_wallet_balance(character_id: int, balance: float) -> None:
    """One row per character (current balance only, not history - see
    esi_access_schema.sql's own comment on why this is a separate,
    smaller data kind from esi_wallet_transactions/journal)."""
    with connect() as conn:
        conn.execute(
            "INSERT INTO character_wallet_balances (owner_character_id, balance, synced_at) "
            "VALUES (?, ?, now()) "
            "ON CONFLICT (tenant_id, owner_character_id) DO UPDATE SET "
            "balance=excluded.balance, synced_at=excluded.synced_at",
            (character_id, balance),
        )


def replace_character_standings(character_id: int, rows: list[tuple[int, str, float]]) -> None:
    """Replaces one character's standings snapshot. `rows`: [(from_id,
    from_type, standing), ...] with from_type in agent|npc_corp|faction.
    An empty list clears the character's partition (ESI legitimately returns
    [] for a character with no standings)."""
    with connect() as conn:
        conn.execute(
            "DELETE FROM character_standings WHERE owner_character_id = ?", (character_id,),
        )
        if rows:
            conn.executemany(
                "INSERT INTO character_standings "
                "(owner_character_id, from_id, from_type, standing, synced_at) "
                "VALUES (?,?,?,?, now())",
                [(character_id, from_id, from_type, standing) for from_id, from_type, standing in rows],
            )


def load_character_standings(character_ids: list[int]) -> list[tuple]:
    """`(owner_character_id, from_id, from_type, standing)` for the given
    characters (empty list -> empty result, never unfiltered)."""
    if not character_ids:
        return []
    placeholders = ",".join("?" * len(character_ids))
    with connect() as conn:
        return conn.execute(
            "SELECT owner_character_id, from_id, from_type, standing FROM character_standings "
            f"WHERE owner_character_id IN ({placeholders}) "
            "ORDER BY owner_character_id, standing DESC, from_id",
            character_ids,
        ).fetchall()


def load_asset_item_names(table: str, owner_id: int) -> dict[int, str]:
    """`{item_id: item_name}` of one owner's stored named assets - the names a
    failed `/assets/names` call must not wipe (docs/ASSET_MANAGER_PLAN.md R-14)."""
    assert table in _ASSET_TABLES
    column = "owner_character_id" if table in _CHAR_ASSET_TABLES else "owner_corporation_id"
    with connect() as conn:
        rows = conn.execute(
            f"SELECT item_id, item_name FROM {table} WHERE {column} = ? AND item_name IS NOT NULL",
            (owner_id,),
        ).fetchall()
    return {int(r[0]): r[1] for r in rows}


# ------------------------------------------- Asset Manager: corp division names
def replace_corp_divisions(corporation_id: int, rows: list[tuple[str, int, Optional[str]]]) -> None:
    """Replaces one corporation's division names. `rows`:
    [(kind 'hangar'|'wallet', division 1..7, name or None), ...]."""
    with connect() as conn:
        conn.execute("DELETE FROM corp_divisions WHERE owner_corporation_id = ?", (corporation_id,))
        if rows:
            conn.executemany(
                "INSERT INTO corp_divisions (owner_corporation_id, kind, division, name, synced_at) "
                "VALUES (?,?,?,?, now())",
                [(corporation_id, kind, division, name) for kind, division, name in rows],
            )


def load_corp_divisions(corporation_ids: list[int]) -> list[tuple]:
    """`(owner_corporation_id, kind, division, name)`; an empty id list gives
    an empty result, never an unfiltered read."""
    if not corporation_ids:
        return []
    with connect() as conn:
        return conn.execute(
            "SELECT owner_corporation_id, kind, division, name FROM corp_divisions "
            "WHERE owner_corporation_id = ANY(?) ORDER BY owner_corporation_id, kind, division",
            ([int(c) for c in corporation_ids],),
        ).fetchall()


def replace_character_loyalty_points(character_id: int, rows: list[tuple[int, int]]) -> None:
    """Replaces one character's loyalty-point snapshot. `rows`:
    [(corporation_id, loyalty_points), ...]."""
    with connect() as conn:
        conn.execute(
            "DELETE FROM character_loyalty_points WHERE owner_character_id = ?", (character_id,),
        )
        if rows:
            conn.executemany(
                "INSERT INTO character_loyalty_points "
                "(owner_character_id, corporation_id, loyalty_points, synced_at) "
                "VALUES (?,?,?, now())",
                [(character_id, corp_id, lp) for corp_id, lp in rows],
            )


def load_character_loyalty_points(character_ids: list[int]) -> list[tuple]:
    """`(owner_character_id, corporation_id, loyalty_points)` for the given
    characters (empty list -> empty result, never unfiltered)."""
    if not character_ids:
        return []
    placeholders = ",".join("?" * len(character_ids))
    with connect() as conn:
        return conn.execute(
            "SELECT owner_character_id, corporation_id, loyalty_points FROM character_loyalty_points "
            f"WHERE owner_character_id IN ({placeholders}) "
            "ORDER BY owner_character_id, loyalty_points DESC, corporation_id",
            character_ids,
        ).fetchall()


# ------------------------------------------- Character Management: clones (phase 5c)
def replace_character_clones(
    character_id: int, meta: dict, jump_clones: list[dict],
) -> None:
    """Replaces one character's clone snapshot. `meta`: home_location_id,
    home_location_type, last_clone_jump_date, last_station_change_date (any may
    be None); `jump_clones`: [{jump_clone_id, location_id, location_type, name,
    implants: [type_id]}]. The meta row is always written - it is what marks
    the character as synced even when it has no home or no jump clones."""
    with connect() as conn:
        for table in ("character_clone_meta", "character_jump_clones", "character_jump_clone_implants"):
            conn.execute(f"DELETE FROM {table} WHERE owner_character_id = ?", (character_id,))
        conn.execute(
            "INSERT INTO character_clone_meta (owner_character_id, home_location_id, home_location_type, "
            "last_clone_jump_date, last_station_change_date, synced_at) VALUES (?,?,?,?,?, now())",
            (character_id, meta.get("home_location_id"), meta.get("home_location_type"),
             meta.get("last_clone_jump_date"), meta.get("last_station_change_date")),
        )
        for jc in jump_clones:
            conn.execute(
                "INSERT INTO character_jump_clones (owner_character_id, jump_clone_id, location_id, "
                "location_type, name, synced_at) VALUES (?,?,?,?,?, now())",
                (character_id, jc["jump_clone_id"], jc.get("location_id"), jc.get("location_type"), jc.get("name")),
            )
            implants = sorted(set(int(t) for t in jc.get("implants") or []))
            if implants:
                conn.executemany(
                    "INSERT INTO character_jump_clone_implants (owner_character_id, jump_clone_id, type_id, synced_at) "
                    "VALUES (?,?,?, now())",
                    [(character_id, jc["jump_clone_id"], t) for t in implants],
                )


def load_character_clones(character_ids: list[int]) -> dict[int, dict]:
    """`{character_id: {"meta": {...}, "jump_clones": [{..., "implants": [type_id]}]}}`
    for characters that have a synced meta row (empty list -> {}, never
    unfiltered)."""
    if not character_ids:
        return {}
    ph = ",".join("?" * len(character_ids))
    out: dict[int, dict] = {}
    with connect() as conn:
        for r in conn.execute(
            "SELECT owner_character_id, home_location_id, home_location_type, last_clone_jump_date, "
            f"last_station_change_date FROM character_clone_meta WHERE owner_character_id IN ({ph})",
            character_ids,
        ).fetchall():
            out[int(r[0])] = {
                "meta": {
                    "home_location_id": r[1], "home_location_type": r[2],
                    "last_clone_jump_date": r[3], "last_station_change_date": r[4],
                },
                "jump_clones": [],
            }
        by_clone: dict[tuple[int, int], dict] = {}
        for r in conn.execute(
            "SELECT owner_character_id, jump_clone_id, location_id, location_type, name "
            f"FROM character_jump_clones WHERE owner_character_id IN ({ph}) "
            "ORDER BY owner_character_id, jump_clone_id",
            character_ids,
        ).fetchall():
            jc = {"jump_clone_id": int(r[1]), "location_id": r[2], "location_type": r[3], "name": r[4], "implants": []}
            by_clone[(int(r[0]), int(r[1]))] = jc
            if int(r[0]) in out:
                out[int(r[0])]["jump_clones"].append(jc)
        for r in conn.execute(
            "SELECT owner_character_id, jump_clone_id, type_id FROM character_jump_clone_implants "
            f"WHERE owner_character_id IN ({ph}) ORDER BY owner_character_id, jump_clone_id, type_id",
            character_ids,
        ).fetchall():
            jc = by_clone.get((int(r[0]), int(r[1])))
            if jc is not None:
                jc["implants"].append(int(r[2]))
    return out


def replace_character_implants(character_id: int, type_ids: list[int]) -> None:
    """Replaces one character's active implants."""
    with connect() as conn:
        conn.execute("DELETE FROM character_implants WHERE owner_character_id = ?", (character_id,))
        unique = sorted(set(int(t) for t in type_ids))
        if unique:
            conn.executemany(
                "INSERT INTO character_implants (owner_character_id, type_id, synced_at) VALUES (?,?, now())",
                [(character_id, t) for t in unique],
            )


def load_character_implants(character_ids: list[int]) -> list[tuple]:
    """`(owner_character_id, type_id)` (empty list -> empty result)."""
    if not character_ids:
        return []
    ph = ",".join("?" * len(character_ids))
    with connect() as conn:
        return conn.execute(
            f"SELECT owner_character_id, type_id FROM character_implants WHERE owner_character_id IN ({ph}) "
            "ORDER BY owner_character_id, type_id",
            character_ids,
        ).fetchall()


# ------------------------------------------- Character Management: notifications (phase 6)
def replace_character_notifications(character_id: int, rows: list[tuple]) -> None:
    """Mirrors ESI's current notification list for one character. `rows`:
    [(notification_id, type, sender_id, sender_type, sent_at, esi_is_read,
    text), ...]. Local read flags for notifications no longer in the list are
    dropped (they could never be shown again)."""
    with connect() as conn:
        conn.execute("DELETE FROM character_notifications WHERE owner_character_id = ?", (character_id,))
        if rows:
            conn.executemany(
                "INSERT INTO character_notifications (owner_character_id, notification_id, type, sender_id, "
                "sender_type, sent_at, esi_is_read, text, synced_at) VALUES (?,?,?,?,?,?,?,?, now()) "
                "ON CONFLICT (tenant_id, owner_character_id, notification_id) DO NOTHING",
                [(character_id, *row) for row in rows],
            )
        keep = [int(r[0]) for r in rows]
        if keep:
            ph = ",".join("?" * len(keep))
            conn.execute(
                "DELETE FROM character_notification_reads WHERE owner_character_id = ? "
                f"AND notification_id NOT IN ({ph})", [character_id, *keep],
            )
        else:
            conn.execute("DELETE FROM character_notification_reads WHERE owner_character_id = ?", (character_id,))


def load_character_notifications(character_ids: list[int]) -> list[tuple]:
    """`(owner_character_id, notification_id, type, sender_id, sender_type,
    sent_at, esi_is_read, text)`, newest first (empty list -> empty result)."""
    if not character_ids:
        return []
    ph = ",".join("?" * len(character_ids))
    with connect() as conn:
        return conn.execute(
            "SELECT owner_character_id, notification_id, type, sender_id, sender_type, sent_at, esi_is_read, text "
            f"FROM character_notifications WHERE owner_character_id IN ({ph}) "
            "ORDER BY sent_at DESC, notification_id DESC",
            character_ids,
        ).fetchall()


def set_notifications_read(character_id: int, notification_ids: list[int], read: bool) -> int:
    """Sets/clears this app's own read flag; only ids that exist in the
    character's snapshot are touched. Returns how many rows changed."""
    ids = sorted({int(i) for i in notification_ids})
    if not ids:
        return 0
    ph = ",".join("?" * len(ids))
    with connect() as conn:
        if read:
            cur = conn.execute(
                "INSERT INTO character_notification_reads (owner_character_id, notification_id) "
                f"SELECT owner_character_id, notification_id FROM character_notifications "
                f"WHERE owner_character_id = ? AND notification_id IN ({ph}) "
                "ON CONFLICT (tenant_id, owner_character_id, notification_id) DO NOTHING",
                [character_id, *ids],
            )
        else:
            cur = conn.execute(
                f"DELETE FROM character_notification_reads WHERE owner_character_id = ? AND notification_id IN ({ph})",
                [character_id, *ids],
            )
        return cur.rowcount


def load_notification_reads(character_ids: list[int]) -> set[tuple[int, int]]:
    """`{(owner_character_id, notification_id)}` flagged read locally."""
    if not character_ids:
        return set()
    ph = ",".join("?" * len(character_ids))
    with connect() as conn:
        return {
            (int(r[0]), int(r[1])) for r in conn.execute(
                f"SELECT owner_character_id, notification_id FROM character_notification_reads "
                f"WHERE owner_character_id IN ({ph})", character_ids,
            ).fetchall()
        }


# ------------------------------------------- Character Management: skills (phase 2)
def replace_character_skills(character_id: int, rows: list[tuple[int, int, int, int]]) -> None:
    """Replaces one character's skill rows. `rows`: [(skill_id, active_level,
    trained_level, skillpoints_in_skill), ...]. An empty list clears the
    partition (a brand-new character legitimately has none)."""
    with connect() as conn:
        conn.execute("DELETE FROM character_skills WHERE owner_character_id = ?", (character_id,))
        if rows:
            conn.executemany(
                "INSERT INTO character_skills "
                "(owner_character_id, skill_id, active_level, trained_level, skillpoints_in_skill, synced_at) "
                "VALUES (?,?,?,?,?, now())",
                [(character_id, sid, active, trained, sp) for sid, active, trained, sp in rows],
            )


def upsert_character_skill_totals(character_id: int, total_sp: Optional[int], unallocated_sp: Optional[int]) -> None:
    """Writes only the SP-total columns of character_attributes - the
    attribute block is a separate, best-effort write (upsert_character_
    attributes) so a failing /attributes/ call never loses these."""
    with connect() as conn:
        conn.execute(
            "INSERT INTO character_attributes (owner_character_id, total_sp, unallocated_sp, synced_at) "
            "VALUES (?,?,?, now()) "
            "ON CONFLICT (tenant_id, owner_character_id) DO UPDATE SET "
            "total_sp=excluded.total_sp, unallocated_sp=excluded.unallocated_sp, synced_at=excluded.synced_at",
            (character_id, total_sp, unallocated_sp),
        )


def upsert_character_attributes(character_id: int, attrs: dict) -> None:
    """Writes only the attribute columns of character_attributes (ESI's
    /attributes/ response); leaves total_sp/unallocated_sp alone."""
    with connect() as conn:
        conn.execute(
            "INSERT INTO character_attributes (owner_character_id, charisma, intelligence, memory, "
            "perception, willpower, bonus_remaps, last_remap_date, accrued_remap_cooldown_date, synced_at) "
            "VALUES (?,?,?,?,?,?,?,?,?, now()) "
            "ON CONFLICT (tenant_id, owner_character_id) DO UPDATE SET "
            "charisma=excluded.charisma, intelligence=excluded.intelligence, memory=excluded.memory, "
            "perception=excluded.perception, willpower=excluded.willpower, "
            "bonus_remaps=excluded.bonus_remaps, last_remap_date=excluded.last_remap_date, "
            "accrued_remap_cooldown_date=excluded.accrued_remap_cooldown_date, synced_at=excluded.synced_at",
            (
                character_id, attrs.get("charisma"), attrs.get("intelligence"), attrs.get("memory"),
                attrs.get("perception"), attrs.get("willpower"), attrs.get("bonus_remaps"),
                attrs.get("last_remap_date"), attrs.get("accrued_remap_cooldown_date"),
            ),
        )


def replace_character_skillqueue(character_id: int, rows: list[tuple]) -> None:
    """Replaces one character's queue. `rows`: [(queue_position, skill_id,
    finished_level, start_date, finish_date, training_start_sp, level_start_sp,
    level_end_sp), ...] - dates may be None (paused queue)."""
    with connect() as conn:
        conn.execute("DELETE FROM character_skillqueue WHERE owner_character_id = ?", (character_id,))
        if rows:
            conn.executemany(
                "INSERT INTO character_skillqueue "
                "(owner_character_id, queue_position, skill_id, finished_level, start_date, finish_date, "
                "training_start_sp, level_start_sp, level_end_sp, synced_at) "
                "VALUES (?,?,?,?,?,?,?,?,?, now())",
                [(character_id, *row) for row in rows],
            )


def load_character_skills(character_ids: list[int]) -> list[tuple]:
    """`(owner_character_id, skill_id, active_level, trained_level,
    skillpoints_in_skill)` (empty list -> empty result, never unfiltered)."""
    if not character_ids:
        return []
    placeholders = ",".join("?" * len(character_ids))
    with connect() as conn:
        return conn.execute(
            "SELECT owner_character_id, skill_id, active_level, trained_level, skillpoints_in_skill "
            f"FROM character_skills WHERE owner_character_id IN ({placeholders}) "
            "ORDER BY owner_character_id, skill_id",
            character_ids,
        ).fetchall()


def load_character_attributes(character_ids: list[int]) -> list[tuple]:
    """`(owner_character_id, total_sp, unallocated_sp, charisma, intelligence,
    memory, perception, willpower, bonus_remaps, last_remap_date,
    accrued_remap_cooldown_date)`; dates as ISO strings."""
    if not character_ids:
        return []
    placeholders = ",".join("?" * len(character_ids))
    with connect() as conn:
        rows = conn.execute(
            "SELECT owner_character_id, total_sp, unallocated_sp, charisma, intelligence, memory, "
            "perception, willpower, bonus_remaps, last_remap_date, accrued_remap_cooldown_date "
            f"FROM character_attributes WHERE owner_character_id IN ({placeholders}) "
            "ORDER BY owner_character_id",
            character_ids,
        ).fetchall()
    return [
        tuple(v.isoformat() if hasattr(v, "isoformat") else v for v in row) for row in rows
    ]


def load_character_skillqueue(character_ids: list[int]) -> list[tuple]:
    """`(owner_character_id, queue_position, skill_id, finished_level,
    start_date, finish_date, training_start_sp, level_start_sp, level_end_sp)`
    in queue order; dates as ISO strings (None for a paused queue)."""
    if not character_ids:
        return []
    placeholders = ",".join("?" * len(character_ids))
    with connect() as conn:
        rows = conn.execute(
            "SELECT owner_character_id, queue_position, skill_id, finished_level, start_date, finish_date, "
            "training_start_sp, level_start_sp, level_end_sp "
            f"FROM character_skillqueue WHERE owner_character_id IN ({placeholders}) "
            "ORDER BY owner_character_id, queue_position",
            character_ids,
        ).fetchall()
    return [
        tuple(v.isoformat() if hasattr(v, "isoformat") else v for v in row) for row in rows
    ]


def get_skill_requirements(type_ids: Iterable[int]) -> dict[int, list[tuple[int, int]]]:
    """type_id -> [(skill_id, level), ...] direct skill requirements from the SDE
    cache (ships, modules, drones, charges - and skills themselves, whose
    requirements are their prerequisites). Empty until an SDE refresh has
    filled sde_skill_requirements."""
    ids = list(dict.fromkeys(int(i) for i in type_ids))
    if not ids:
        return {}
    with connect() as conn:
        rows = conn.execute(
            "SELECT type_id, skill_id, level FROM sde_skill_requirements WHERE type_id = ANY(?) "
            "ORDER BY type_id, skill_id",
            (ids,),
        ).fetchall()
    out: dict[int, list[tuple[int, int]]] = {}
    for type_id, skill_id, level in rows:
        out.setdefault(int(type_id), []).append((int(skill_id), int(level)))
    return out


def skill_requirements_loaded() -> bool:
    """True once an SDE refresh has filled sde_skill_requirements (the doctrine
    skill check is meaningless - every fitting looks flyable - without it)."""
    with connect() as conn:
        return conn.execute("SELECT 1 FROM sde_skill_requirements LIMIT 1").fetchone() is not None


def get_skill_catalog(skill_ids: Iterable[int]) -> dict[int, dict]:
    """skill_id -> {name, group_id, group_name, rank, primary_attribute,
    secondary_attribute} from the SDE cache. `rank`/attributes are None until
    an SDE refresh has filled sde_skill_meta; a skill the SDE does not know
    is simply absent from the result (callers fall back to the bare id)."""
    ids = list(dict.fromkeys(int(i) for i in skill_ids))
    if not ids:
        return {}
    with connect() as conn:
        rows = conn.execute(
            "SELECT t.type_id, t.type_name, t.group_id, g.group_name, "
            "m.rank, m.primary_attribute, m.secondary_attribute "
            "FROM sde_types t "
            "LEFT JOIN sde_groups g ON g.group_id = t.group_id "
            "LEFT JOIN sde_skill_meta m ON m.skill_id = t.type_id "
            "WHERE t.type_id = ANY(?)",
            (ids,),
        ).fetchall()
    return {
        int(r[0]): {
            "name": r[1], "group_id": r[2], "group_name": r[3],
            "rank": r[4], "primary_attribute": r[5], "secondary_attribute": r[6],
        }
        for r in rows
    }


# --------------------------------------- Character Management: skill plans (phase 9)
def create_skill_plan(name: str, description: str = "") -> int:
    with connect() as conn:
        return int(conn.execute(
            "INSERT INTO skill_plans (name, description) VALUES (?, ?) RETURNING id", (name, description),
        ).fetchone()[0])


def count_skill_plans() -> int:
    with connect() as conn:
        return int(conn.execute("SELECT count(*) FROM skill_plans").fetchone()[0])


def list_skill_plans() -> list[tuple]:
    """`(id, name, description, created_at, updated_at, item_count)`, newest first."""
    with connect() as conn:
        return conn.execute(
            "SELECT p.id, p.name, p.description, p.created_at, p.updated_at, "
            "(SELECT count(*) FROM skill_plan_items i WHERE i.plan_id = p.id) "
            "FROM skill_plans p ORDER BY p.updated_at DESC, p.id DESC"
        ).fetchall()


def get_skill_plan(plan_id: int) -> Optional[tuple]:
    """`(id, name, description, created_at, updated_at)` or None."""
    with connect() as conn:
        return conn.execute(
            "SELECT id, name, description, created_at, updated_at FROM skill_plans WHERE id = ?", (plan_id,),
        ).fetchone()


def update_skill_plan(plan_id: int, name: str, description: str) -> bool:
    with connect() as conn:
        cur = conn.execute(
            "UPDATE skill_plans SET name = ?, description = ?, updated_at = now() WHERE id = ?",
            (name, description, plan_id),
        )
        return cur.rowcount > 0


def delete_skill_plan(plan_id: int) -> bool:
    with connect() as conn:
        return conn.execute("DELETE FROM skill_plans WHERE id = ?", (plan_id,)).rowcount > 0


def load_skill_plan_items(plan_id: int) -> list[tuple[int, int]]:
    """`[(skill_id, level), ...]` in plan order."""
    with connect() as conn:
        return [
            (int(r[0]), int(r[1])) for r in conn.execute(
                "SELECT skill_id, level FROM skill_plan_items WHERE plan_id = ? ORDER BY position", (plan_id,),
            ).fetchall()
        ]


def replace_skill_plan_items(plan_id: int, items: list[tuple[int, int]]) -> None:
    """Rewrites the whole ordered list (positions 0..n-1) and touches the plan."""
    with connect() as conn:
        conn.execute("DELETE FROM skill_plan_items WHERE plan_id = ?", (plan_id,))
        if items:
            conn.executemany(
                "INSERT INTO skill_plan_items (plan_id, position, skill_id, level) VALUES (?,?,?,?)",
                [(plan_id, pos, skill_id, level) for pos, (skill_id, level) in enumerate(items)],
            )
        conn.execute("UPDATE skill_plans SET updated_at = now() WHERE id = ?", (plan_id,))


def search_skills(query: str, limit: int = 20) -> list[tuple]:
    """`(skill_id, name, group_name)` of skills (types with an sde_skill_meta
    row) whose name contains `query`, prefix matches first. Empty until an SDE
    refresh has filled sde_skill_meta."""
    like = "%" + query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    with connect() as conn:
        return conn.execute(
            "SELECT t.type_id, t.type_name, g.group_name FROM sde_skill_meta m "
            "JOIN sde_types t ON t.type_id = m.skill_id LEFT JOIN sde_groups g ON g.group_id = t.group_id "
            "WHERE t.type_name ILIKE ? ORDER BY (t.type_name ILIKE ?) DESC, t.type_name LIMIT ?",
            (like, like[1:], limit),
        ).fetchall()


def find_skill_ids_by_name(names: Iterable[str]) -> dict[str, int]:
    """`{lower-cased name: skill_id}` for the names that are skills."""
    lowered = list(dict.fromkeys(n.strip().lower() for n in names if n and n.strip()))
    if not lowered:
        return {}
    with connect() as conn:
        rows = conn.execute(
            "SELECT lower(t.type_name), t.type_id FROM sde_skill_meta m JOIN sde_types t ON t.type_id = m.skill_id "
            "WHERE lower(t.type_name) = ANY(?)", (lowered,),
        ).fetchall()
    return {r[0]: int(r[1]) for r in rows}


# --------------------------------------- Character Management: mail archive (phase 3)
# Only ever written for a character whose archive checkbox is ticked. Every
# reader takes explicit character ids (never "all"): the caller passes the
# characters shared with char_mail. Nothing here clears anything except
# delete_mail_archive, the explicit "stop archiving and delete" path.
def get_mail_archive_settings(character_ids: Optional[list[int]] = None) -> dict[int, dict]:
    """{character_id: settings} for archive-enabled characters (None -> all in
    this tenant, a settings listing rather than mail data). Dates as ISO."""
    with connect() as conn:
        if character_ids is None:
            rows = conn.execute(
                "SELECT character_id, enabled, backfill_state, backfill_cursor, headers_complete, "
                "backfill_error, last_refresh_at FROM char_mail_archive_settings WHERE enabled"
            ).fetchall()
        elif not character_ids:
            return {}
        else:
            placeholders = ",".join("?" * len(character_ids))
            rows = conn.execute(
                "SELECT character_id, enabled, backfill_state, backfill_cursor, headers_complete, "
                "backfill_error, last_refresh_at FROM char_mail_archive_settings "
                f"WHERE enabled AND character_id IN ({placeholders})",
                character_ids,
            ).fetchall()
    return {
        int(r[0]): {
            "enabled": bool(r[1]), "backfill_state": r[2],
            "backfill_cursor": int(r[3]) if r[3] is not None else None,
            "headers_complete": bool(r[4]), "backfill_error": r[5],
            "last_refresh_at": r[6].isoformat() if hasattr(r[6], "isoformat") else r[6],
        }
        for r in rows
    }


def enable_mail_archive(character_id: int) -> None:
    """Ticks the checkbox. Re-enabling a character whose archive was deleted
    starts from scratch (cursor/complete flag reset by delete_mail_archive)."""
    with connect() as conn:
        conn.execute(
            "INSERT INTO char_mail_archive_settings (character_id, enabled, backfill_state, updated_at) "
            "VALUES (?, TRUE, 'idle', now()) "
            "ON CONFLICT (tenant_id, character_id) DO UPDATE SET enabled = TRUE, updated_at = now()",
            (character_id,),
        )


def update_mail_archive_state(
    character_id: int, *, backfill_state: Optional[str] = None,
    backfill_cursor: Optional[int] = None, set_cursor: bool = False,
    headers_complete: Optional[bool] = None, backfill_error: Optional[str] = None,
    clear_error: bool = False, touch_refresh: bool = False,
) -> None:
    """Partial update of one settings row (a no-op if the character is not
    archived). `set_cursor=True` is needed to write a NULL cursor."""
    sets, params = ["updated_at = now()"], []
    if backfill_state is not None:
        sets.append("backfill_state = ?")
        params.append(backfill_state)
    if set_cursor:
        sets.append("backfill_cursor = ?")
        params.append(backfill_cursor)
    if headers_complete is not None:
        sets.append("headers_complete = ?")
        params.append(headers_complete)
    if backfill_error is not None:
        sets.append("backfill_error = ?")
        params.append(backfill_error)
    if clear_error:
        sets.append("backfill_error = NULL")
    if touch_refresh:
        sets.append("last_refresh_at = now()")
    params.append(character_id)
    with connect() as conn:
        conn.execute(
            f"UPDATE char_mail_archive_settings SET {', '.join(sets)} WHERE character_id = ? AND enabled",
            params,
        )


def _archive_still_enabled(conn, character_id: int) -> bool:
    """Row-locks (FOR SHARE) the character's settings row for the rest of this
    transaction. A background backfill/refresh writes through this guard so
    it can never re-create rows after the user chose "stop archiving and
    delete": delete_mail_archive removes the settings row FIRST, which blocks
    until any in-flight write here has committed, and every later write finds
    no row and does nothing."""
    return conn.execute(
        "SELECT 1 FROM char_mail_archive_settings WHERE character_id = ? AND enabled FOR SHARE",
        (character_id,),
    ).fetchone() is not None


def store_mail_headers(character_id: int, headers: list[dict]) -> bool:
    """Upserts one page of ESI mail headers for an archived character.

    The message row is insert-if-missing (a stored body is never blanked by a
    later header page), recipients likewise; the per-character header row is
    upserted so read state and labels track ESI. Raw ESI shapes in:
    {"mail_id", "from", "subject", "timestamp", "is_read", "labels",
    "recipients": [{"recipient_id", "recipient_type"}]}. Returns False (and
    writes nothing) when the character's archive is not enabled."""
    if not headers:
        return True
    with connect() as conn:
        if not _archive_still_enabled(conn, character_id):
            return False
        conn.executemany(
            "INSERT INTO mail_messages (mail_id, from_id, subject, \"timestamp\") VALUES (?,?,?,?) "
            "ON CONFLICT (tenant_id, mail_id) DO NOTHING",
            [(h["mail_id"], h.get("from"), h.get("subject") or "", h.get("timestamp")) for h in headers],
        )
        recipient_rows = [
            (h["mail_id"], r["recipient_id"], r["recipient_type"])
            for h in headers for r in h.get("recipients") or []
        ]
        if recipient_rows:
            conn.executemany(
                "INSERT INTO mail_recipients (mail_id, recipient_id, recipient_type) VALUES (?,?,?) "
                "ON CONFLICT DO NOTHING",
                recipient_rows,
            )
        conn.executemany(
            "INSERT INTO mail_character_headers (character_id, mail_id, is_read, labels) VALUES (?,?,?,?) "
            "ON CONFLICT (tenant_id, character_id, mail_id) DO UPDATE SET "
            "is_read = excluded.is_read, labels = excluded.labels",
            [(character_id, h["mail_id"], bool(h.get("is_read")), list(h.get("labels") or [])) for h in headers],
        )
    return True


def known_mail_ids(character_id: int, mail_ids: list[int]) -> set[int]:
    if not mail_ids:
        return set()
    with connect() as conn:
        rows = conn.execute(
            "SELECT mail_id FROM mail_character_headers WHERE character_id = ? AND mail_id = ANY(?)",
            (character_id, list(mail_ids)),
        ).fetchall()
    return {int(r[0]) for r in rows}


def mail_ids_without_body(character_id: int, limit: int) -> list[int]:
    """Newest-first ids of this character's archived mails whose body has not
    been fetched yet."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT h.mail_id FROM mail_character_headers h "
            "JOIN mail_messages m ON m.tenant_id = h.tenant_id AND m.mail_id = h.mail_id "
            "WHERE h.character_id = ? AND m.body_fetched_at IS NULL "
            "ORDER BY h.mail_id DESC LIMIT ?",
            (character_id, limit),
        ).fetchall()
    return [int(r[0]) for r in rows]


def store_mail_body(character_id: int, mail_id: int, body: str) -> bool:
    """Stores a fetched body for a mail `character_id` (an archived
    character) received. False (nothing written) if their archive is not
    enabled or they hold no header for that mail."""
    with connect() as conn:
        if not _archive_still_enabled(conn, character_id):
            return False
        return conn.execute(
            "UPDATE mail_messages SET body = ?, body_fetched_at = now() WHERE mail_id = ? "
            "AND mail_id IN (SELECT mail_id FROM mail_character_headers WHERE character_id = ?)",
            (body, mail_id, character_id),
        ).rowcount > 0


def _mail_header_dict(row) -> dict:
    ts = row[3]
    return {
        "character_id": int(row[0]), "mail_id": int(row[1]), "from_id": row[2],
        "timestamp": ts.isoformat() if hasattr(ts, "isoformat") else ts,
        "subject": row[4], "is_read": bool(row[5]), "labels": list(row[6] or []),
    }


def load_mail_archive_page(
    character_id: int, label_id: Optional[int], before_mail_id: Optional[int], limit: int,
) -> list[dict]:
    """One page of an archived character's headers, newest (highest mail_id)
    first - the same ordering and cursor semantics as ESI's own paging - with
    recipients attached."""
    where, params = ["h.character_id = ?"], [character_id]
    if label_id:
        where.append("? = ANY(h.labels)")
        params.append(label_id)
    if before_mail_id:
        where.append("h.mail_id < ?")
        params.append(before_mail_id)
    params.append(limit)
    with connect() as conn:
        rows = conn.execute(
            "SELECT h.character_id, h.mail_id, m.from_id, m.\"timestamp\", m.subject, h.is_read, h.labels "
            "FROM mail_character_headers h "
            "JOIN mail_messages m ON m.tenant_id = h.tenant_id AND m.mail_id = h.mail_id "
            f"WHERE {' AND '.join(where)} ORDER BY h.mail_id DESC LIMIT ?",
            params,
        ).fetchall()
        headers = [_mail_header_dict(r) for r in rows]
        recipients = _load_mail_recipients(conn, [h["mail_id"] for h in headers])
    for h in headers:
        h["recipients"] = recipients.get(h["mail_id"], [])
    return headers


def _load_mail_recipients(conn, mail_ids: list[int]) -> dict[int, list[dict]]:
    if not mail_ids:
        return {}
    rows = conn.execute(
        "SELECT mail_id, recipient_id, recipient_type FROM mail_recipients WHERE mail_id = ANY(?) "
        "ORDER BY mail_id, recipient_type, recipient_id",
        (list(mail_ids),),
    ).fetchall()
    out: dict[int, list[dict]] = {}
    for mail_id, recipient_id, recipient_type in rows:
        out.setdefault(int(mail_id), []).append({"recipient_id": int(recipient_id), "recipient_type": recipient_type})
    return out


def get_archived_mail(character_id: int, mail_id: int) -> Optional[dict]:
    """The archived message as seen by `character_id` (header row required:
    a mail is only visible through a character that received it), or None."""
    with connect() as conn:
        row = conn.execute(
            "SELECT h.character_id, h.mail_id, m.from_id, m.\"timestamp\", m.subject, h.is_read, h.labels, m.body "
            "FROM mail_character_headers h "
            "JOIN mail_messages m ON m.tenant_id = h.tenant_id AND m.mail_id = h.mail_id "
            "WHERE h.character_id = ? AND h.mail_id = ?",
            (character_id, mail_id),
        ).fetchone()
        if row is None:
            return None
        out = _mail_header_dict(row[:7])
        out["body"] = row[7]
        out["recipients"] = _load_mail_recipients(conn, [mail_id]).get(mail_id, [])
    return out


def search_mail_archive(character_ids: list[int], query: str, limit: int) -> list[dict]:
    """Subject/body search over the given archived characters: Postgres
    full-text (GIN-indexed) OR a case-insensitive subject match, so a partial
    word in a subject still finds it. Newest first."""
    if not character_ids or not query.strip():
        return []
    placeholders = ",".join("?" * len(character_ids))
    like = "%" + query.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    with connect() as conn:
        rows = conn.execute(
            "SELECT h.character_id, h.mail_id, m.from_id, m.\"timestamp\", m.subject, h.is_read, h.labels "
            "FROM mail_character_headers h "
            "JOIN mail_messages m ON m.tenant_id = h.tenant_id AND m.mail_id = h.mail_id "
            f"WHERE h.character_id IN ({placeholders}) AND ("
            "to_tsvector('simple', coalesce(m.subject, '') || ' ' || coalesce(m.body, '')) "
            "@@ plainto_tsquery('simple', ?) OR m.subject ILIKE ?) "
            "ORDER BY h.mail_id DESC LIMIT ?",
            [*character_ids, query.strip(), like, limit],
        ).fetchall()
        headers = [_mail_header_dict(r) for r in rows]
        recipients = _load_mail_recipients(conn, [h["mail_id"] for h in headers])
    for h in headers:
        h["recipients"] = recipients.get(h["mail_id"], [])
    return headers


def set_archived_mail_read(character_id: int, mail_id: int, is_read: bool) -> bool:
    """Mirrors a read/unread change made through this app into the archive."""
    with connect() as conn:
        if not _archive_still_enabled(conn, character_id):
            return False
        return conn.execute(
            "UPDATE mail_character_headers SET is_read = ? WHERE character_id = ? AND mail_id = ?",
            (is_read, character_id, mail_id),
        ).rowcount > 0


def set_archived_mail_labels(character_id: int, mail_id: int, labels: list[int]) -> bool:
    with connect() as conn:
        if not _archive_still_enabled(conn, character_id):
            return False
        return conn.execute(
            "UPDATE mail_character_headers SET labels = ? WHERE character_id = ? AND mail_id = ?",
            (list(labels), character_id, mail_id),
        ).rowcount > 0


def delete_archived_mail(character_id: int, mail_id: int) -> bool:
    """A mail deleted in the game through this app is removed from this
    character's archive too (and the message itself once no character header
    references it any more)."""
    with connect() as conn:
        if not _archive_still_enabled(conn, character_id):
            return False
        deleted = conn.execute(
            "DELETE FROM mail_character_headers WHERE character_id = ? AND mail_id = ?",
            (character_id, mail_id),
        ).rowcount > 0
        if deleted:
            orphan = (
                "mail_id = ? AND mail_id NOT IN (SELECT mail_id FROM mail_character_headers "
                "WHERE tenant_id = current_setting('app.tenant_id', false)::uuid)"
            )
            conn.execute(f"DELETE FROM mail_recipients WHERE {orphan}", (mail_id,))
            conn.execute(f"DELETE FROM mail_messages WHERE {orphan}", (mail_id,))
        return deleted


def replace_mail_labels(character_id: int, labels: list[tuple]) -> bool:
    """`labels`: [(label_id, name, color, unread_count), ...]. False (nothing
    written) when the archive is not enabled."""
    with connect() as conn:
        if not _archive_still_enabled(conn, character_id):
            return False
        conn.execute("DELETE FROM mail_labels WHERE character_id = ?", (character_id,))
        if labels:
            conn.executemany(
                "INSERT INTO mail_labels (character_id, label_id, name, color, unread_count) VALUES (?,?,?,?,?)",
                [(character_id, *row) for row in labels],
            )
    return True


def replace_mail_lists(character_id: int, lists: list[tuple]) -> bool:
    """`lists`: [(list_id, name), ...]. False when the archive is not enabled."""
    with connect() as conn:
        if not _archive_still_enabled(conn, character_id):
            return False
        conn.execute("DELETE FROM mail_lists WHERE character_id = ?", (character_id,))
        if lists:
            conn.executemany(
                "INSERT INTO mail_lists (character_id, list_id, name) VALUES (?,?,?)",
                [(character_id, *row) for row in lists],
            )
    return True


def load_mail_labels(character_id: int) -> list[tuple]:
    with connect() as conn:
        return conn.execute(
            "SELECT label_id, name, color, unread_count FROM mail_labels WHERE character_id = ? "
            "ORDER BY label_id",
            (character_id,),
        ).fetchall()


def load_mail_lists(character_id: int) -> list[tuple]:
    with connect() as conn:
        return conn.execute(
            "SELECT list_id, name FROM mail_lists WHERE character_id = ? ORDER BY name",
            (character_id,),
        ).fetchall()


def mail_archive_counts(character_id: int) -> dict:
    with connect() as conn:
        row = conn.execute(
            "SELECT count(*), count(m.body_fetched_at) FROM mail_character_headers h "
            "JOIN mail_messages m ON m.tenant_id = h.tenant_id AND m.mail_id = h.mail_id "
            "WHERE h.character_id = ?",
            (character_id,),
        ).fetchone()
    return {"headers": int(row[0]), "bodies": int(row[1])}


def delete_mail_archive(character_id: int) -> dict:
    """The explicit "stop archiving and delete" path: disables the character's
    archive, removes their headers/labels/lists and garbage-collects every
    message (and its recipients) that no character header references any
    more. A message another archived character also received stays."""
    with connect() as conn:
        # Settings row first: see _archive_still_enabled for why the order matters.
        conn.execute("DELETE FROM char_mail_archive_settings WHERE character_id = ?", (character_id,))
        deleted_headers = conn.execute(
            "DELETE FROM mail_character_headers WHERE character_id = ?", (character_id,),
        ).rowcount
        conn.execute("DELETE FROM mail_labels WHERE character_id = ?", (character_id,))
        conn.execute("DELETE FROM mail_lists WHERE character_id = ?", (character_id,))
        orphan = (
            "mail_id NOT IN (SELECT mail_id FROM mail_character_headers "
            "WHERE tenant_id = current_setting('app.tenant_id', false)::uuid)"
        )
        conn.execute(f"DELETE FROM mail_recipients WHERE {orphan}")
        deleted_messages = conn.execute(f"DELETE FROM mail_messages WHERE {orphan}").rowcount
    return {"headers": int(deleted_headers), "messages": int(deleted_messages)}


def load_character_wallet_balances(character_ids: list[int]) -> dict[int, float]:
    """{character_id: balance} for the given characters (empty list -> {})."""
    if not character_ids:
        return {}
    placeholders = ",".join("?" * len(character_ids))
    with connect() as conn:
        rows = conn.execute(
            "SELECT owner_character_id, balance FROM character_wallet_balances "
            f"WHERE owner_character_id IN ({placeholders})",
            character_ids,
        ).fetchall()
    return {int(r[0]): float(r[1]) for r in rows}


def load_character_wallet_balance(character_id: int) -> Optional[float]:
    with connect() as conn:
        row = conn.execute(
            "SELECT balance FROM character_wallet_balances WHERE owner_character_id = ?",
            (character_id,),
        ).fetchone()
    return row[0] if row else None


def replace_corp_wallet_balances(corporation_id: int, balances: dict[int, float]) -> None:
    """Replaces only the divisions present in `balances` (the ones this
    fetch could actually read) - an unread division keeps its existing
    snapshot, same reasoning as replace_wallet_transactions' corp-owner
    partial-replace above. `balances` empty is a no-op (zero readable
    divisions is a failed fetch, decision 6 - the caller should not have
    called this at all in that case)."""
    if not balances:
        return
    divisions = list(balances.keys())
    with connect() as conn:
        conn.execute(
            "DELETE FROM corp_wallet_balances WHERE owner_corporation_id = ? AND division = ANY(?)",
            (corporation_id, divisions),
        )
        conn.executemany(
            "INSERT INTO corp_wallet_balances (owner_corporation_id, division, balance, synced_at) "
            "VALUES (?, ?, ?, now())",
            [(corporation_id, division, balance) for division, balance in balances.items()],
        )


def load_corp_wallet_balances(corporation_id: int) -> dict[int, float]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT division, balance FROM corp_wallet_balances WHERE owner_corporation_id = ?",
            (corporation_id,),
        ).fetchall()
    return {division: balance for division, balance in rows}


def upsert_character_slot_row(
    character_name: str,
    manufacturing_slots: int,
    reaction_slots: int,
    science_slots: int,
    owner_character_id: Optional[int] = None,
) -> None:
    """One-character UPSERT for the skills fetcher. Does not delete other
    characters' rows — `replace_character_slots`' NOT IN wipe would otherwise
    drop every producer who was not in this owner task (issue #39)."""
    with connect() as conn:
        conn.execute(
            "INSERT INTO character_slots "
            "(character_name, manufacturing_slots, reaction_slots, science_slots, "
            "owner_character_id) "
            "VALUES (?,?,?,?,?) "
            "ON CONFLICT (tenant_id, character_name) DO UPDATE SET "
            "manufacturing_slots=excluded.manufacturing_slots, "
            "reaction_slots=excluded.reaction_slots, "
            "science_slots=excluded.science_slots, "
            "owner_character_id=COALESCE(excluded.owner_character_id, "
            "character_slots.owner_character_id)",
            (character_name, manufacturing_slots, reaction_slots, science_slots,
             owner_character_id),
        )


def sweep_unattributed_null_owner_ids() -> dict[str, int]:
    """Delete leftover NULL-id rows in tables Phase 2 could not attribute
    (`character_blueprints`, `corp_blueprints`, `corp_industry_jobs`). Only
    the orchestrator calls this, and only after a fully successful pass —
    a failed owner would otherwise lose rows (decision 6)."""
    deleted: dict[str, int] = {}
    with connect() as conn:
        for table in ("character_blueprints", "corp_blueprints", "corp_industry_jobs"):
            cur = conn.execute(
                f"DELETE FROM {table} "
                "WHERE owner_character_id IS NULL AND owner_corporation_id IS NULL"
            )
            deleted[table] = cur.rowcount if cur.rowcount is not None else 0
    return deleted


def sell_order_qty_by_type(*, location_id: Optional[int] = None, region_id: Optional[int] = None,
                           owner_character_ids: Optional[list[int]] = None,
                           owner_corporation_ids: Optional[list[int]] = None) -> dict[int, float]:
    """sell_order_qty_at_location / sell_order_qty_in_region for every type
    with an order there, in one query. Exactly one of the two places."""
    if (location_id is None) == (region_id is None):
        raise ValueError("sell_order_qty_by_type needs exactly one of location_id / region_id")
    column, place = ("location_id", location_id) if region_id is None else ("region_id", region_id)
    id_clause, id_params = _owner_id_clause("character_sell_orders", owner_character_ids, owner_corporation_ids)
    with connect() as conn:
        rows = conn.execute(
            "SELECT type_id, COALESCE(SUM(volume_remain), 0) FROM character_sell_orders "
            f"WHERE {column} = ?{id_clause} GROUP BY type_id",
            (place, *id_params),
        ).fetchall()
    return {r[0]: r[1] for r in rows}


def sell_order_qty_at_location(type_id: int, location_id: int,
                                owner_character_ids: Optional[list[int]] = None,
                                owner_corporation_ids: Optional[list[int]] = None) -> float:
    """`owner_character_ids`/`owner_corporation_ids`: see `_owner_id_clause` -
    both None (the default) is unfiltered."""
    id_clause, id_params = _owner_id_clause("character_sell_orders", owner_character_ids, owner_corporation_ids)
    with connect() as conn:
        row = conn.execute(
            "SELECT COALESCE(SUM(volume_remain), 0) FROM character_sell_orders "
            f"WHERE type_id = ? AND location_id = ?{id_clause}",
            (type_id, location_id, *id_params),
        ).fetchone()
    return row[0]


def sell_order_qty_in_region(type_id: int, region_id: int,
                              owner_character_ids: Optional[list[int]] = None,
                              owner_corporation_ids: Optional[list[int]] = None) -> float:
    """`owner_character_ids`/`owner_corporation_ids`: see `_owner_id_clause` -
    both None (the default) is unfiltered."""
    id_clause, id_params = _owner_id_clause("character_sell_orders", owner_character_ids, owner_corporation_ids)
    with connect() as conn:
        row = conn.execute(
            "SELECT COALESCE(SUM(volume_remain), 0) FROM character_sell_orders "
            f"WHERE type_id = ? AND region_id = ?{id_clause}",
            (type_id, region_id, *id_params),
        ).fetchone()
    return row[0]


OFFICE_TYPE_ID = 27  # generic "Office" item - a corp's rented hangar container,
# just one example of the arbitrary-depth nesting _resolve_locations walks
# through (no longer special-cased on its own - see esi_stock_at_location)

# location_flag values that share a hangar/office's location_id in ESI's
# asset model but are NOT usable stock sitting in that hangar:
# - AssetSafety: recovered after a structure was unanchored/lost - requires a
#   separate retrieval trip/fee, not physically at this location right now.
# - Deliveries / CorpDeliveries: tied up in a pending contract, not free stock.
# - CorpMarket: listed on the corp's buyback/market system, not hangar stock.
# Confirmed as a real, previously-hit bug class for ESI asset tools (jeveassets
# changelog: "Asset safety is not an unknown location" needed its own fix).
# Without this filter, esi_stock_at_location silently over-counts "current
# stock" by including quantities that aren't actually available to build with.
NON_STOCK_LOCATION_FLAGS = ("AssetSafety", "Deliveries", "CorpDeliveries", "CorpMarket")

# Items inside an Asset Safety Wrap (or a delivery/market container) carry an
# ordinary flag of their own ("Hangar", "CorpSAG1", ...) - only the wrap
# itself has "AssetSafety". resolved_hangar_flag (see _resolve_hangar_flags)
# inherits the outermost container's flag, so the wrap's contents resolve to
# "AssetSafety" and are excluded through it. Checking the raw location_flag
# alone counted e.g. 69 Epithals sitting in a wrap as hangar stock. Rows
# synced before resolved_hangar_flag existed (NULL) fall back to the raw flag
# until their next asset sync.
_NON_STOCK_PLACEHOLDERS = ",".join("?" * len(NON_STOCK_LOCATION_FLAGS))
NON_STOCK_SQL = (
    f"(location_flag IS NULL OR location_flag NOT IN ({_NON_STOCK_PLACEHOLDERS})) "
    f"AND (resolved_hangar_flag IS NULL OR resolved_hangar_flag NOT IN ({_NON_STOCK_PLACEHOLDERS}))"
)
NON_STOCK_SQL_PARAMS = NON_STOCK_LOCATION_FLAGS * 2


def is_non_stock_asset(row: dict) -> bool:
    """Python twin of NON_STOCK_SQL for already-fetched asset row dicts."""
    return (row.get("location_flag") in NON_STOCK_LOCATION_FLAGS
            or row.get("resolved_hangar_flag") in NON_STOCK_LOCATION_FLAGS)

# Assembled ships and their fittings are not stock (confirmed with the user
# 2026-10-03) - this applies to every demand calculation (Production,
# Doctrine Stockpile, Sorting, Trading's covered/unlisted checks), not to
# valuation (Portfolio wealth) or the Asset Search lookup. A fitting slot,
# drone bay or fighter bay/tube flag only ever exists on an assembled hull
# (or a structure's own fitting), so the flag alone identifies "fitted";
# loaded charges sit in their module's slot flag and are excluded with it.
# Cargo and other holds of an assembled ship still count.
SHIP_CATEGORY_ID = 6
_FITTED_LOCATION_FLAGS = frozenset({"DroneBay", "FighterBay"})
_FITTED_LOCATION_FLAG_PREFIXES = (
    "HiSlot", "MedSlot", "LoSlot", "RigSlot", "SubSystemSlot", "ServiceSlot", "FighterTube",
)


def is_fitted_location_flag(flag: Optional[str]) -> bool:
    return bool(flag) and (flag in _FITTED_LOCATION_FLAGS or flag.startswith(_FITTED_LOCATION_FLAG_PREFIXES))


def _ship_type_ids(type_ids: Iterable[int]) -> set[int]:
    unique = list({t for t in type_ids if t is not None})
    if not unique:
        return set()
    with connect() as conn:
        rows = conn.execute(
            "SELECT t.type_id FROM sde_types t JOIN sde_groups g ON g.group_id = t.group_id "
            "WHERE t.type_id = ANY(?) AND g.category_id = ?", (unique, SHIP_CATEGORY_ID),
        ).fetchall()
    return {r[0] for r in rows}


def assembled_or_fitted_flags(items: list[tuple[int, Optional[str], bool]]) -> list[bool]:
    """For (type_id, location_flag, is_singleton) triples: True for an
    assembled ship (Ship category and is_singleton) or a fitted item (see
    is_fitted_location_flag). One SDE query for the singleton types only."""
    ships = _ship_type_ids(t for t, _flag, singleton in items if singleton)
    return [
        is_fitted_location_flag(flag) or (bool(singleton) and type_id in ships)
        for type_id, flag, singleton in items
    ]


def mark_assembled_or_fitted(assets: list[dict]) -> list[dict]:
    """Sets "assembled_or_fitted" on live ESI asset dicts (never written to
    the DB) in place, same rule replace_assets stores for synced rows."""
    flags = assembled_or_fitted_flags(
        [(a.get("type_id"), a.get("location_flag"), a.get("is_singleton", False)) for a in assets])
    for a, flag in zip(assets, flags):
        a["assembled_or_fitted"] = flag
    return assets


def _exclude_locations_clause(exclude_location_ids: Optional[list[int]],
                              column: str = "resolved_location_id") -> tuple[str, tuple]:
    """AND clause dropping rows whose `column` is one of `exclude_location_ids`
    (ProductionConfig.excluded_system_ids, resolved to location ids by
    location_ids_in_systems). None or empty is no filter. A NULL location
    stays counted: it is unknown, not inside an excluded system."""
    if not exclude_location_ids:
        return "", ()
    return f" AND ({column} IS NULL OR NOT ({column} = ANY(?)))", ([int(i) for i in exclude_location_ids],)


@dataclass(frozen=True)
class ExcludedHangar:
    """One hangar division of one owner at one structure, hidden from a tool's
    stock and blueprint reads (the Doctrine strategic reserve, doctrine/
    reserve.py). A flag alone is not enough: it repeats at every structure and
    for every owner."""
    owner_type: str     # "character" or "corporation"
    owner_id: int
    location_id: int
    flag: str
    # With a container, only that container and everything nested in it is
    # hidden, wherever it sits; the rest of the division stays. `item_ids` is
    # that subtree (asset_subtree_item_ids). An item id cannot be matched by a
    # flag: a nested row's own flag says "Unlocked", not the division.
    container_item_id: Optional[int] = None
    item_ids: frozenset = frozenset()

    @property
    def owner_column(self) -> str:
        return "owner_character_id" if self.owner_type == "character" else "owner_corporation_id"

    @property
    def asset_table(self) -> str:
        return "character_assets" if self.owner_type == "character" else "corp_assets"

    @property
    def blueprint_table(self) -> str:
        return "character_blueprints" if self.owner_type == "character" else "corp_blueprints"


def _exclude_hangar_clause(table: str, hangar: Optional[ExcludedHangar]) -> tuple[str, tuple]:
    """AND clause dropping `hangar`'s rows from an asset table. A row with a
    NULL location or flag (synced before the column existed) stays counted:
    plain NOT (a AND b) would be NULL there and drop it. The other owner type's
    table needs no clause."""
    if hangar is None or table != hangar.asset_table:
        return "", ()
    if hangar.container_item_id is not None:
        return f" AND NOT ({table}.item_id = ANY(?))", (sorted(hangar.item_ids),)
    return (f" AND NOT COALESCE(resolved_location_id = ? AND resolved_hangar_flag = ? "
            f"AND {hangar.owner_column} = ?, FALSE)",
            (int(hangar.location_id), hangar.flag, int(hangar.owner_id)))


def _exclude_hangar_blueprint_clause(table: str, hangar: Optional[ExcludedHangar]) -> tuple[str, tuple]:
    """Same for a blueprint table, which has no resolved_hangar_flag: a
    blueprint is also an asset row with the same item_id, so ask that row."""
    if hangar is None or table != hangar.blueprint_table:
        return "", ()
    if hangar.container_item_id is not None:
        return f" AND NOT ({table}.item_id = ANY(?))", (sorted(hangar.item_ids),)
    return (f" AND NOT EXISTS (SELECT 1 FROM {hangar.asset_table} a WHERE a.item_id = {table}.item_id "
            f"AND a.{hangar.owner_column} = ? AND a.resolved_location_id = ? AND a.resolved_hangar_flag = ?)",
            (int(hangar.owner_id), int(hangar.location_id), hangar.flag))


def hangar_flag_for(hangar: Optional[ExcludedHangar], owner_type: Optional[str], owner_id: Optional[int],
                    location_id: Optional[int]) -> Optional[str]:
    """The flag to skip for this owner at this location, or None. For live ESI
    lists whose caller already narrowed to one location (a corp's rows sit
    under its Office id there, so location_id cannot be compared per row).
    None for a container reserve: no flag describes it, and these callers only
    count items lying directly in a division, never a container's contents."""
    if (hangar is None or hangar.container_item_id is not None
            or owner_type != hangar.owner_type or owner_id is None or location_id is None
            or int(owner_id) != int(hangar.owner_id) or int(location_id) != int(hangar.location_id)):
        return None
    return hangar.flag


def is_in_hangar(row: dict, owner_type: Optional[str], owner_id: Optional[int],
                 hangar: Optional[ExcludedHangar]) -> bool:
    """One asset row, snapshot or live ESI (a live row has only the raw fields;
    a nested live row then does not match, and its callers do not count nested
    rows anyway)."""
    if hangar is not None and hangar.container_item_id is not None:
        return (owner_type == hangar.owner_type and owner_id is not None
                and int(owner_id) == int(hangar.owner_id) and row.get("item_id") in hangar.item_ids)
    location_id = row.get("resolved_location_id") or row.get("location_id")
    flag = hangar_flag_for(hangar, owner_type, owner_id, location_id)
    return flag is not None and (row.get("resolved_hangar_flag") or row.get("location_flag")) == flag


def asset_subtree_item_ids(owner_type: str, owner_id: int, root_item_id: int) -> frozenset:
    """`root_item_id` and every asset of this owner nested in it, at any depth.
    Empty when the root no longer exists (repackaged, sold, destroyed)."""
    table, column = (("character_assets", "owner_character_id") if owner_type == "character"
                     else ("corp_assets", "owner_corporation_id"))
    with connect() as conn:
        rows = conn.execute(f"SELECT item_id, location_id FROM {table} WHERE {column} = ?", (int(owner_id),)).fetchall()
    children: dict[int, list[int]] = {}
    known = set()
    for item_id, location_id in rows:
        known.add(int(item_id))
        if location_id is not None:
            children.setdefault(int(location_id), []).append(int(item_id))
    root = int(root_item_id)
    if root not in known:
        return frozenset()
    found = {root}
    stack = [root]
    while stack:
        for child in children.get(stack.pop(), ()):
            if child not in found:
                found.add(child)
                stack.append(child)
    return frozenset(found)


def location_ids_in_systems(system_ids: list[int]) -> list[int]:
    """Every location id this tenant can see that lies in one of `system_ids`:
    the system ids themselves (items in space), SDE NPC stations, registry
    structures with that solar_system_id, registry structures without a known
    system whose name starts with "<system name> - " (EVE prefixes every
    structure name with its system), shared global structure names, and
    registry Offices/containers parented to any of those. Used to exclude
    whole systems from Production's stock/blueprint reads."""
    ids = sorted({int(s) for s in system_ids if s})
    if not ids:
        return []
    with connect() as conn:
        rows = conn.execute(
            "SELECT station_id FROM sde_stations WHERE solar_system_id = ANY(?) "
            "UNION SELECT location_id FROM location_registry WHERE solar_system_id = ANY(?) "
            "UNION SELECT r.location_id FROM location_registry r JOIN sde_solar_systems s "
            "ON s.solar_system_id = ANY(?) AND starts_with(r.name, s.solar_system_name || ' - ') "
            "WHERE r.solar_system_id IS NULL "
            "UNION SELECT location_id FROM global_structure_names WHERE solar_system_id = ANY(?)",
            (ids, ids, ids, ids),
        ).fetchall()
        found = set(ids) | {int(r[0]) for r in rows}
        children = conn.execute(
            "SELECT location_id FROM location_registry WHERE parent_location_id = ANY(?)",
            (sorted(found),),
        ).fetchall()
        found |= {int(r[0]) for r in children}
    return sorted(found)


def _owner_id_clause(table: str, owner_character_ids: Optional[list[int]],
                      owner_corporation_ids: Optional[list[int]]) -> tuple[str, tuple]:
    """AND clause restricting `table` to shared owner ids (docs/
    ESI_ACCESS_PLAN.md Known gap 3: only Doctrine and Trading read through
    the fail-closed accessor - this is the same restriction applied at the
    SQL level for the storage functions Production/Sorting call directly,
    in a per-type-id loop where reading every row through the accessor and
    filtering in Python would be a real performance regression).

    Both `owner_character_ids`/`owner_corporation_ids` None (the default)
    is "no filter" - existing unfiltered callers (tests reading raw table
    contents, any caller that hasn't been given resolved ids) keep today's
    behaviour. A caller that HAS resolved sharing (typically via
    `esi_data.access.shared_owner_ids`) passes both, even if one comes back
    an empty list - an empty list correctly excludes that owner type
    entirely (`= ANY('{}')` matches nothing), it is not the same as None.

    `table` decides which owner-id column applies: `character_*` tables key
    on `owner_character_id`, `corp_*` tables on `owner_corporation_id`.
    `character_sell_orders` is the one table that carries both columns
    itself (a character or a corp can each hold sell orders there - see
    esi_data/access.py's `_read_orders`), so it ORs the two lists instead
    of picking one by table name.
    """
    if table == "character_sell_orders":
        if owner_character_ids is None and owner_corporation_ids is None:
            return "", ()
        return (
            " AND (owner_character_id = ANY(?) OR owner_corporation_id = ANY(?))",
            (owner_character_ids or [], owner_corporation_ids or []),
        )
    if table.startswith("character_"):
        if owner_character_ids is None:
            return "", ()
        return " AND owner_character_id = ANY(?)", (owner_character_ids,)
    if table.startswith("corp_"):
        if owner_corporation_ids is None:
            return "", ()
        return " AND owner_corporation_id = ANY(?)", (owner_corporation_ids,)
    raise ValueError(f"_owner_id_clause: unrecognized table {table!r}")


def esi_stock_at_location(type_id: int, location_id: Optional[int],
                           tables: tuple[str, str] = ("character_assets", "corp_assets"),
                           allowed_flags: Optional[tuple[str, ...]] = None,
                           exclude_intake_at_location_id: Optional[int] = None,
                           owner_character_ids: Optional[list[int]] = None,
                           owner_corporation_ids: Optional[list[int]] = None,
                           exclude_location_ids: Optional[list[int]] = None,
                           exclude_hangar: Optional[ExcludedHangar] = None) -> float:
    """Sums character + corp asset quantities for `type_id`, optionally filtered
    to `location_id` (None = all locations - useful when the home structure's
    numeric ID isn't configured). Excludes NON_STOCK_LOCATION_FLAGS (see above).

    `tables` defaults to the shared ESI-synced asset tables
    (`character_assets` / `corp_assets`). Doctrine Stockpile does **not**
    pass a second table pair — it reads through the fail-closed accessor
    (`read_esi("assets", "doctrine")`) and sums with
    `esi_stock_from_asset_rows`. An unfiltered Doctrine read of the merged
    tables would count Production characters' assets too.

    `allowed_flags`: when a non-empty tuple, an *additional*
    `resolved_hangar_flag IN (...)` filter restricting the count to just
    those hangar/office divisions (e.g. ProductionConfig.stock_hangar_flags/
    DoctrineConfig.stockpile_hangar_flags - see production/constants.py
    HANGAR_DIVISION_FLAGS) - lets a tool count only the corp-hangar division
    it's actually been assigned, instead of the whole shared hangar every
    other tool also lands cargo in (see CLAUDE.md's Wareneingang/hangar-
    sorting note). Filters on resolved_hangar_flag, not the raw
    location_flag column, so an item nested inside a container/ship sitting
    in the division is still counted (see _resolve_hangar_flags - the raw
    column would read as e.g. "Unlocked" for anything nested one level
    deeper than the flagged container). None or an empty tuple (the
    default) leaves today's behaviour unchanged: every
    non-NON_STOCK_LOCATION_FLAGS flag counts, regardless of which division
    it's in.

    `exclude_intake_at_location_id`: when set, stacks whose (owner_name,
    resolved_hangar_flag) pair is a configured sorting_intake_sources row
    *and* whose resolved_location_id is this structure are not counted.
    Callers pass ProductionConfig.home_location_id (C-J) so Wareneingang
    staging isn't treated as already-available Production/Doctrine stock.
    Location-scoped on purpose: the same owner+flag name at another station
    (a Jita Hangar, a second office) is real independent stock and must
    still count. None (the default) is opt-in, same convention as
    allowed_flags - this helper stays config-agnostic.

    Filters on resolved_location_id (GitHub issue #4/#20), not the raw
    location_id column - replace_assets computes that once at sync time by
    walking each item up through however many nested containers (a corp's
    rented Office, a station container, a ship's cargo, any depth/combination
    of those) it takes to reach the outermost station/structure id, so this
    query no longer needs its own location-resolution logic (formerly a
    single hardcoded Office-nesting special case here, which silently
    under-counted anything nested one level deeper than that, e.g. a
    container sitting inside a corp hangar - confirmed real cause of a
    "300M tritanium sitting at C-J invisible to Distribution" bug report).

    `owner_character_ids`/`owner_corporation_ids`: see `_owner_id_clause`.
    Both None (the default) is unfiltered - existing callers that haven't
    been migrated to resolve sharing keep today's behaviour.

    `exclude_location_ids`: see `_exclude_locations_clause`.
    `exclude_hangar`: see `_exclude_hangar_clause`."""
    return esi_stock_at_location_bulk(
        [type_id], location_id, tables=tables, allowed_flags=allowed_flags,
        exclude_intake_at_location_id=exclude_intake_at_location_id,
        owner_character_ids=owner_character_ids, owner_corporation_ids=owner_corporation_ids,
        exclude_location_ids=exclude_location_ids, exclude_hangar=exclude_hangar,
    )[type_id]


def esi_stock_at_location_bulk(type_ids: list[int], location_id: Optional[int],
                                tables: tuple[str, str] = ("character_assets", "corp_assets"),
                                allowed_flags: Optional[tuple[str, ...]] = None,
                                exclude_intake_at_location_id: Optional[int] = None,
                                owner_character_ids: Optional[list[int]] = None,
                                owner_corporation_ids: Optional[list[int]] = None,
                                exclude_location_ids: Optional[list[int]] = None,
                                exclude_hangar: Optional[ExcludedHangar] = None) -> dict[int, float]:
    """Same filters as esi_stock_at_location, one GROUP BY type_id query per
    asset table instead of one query per type_id. Missing ids map to 0.0.
    Empty input is `{}` and opens no connection. esi_stock_at_location is a
    thin wrapper so existing single-id callers (and their tests) stay put.
    `owner_character_ids`/`owner_corporation_ids`: see `_owner_id_clause`."""
    unique = list(dict.fromkeys(type_ids))
    if not unique:
        return {}
    allowed_clause = ""
    allowed_params: tuple = ()
    if allowed_flags:
        allowed_placeholders = ",".join("?" * len(allowed_flags))
        allowed_clause = f" AND resolved_hangar_flag IN ({allowed_placeholders})"
        allowed_params = tuple(allowed_flags)
    totals = {tid: 0.0 for tid in unique}
    loc_clause, loc_params = _exclude_locations_clause(exclude_location_ids)
    with connect() as conn:
        for table in tables:
            exclude_clause = ""
            exclude_params: tuple = ()
            if exclude_intake_at_location_id is not None:
                exclude_clause = (
                    " AND NOT ("
                    "resolved_location_id = ? "
                    "AND EXISTS ("
                    "SELECT 1 FROM sorting_intake_sources s "
                    f"WHERE s.owner_name = {table}.owner_name "
                    f"AND s.hangar_flag = {table}.resolved_hangar_flag"
                    ")"
                    ")"
                )
                exclude_params = (exclude_intake_at_location_id,)
            owner_clause, owner_params = _owner_id_clause(table, owner_character_ids, owner_corporation_ids)
            hangar_clause, hangar_params = _exclude_hangar_clause(table, exclude_hangar)
            if location_id is None:
                rows = conn.execute(
                    f"SELECT type_id, COALESCE(SUM(quantity), 0) FROM {table} "
                    f"WHERE type_id = ANY(?) AND NOT assembled_or_fitted "
                    f"AND {NON_STOCK_SQL}"
                    f"{allowed_clause}{exclude_clause}{owner_clause}{loc_clause}{hangar_clause} GROUP BY type_id",
                    (list(unique), *NON_STOCK_SQL_PARAMS, *allowed_params, *exclude_params, *owner_params,
                     *loc_params, *hangar_params),
                ).fetchall()
            else:
                rows = conn.execute(
                    f"SELECT type_id, COALESCE(SUM(quantity), 0) FROM {table} "
                    f"WHERE type_id = ANY(?) AND resolved_location_id = ? AND NOT assembled_or_fitted "
                    f"AND {NON_STOCK_SQL}"
                    f"{allowed_clause}{exclude_clause}{owner_clause}{loc_clause}{hangar_clause} GROUP BY type_id",
                    (list(unique), location_id, *NON_STOCK_SQL_PARAMS, *allowed_params, *exclude_params,
                     *owner_params, *loc_params, *hangar_params),
                ).fetchall()
            for tid, qty in rows:
                if tid in totals:
                    totals[tid] += qty
    return totals


def esi_stock_by_location_bulk(type_ids: list[int],
                               allowed_flags: Optional[tuple[str, ...]] = None,
                               owner_character_ids: Optional[list[int]] = None,
                               owner_corporation_ids: Optional[list[int]] = None,
                               exclude_location_ids: Optional[list[int]] = None,
                               exclude_hangar: Optional[ExcludedHangar] = None,
                               ) -> dict[int, dict[int, float]]:
    """Per type, quantity per resolved_location_id across character + corp
    assets - {type_id: {location_id: qty}}. Same NON_STOCK_LOCATION_FLAGS/
    `allowed_flags`/owner filters as esi_stock_at_location_bulk, one GROUP BY
    per asset table instead of one query per (type, location). Types with no
    stock map to {}. Empty input is `{}` and opens no connection."""
    unique = list(dict.fromkeys(type_ids))
    if not unique:
        return {}
    allowed_clause = ""
    allowed_params: tuple = ()
    if allowed_flags:
        allowed_clause = f" AND resolved_hangar_flag IN ({','.join('?' * len(allowed_flags))})"
        allowed_params = tuple(allowed_flags)
    totals: dict[int, dict[int, float]] = {tid: {} for tid in unique}
    loc_clause, loc_params = _exclude_locations_clause(exclude_location_ids)
    with connect() as conn:
        for table in ("character_assets", "corp_assets"):
            owner_clause, owner_params = _owner_id_clause(table, owner_character_ids, owner_corporation_ids)
            hangar_clause, hangar_params = _exclude_hangar_clause(table, exclude_hangar)
            rows = conn.execute(
                f"SELECT type_id, resolved_location_id, COALESCE(SUM(quantity), 0) FROM {table} "
                f"WHERE type_id = ANY(?) AND resolved_location_id IS NOT NULL AND NOT assembled_or_fitted "
                f"AND {NON_STOCK_SQL}"
                f"{allowed_clause}{owner_clause}{loc_clause}{hangar_clause} GROUP BY type_id, resolved_location_id",
                (list(unique), *NON_STOCK_SQL_PARAMS, *allowed_params, *owner_params, *loc_params, *hangar_params),
            ).fetchall()
            for tid, location_id, qty in rows:
                if tid in totals:
                    totals[tid][location_id] = totals[tid].get(location_id, 0.0) + qty
    return totals


def esi_stock_from_asset_rows(
    rows: list[dict],
    type_ids: list[int],
    location_id: Optional[int],
    allowed_flags: Optional[tuple[str, ...]] = None,
    exclude_intake_at_location_id: Optional[int] = None,
) -> dict[int, float]:
    """Same filters as esi_stock_at_location_bulk, applied to already-fetched
    accessor rows instead of querying asset tables. Doctrine Stockpile uses
    this after `read_esi("assets", "doctrine")` so Production-only owners
    cannot leak into Ist. Missing ids map to 0.0. Empty `type_ids` is `{}`.
    """
    unique = list(dict.fromkeys(type_ids))
    if not unique:
        return {}
    wanted = set(unique)
    allowed = set(allowed_flags) if allowed_flags else None
    intake_pairs: set[tuple[str, str]] = set()
    if exclude_intake_at_location_id is not None:
        intake_pairs = {
            (owner_name, hangar_flag)
            for _id, _kind, owner_name, hangar_flag, _label in load_sorting_intake_sources()
            if owner_name is not None
        }
    totals = {tid: 0.0 for tid in unique}
    for row in rows:
        type_id = row.get("type_id")
        if type_id not in wanted or row.get("assembled_or_fitted"):
            continue
        if is_non_stock_asset(row):
            continue
        resolved_loc = row.get("resolved_location_id")
        if location_id is not None and resolved_loc != location_id:
            continue
        resolved_flag = row.get("resolved_hangar_flag")
        if allowed is not None and resolved_flag not in allowed:
            continue
        if (
            exclude_intake_at_location_id is not None
            and resolved_loc == exclude_intake_at_location_id
            and (row.get("owner_name"), resolved_flag) in intake_pairs
        ):
            continue
        qty = row.get("quantity") or 0
        totals[type_id] += qty
    return totals


def assets_at_flag(flag: str, tables: tuple[str, ...] = ("character_assets", "corp_assets"),
                   owner_name: Optional[str] = None,
                   location_id: Optional[int] = None,
                   owner_character_ids: Optional[list[int]] = None,
                   owner_corporation_ids: Optional[list[int]] = None) -> list[tuple[int, float]]:
    """For a single hangar division (`resolved_hangar_flag`, e.g. a character's
    personal "Hangar" or a corp CorpSAG*), every `type_id` currently sitting
    there and its summed quantity. Unlike esi_stock_at_location, this has no
    type_id filter (it answers "what's in this division at all", not "how
    much of one item").

    `tables` defaults to both character and corp asset tables - pass a
    one-element tuple (e.g. `("character_assets",)` / `("corp_assets",)`)
    when the caller already knows which side a sorting_intake_sources row
    refers to (see eve_trader/sorting/). `owner_name`: when set, an extra
    `AND owner_name = ?` filter so a character source only counts that
    character's personal hangar, not every other character's Hangar sitting
    in the same table. `location_id`: when set, an extra
    `AND resolved_location_id = ?` filter (same resolved column
    esi_stock_at_location uses - see its own docstring) so a hangar-division
    flag like "Hangar" only counts the copy of that division sitting at one
    specific structure/station, not every station a character has ever
    visited with cargo in a "Hangar" flag (a character routinely has both a
    Jita "Hangar" and a C-J "Hangar", and a Wareneingang source cares about
    exactly one of those). Both `owner_name`/`location_id` default to None
    (today's unfiltered-in-that-dimension behaviour) so existing callers
    that don't pass them are unaffected.

    Filters on resolved_hangar_flag (see _resolve_hangar_flags), not the raw
    location_flag column - a fresh Wareneingang delivery routinely arrives
    as a single container/wrapped courier contract sitting in the division,
    with its actual contents one level deeper (raw flag "Unlocked"/similar);
    filtering the raw column would report the Wareneingang as empty even
    while it visibly holds a container full of stock. Same
    NON_STOCK_LOCATION_FLAGS exclusion would be a no-op here (a real hangar
    division flag is never one of those), so it's deliberately not applied -
    keep this simple rather than importing filter logic that can never fire
    for a real caller.

    `owner_character_ids`/`owner_corporation_ids`: see `_owner_id_clause` -
    Sorting passes both (resolved once per `_intake_from_sources` call, not
    per source) so an intake source naming a character/corp that has since
    been unshared with Sorting stops counting, same as every other tool's
    reads (Known gap 3, docs/ESI_ACCESS_PLAN.md)."""
    owner_clause = ""
    owner_params: tuple = ()
    if owner_name is not None:
        owner_clause = " AND owner_name = ?"
        owner_params = (owner_name,)
    location_clause = ""
    location_params: tuple = ()
    if location_id is not None:
        location_clause = " AND resolved_location_id = ?"
        location_params = (location_id,)
    with connect() as conn:
        totals: dict[int, float] = {}
        for table in tables:
            id_clause, id_params = _owner_id_clause(table, owner_character_ids, owner_corporation_ids)
            rows = conn.execute(
                f"SELECT type_id, COALESCE(SUM(quantity), 0) FROM {table} "
                f"WHERE resolved_hangar_flag = ? AND NOT assembled_or_fitted"
                f"{owner_clause}{location_clause}{id_clause} GROUP BY type_id",
                (flag, *owner_params, *location_params, *id_params),
            ).fetchall()
            for type_id, qty in rows:
                totals[type_id] = totals.get(type_id, 0.0) + qty
    return sorted(totals.items())


# --------------------------------------------------------------- sorting intake
def add_sorting_intake_source(source_kind: str, hangar_flag: str,
                               owner_name: Optional[str] = None,
                               label: Optional[str] = None) -> int:
    """Inserts one sorting_intake_sources row for the current tenant.
    Returns the new surrogate id. owner_name is required for both kinds
    (the table CHECK rejects NULL/empty) - a violating insert raises from
    Postgres rather than being papered over here."""
    with connect() as conn:
        row = conn.execute(
            "INSERT INTO sorting_intake_sources (source_kind, owner_name, hangar_flag, label) "
            "VALUES (?, ?, ?, ?) RETURNING id",
            (source_kind, owner_name, hangar_flag, label),
        ).fetchone()
    return int(row[0])


def remove_sorting_intake_source(source_id: int) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM sorting_intake_sources WHERE id = ?", (source_id,))


def load_sorting_intake_sources() -> list[tuple[int, str, Optional[str], str, Optional[str]]]:
    """Returns (id, source_kind, owner_name, hangar_flag, label) for every
    configured Wareneingang source of the current tenant. owner_name is
    the character or corp whose assets that source counts."""
    with connect() as conn:
        return conn.execute(
            "SELECT id, source_kind, owner_name, hangar_flag, label "
            "FROM sorting_intake_sources ORDER BY id",
        ).fetchall()


def set_esi_sync_time(scope: str, synced_at: str) -> None:
    """`scope`: "production" or "trading". `synced_at`: ISO-8601 UTC timestamp."""
    with connect() as conn:
        conn.execute(
            "INSERT INTO esi_sync_state (scope, synced_at) VALUES (?, ?) "
            "ON CONFLICT(tenant_id, scope) DO UPDATE SET synced_at=excluded.synced_at",
            (scope, synced_at),
        )


def get_candidate_search_offset() -> int:
    """See candidate_search_cursor - defaults to 0 (start of the list) if no
    safe-mode search has run yet."""
    with connect() as conn:
        row = conn.execute("SELECT offset_value FROM candidate_search_cursor WHERE id = 1").fetchone()
    return row[0] if row else 0


def set_candidate_search_offset(offset: int) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO candidate_search_cursor (id, offset_value) VALUES (1, ?) "
            "ON CONFLICT(tenant_id, id) DO UPDATE SET offset_value=excluded.offset_value",
            (offset,),
        )


_PIPELINE_RUN_SELECT = (
    "id, job_name, tool, status, started_at, updated_at, finished_at, progress, result, error"
)


def _serialize_pipeline_run(row) -> dict:
    """Turns a pipeline_runs SELECT row into the JSON-safe dict the status
    endpoint / frontend poll. psycopg returns UUID/datetime/JSONB natively."""
    (run_id, job_name, tool, status, started_at, updated_at, finished_at,
     progress, result, error) = row
    return {
        "run_id": str(run_id),
        "job_name": job_name,
        "tool": tool,
        "status": status,
        "started_at": started_at.isoformat() if started_at else None,
        "updated_at": updated_at.isoformat() if updated_at else None,
        "finished_at": finished_at.isoformat() if finished_at else None,
        "progress": progress,
        "result": result,
        "error": error,
    }


def start_pipeline_run(job_name: str, tool: str = "trading") -> str:
    """Inserts a `running` row and returns its id. Raises psycopg
    UniqueViolation if this tenant already has any running job
    (see pipeline_runs_one_running_per_tenant) - the runner converts that
    to ConflictError."""
    run_id = str(uuid.uuid4())
    with connect() as conn:
        conn.execute(
            "INSERT INTO pipeline_runs (id, job_name, tool, status) VALUES (?, ?, ?, 'running')",
            (run_id, job_name, tool),
        )
    return run_id


def update_pipeline_run_progress(run_id: str, progress: dict) -> None:
    with connect() as conn:
        conn.execute(
            "UPDATE pipeline_runs SET progress = ?, updated_at = now() WHERE id = ?",
            (Jsonb(progress), run_id),
        )


def finish_pipeline_run(run_id: str, status: str, result: Optional[dict] = None,
                         error: Optional[str] = None) -> None:
    with connect() as conn:
        conn.execute(
            "UPDATE pipeline_runs SET status = ?, finished_at = now(), updated_at = now(), "
            "result = ?, error = ? WHERE id = ?",
            (status, Jsonb(result) if result is not None else None, error, run_id),
        )


def get_running_pipeline_run(job_name: Optional[str] = None) -> Optional[dict]:
    """The in-flight background job for this tenant. `job_name=None` (the
    default) matches any job - every tool shares one running lock. Pass a
    name only when a caller genuinely cares which job is running."""
    with connect() as conn:
        if job_name is None:
            row = conn.execute(
                f"SELECT {_PIPELINE_RUN_SELECT} "
                "FROM pipeline_runs WHERE status = 'running' "
                "ORDER BY started_at DESC LIMIT 1",
            ).fetchone()
        else:
            row = conn.execute(
                f"SELECT {_PIPELINE_RUN_SELECT} "
                "FROM pipeline_runs WHERE job_name = ? AND status = 'running' "
                "ORDER BY started_at DESC LIMIT 1",
                (job_name,),
            ).fetchone()
    return _serialize_pipeline_run(row) if row else None


def get_latest_pipeline_run(job_name: Optional[str] = None,
                             tool: Optional[str] = None) -> Optional[dict]:
    """Most recently started job for this tenant. `tool` scopes to one
    tool's history (status pollers); `job_name` is the older single-job
    filter. Running rows sort first only by started_at, not status -
    callers that need the in-flight job should use get_running_pipeline_run."""
    with connect() as conn:
        if job_name is not None and tool is not None:
            row = conn.execute(
                f"SELECT {_PIPELINE_RUN_SELECT} FROM pipeline_runs "
                "WHERE job_name = ? AND tool = ? ORDER BY started_at DESC LIMIT 1",
                (job_name, tool),
            ).fetchone()
        elif job_name is not None:
            row = conn.execute(
                f"SELECT {_PIPELINE_RUN_SELECT} FROM pipeline_runs "
                "WHERE job_name = ? ORDER BY started_at DESC LIMIT 1",
                (job_name,),
            ).fetchone()
        elif tool is not None:
            row = conn.execute(
                f"SELECT {_PIPELINE_RUN_SELECT} FROM pipeline_runs "
                "WHERE tool = ? ORDER BY started_at DESC LIMIT 1",
                (tool,),
            ).fetchone()
        else:
            row = conn.execute(
                f"SELECT {_PIPELINE_RUN_SELECT} FROM pipeline_runs "
                "ORDER BY started_at DESC LIMIT 1",
            ).fetchone()
    return _serialize_pipeline_run(row) if row else None


def get_pipeline_run(run_id: str) -> Optional[dict]:
    with connect() as conn:
        row = conn.execute(
            f"SELECT {_PIPELINE_RUN_SELECT} FROM pipeline_runs WHERE id = ?",
            (run_id,),
        ).fetchone()
    return _serialize_pipeline_run(row) if row else None


def fail_stale_pipeline_runs(job_name: Optional[str] = None, stale_after_seconds: int = 7200) -> int:
    """Marks `running` rows whose updated_at is older than `stale_after_seconds`
    as failed so a crashed worker can't block this tenant forever. Returns
    how many rows were flipped. 2h default is well above a legitimate full
    search of a large universe, and well below "wait until someone notices
    the button is stuck". `job_name=None` covers every background job for
    this tenant (the shared lock means a stale Doctrine sync would otherwise
    block Refresh Shortlist)."""
    with connect() as conn:
        if job_name is None:
            cur = conn.execute(
                "UPDATE pipeline_runs SET status = 'failed', finished_at = now(), updated_at = now(), "
                "error = 'Stale running job (process restarted or hung)' "
                "WHERE status = 'running' "
                "AND updated_at < now() - (? * INTERVAL '1 second')",
                (stale_after_seconds,),
            )
        else:
            cur = conn.execute(
                "UPDATE pipeline_runs SET status = 'failed', finished_at = now(), updated_at = now(), "
                "error = 'Stale running job (process restarted or hung)' "
                "WHERE job_name = ? AND status = 'running' "
                "AND updated_at < now() - (? * INTERVAL '1 second')",
                (job_name, stale_after_seconds),
            )
        return cur.rowcount or 0


def get_esi_sync_time(scope: str) -> Optional[str]:
    with connect() as conn:
        row = conn.execute("SELECT synced_at FROM esi_sync_state WHERE scope = ?", (scope,)).fetchone()
    return row[0] if row else None


def esi_incoming_industry_qty(product_type_id: int,
                              owner_character_ids: Optional[list[int]] = None,
                              owner_corporation_ids: Optional[list[int]] = None,
                              exclude_location_ids: Optional[list[int]] = None) -> dict[str, float]:
    """Returns {'runs': total outstanding job runs, 'jobs': job count} for
    `product_type_id` across character + corp industry jobs. Converting runs
    to output quantity needs the blueprint's product qty/run (see
    get_blueprint_for_product) - done in engine.py, not here.

    Counts active/paused/ready jobs - same "still outstanding" status set
    jobs.py character_slot_overview() already uses. Confirmed real bug: this
    used to only count 'active', so a job that finished running and is just
    sitting there as 'ready' (completed, waiting to be picked up/delivered -
    its output already exists) wasn't counted as incoming stock at all,
    understating current+incoming supply and causing the Bauliste to plan to
    build/buy more of something that's already sitting there completed.

    `owner_character_ids`/`owner_corporation_ids`: see `_owner_id_clause` -
    both None (the default) is unfiltered. A caller that has resolved
    sharing passes both, even when one list is empty."""
    return esi_incoming_industry_qty_bulk(
        [product_type_id],
        owner_character_ids=owner_character_ids,
        owner_corporation_ids=owner_corporation_ids,
        exclude_location_ids=exclude_location_ids,
    )[product_type_id]


def esi_incoming_industry_qty_bulk(product_type_ids: list[int],
                                   owner_character_ids: Optional[list[int]] = None,
                                   owner_corporation_ids: Optional[list[int]] = None,
                                   exclude_location_ids: Optional[list[int]] = None,
                                   ) -> dict[int, dict[str, float]]:
    """Same filters as esi_incoming_industry_qty, one GROUP BY product_type_id
    query per industry-jobs table. Missing ids map to runs=0/jobs=0. Empty
    input is `{}` and opens no connection."""
    unique = list(dict.fromkeys(product_type_ids))
    if not unique:
        return {}
    out = {tid: {"runs": 0.0, "jobs": 0.0} for tid in unique}
    loc_clause, loc_params = _exclude_locations_clause(exclude_location_ids, "output_location_id")
    with connect() as conn:
        for table in ("character_industry_jobs", "corp_industry_jobs"):
            id_clause, id_params = _owner_id_clause(table, owner_character_ids, owner_corporation_ids)
            rows = conn.execute(
                f"SELECT product_type_id, COALESCE(SUM(runs), 0), COUNT(*) FROM {table} "
                "WHERE product_type_id = ANY(?) AND status IN ('active', 'paused', 'ready')"
                f"{id_clause}{loc_clause} GROUP BY product_type_id",
                (list(unique), *id_params, *loc_params),
            ).fetchall()
            for tid, runs, jobs in rows:
                if tid in out:
                    out[tid]["runs"] += runs
                    out[tid]["jobs"] += jobs
    return out


def _ledger_owner_clause(owner_character_ids: Optional[list[int]],
                        owner_corporation_ids: Optional[list[int]],
                        alias: str = "j") -> tuple[str, tuple]:
    """AND clause restricting a ledger table (owner_type/owner_id columns) to
    the given owners. Both None is no filter; an empty list excludes that
    owner type (same convention as `_owner_id_clause`)."""
    if owner_character_ids is None and owner_corporation_ids is None:
        return "", ()
    return (
        f" AND (({alias}.owner_type = 'character' AND {alias}.owner_id = ANY(?)) "
        f"OR ({alias}.owner_type = 'corporation' AND {alias}.owner_id = ANY(?)))",
        ([int(i) for i in owner_character_ids or []], [int(i) for i in owner_corporation_ids or []]),
    )


# A job that is still in the live snapshot is already counted by
# esi_incoming_industry_qty; this keeps the lag readers from counting it twice.
_NOT_IN_JOB_SNAPSHOT = (
    " AND NOT EXISTS (SELECT 1 FROM character_industry_jobs s WHERE s.job_id = j.job_id)"
    " AND NOT EXISTS (SELECT 1 FROM corp_industry_jobs s WHERE s.job_id = j.job_id)"
)


def delivered_job_outputs_after_assets(
        owner_character_ids: Optional[list[int]] = None,
        owner_corporation_ids: Optional[list[int]] = None,
        exclude_location_ids: Optional[list[int]] = None) -> dict[tuple[int, Optional[int]], float]:
    """Output of Manufacturing/Reaction jobs that were delivered after the
    owner's asset snapshot was generated: `{(product_type_id, station_id):
    quantity}`.

    ESI caches industry jobs ~5 min but assets ~60 min, so a fresh job sync
    can drop a delivered job (the snapshot is `include_completed=false`)
    while the asset snapshot does not show its output yet. Without this the
    output is in neither source and lands on the Bauliste again. The job's
    completion is compared with the same owner's `esi_freshness.data_as_of`
    for `assets` (ESI `Last-Modified`); an owner without an asset sync is
    left out. The job archive (`ledger_industry_jobs`) is read because it
    keeps delivered jobs. Output lands in the job's own station/structure,
    so `station_id` is the location."""
    owner_clause, owner_params = _ledger_owner_clause(owner_character_ids, owner_corporation_ids)
    loc_clause, loc_params = _exclude_locations_clause(exclude_location_ids, "j.station_id")
    with connect() as conn:
        rows = conn.execute(
            "SELECT j.product_type_id, j.station_id, "
            "SUM(COALESCE(j.successful_runs, j.runs) * p.quantity) "
            "FROM ledger_industry_jobs j "
            "JOIN esi_freshness f ON f.owner_type = j.owner_type AND f.owner_id = j.owner_id "
            "AND f.data_kind = 'assets' "
            "JOIN sde_blueprint_products p ON p.blueprint_type_id = j.blueprint_type_id "
            "AND p.activity_id = j.activity_id AND p.product_type_id = j.product_type_id "
            "WHERE j.activity_id IN (1, 11) AND j.status = 'delivered' "
            "AND j.completed_date > COALESCE(f.data_as_of, f.last_success_at)"
            f"{owner_clause}{loc_clause}{_NOT_IN_JOB_SNAPSHOT} "
            "GROUP BY j.product_type_id, j.station_id",
            (*owner_params, *loc_params),
        ).fetchall()
    return {
        (int(r[0]), int(r[1]) if r[1] is not None else None): float(r[2] or 0)
        for r in rows if r[0] is not None
    }


def started_job_inputs_after_assets(
        owner_character_ids: Optional[list[int]] = None,
        owner_corporation_ids: Optional[list[int]] = None,
        exclude_location_ids: Optional[list[int]] = None) -> dict[tuple[int, Optional[int]], float]:
    """Materials of jobs started after the owner's asset snapshot was
    generated: `{(type_id, station_id): quantity}` from the frozen job inputs
    (`ledger_job_inputs`). The asset snapshot still shows those materials in
    the hangar although the job already consumed them. Every status counts:
    a cancelled job does not return its materials."""
    owner_clause, owner_params = _ledger_owner_clause(owner_character_ids, owner_corporation_ids)
    loc_clause, loc_params = _exclude_locations_clause(exclude_location_ids, "j.station_id")
    with connect() as conn:
        rows = conn.execute(
            "SELECT i.type_id, j.station_id, SUM(i.quantity) "
            "FROM ledger_job_inputs i "
            "JOIN ledger_industry_jobs j ON j.owner_type = i.owner_type "
            "AND j.owner_id = i.owner_id AND j.job_id = i.job_id "
            "JOIN esi_freshness f ON f.owner_type = j.owner_type AND f.owner_id = j.owner_id "
            "AND f.data_kind = 'assets' "
            "WHERE j.start_date > COALESCE(f.data_as_of, f.last_success_at)"
            f"{owner_clause}{loc_clause} "
            "GROUP BY i.type_id, j.station_id",
            (*owner_params, *loc_params),
        ).fetchall()
    return {
        (int(r[0]), int(r[1]) if r[1] is not None else None): float(r[2] or 0)
        for r in rows
    }


def delivered_inventions_after_blueprints_by_type(
        owner_character_ids: Optional[list[int]] = None,
        owner_corporation_ids: Optional[list[int]] = None,
        exclude_location_ids: Optional[list[int]] = None) -> dict[int, float]:
    """delivered_inventions_after_blueprints for every product, in one query."""
    owner_clause, owner_params = _ledger_owner_clause(owner_character_ids, owner_corporation_ids)
    loc_clause, loc_params = _exclude_locations_clause(exclude_location_ids, "j.output_location_id")
    with connect() as conn:
        rows = conn.execute(
            "SELECT j.product_type_id, COALESCE(SUM(COALESCE(j.successful_runs, 0)), 0) "
            "FROM ledger_industry_jobs j "
            "JOIN esi_freshness f ON f.owner_type = j.owner_type AND f.owner_id = j.owner_id "
            "AND f.data_kind = 'blueprints' "
            "WHERE j.activity_id = 8 AND j.status = 'delivered' "
            "AND j.completed_date > COALESCE(f.data_as_of, f.last_success_at)"
            f"{owner_clause}{loc_clause}{_NOT_IN_JOB_SNAPSHOT} GROUP BY j.product_type_id",
            (*owner_params, *loc_params),
        ).fetchall()
    return {r[0]: float(r[1] or 0) for r in rows}


def delivered_inventions_after_blueprints(
        product_type_id: int,
        owner_character_ids: Optional[list[int]] = None,
        owner_corporation_ids: Optional[list[int]] = None,
        exclude_location_ids: Optional[list[int]] = None) -> float:
    """Invented BPCs (successful runs) for `product_type_id` from invention
    jobs delivered after the owner's blueprint snapshot was generated - the
    blueprints kind is synced rarely, so the copies are missing there while
    the job already left the job snapshot. Same rule as
    `delivered_job_outputs_after_assets`. `exclude_location_ids` drops jobs
    whose output location is in an excluded system."""
    owner_clause, owner_params = _ledger_owner_clause(owner_character_ids, owner_corporation_ids)
    loc_clause, loc_params = _exclude_locations_clause(exclude_location_ids, "j.output_location_id")
    with connect() as conn:
        row = conn.execute(
            "SELECT COALESCE(SUM(COALESCE(j.successful_runs, 0)), 0) "
            "FROM ledger_industry_jobs j "
            "JOIN esi_freshness f ON f.owner_type = j.owner_type AND f.owner_id = j.owner_id "
            "AND f.data_kind = 'blueprints' "
            "WHERE j.activity_id = 8 AND j.product_type_id = ? AND j.status = 'delivered' "
            "AND j.completed_date > COALESCE(f.data_as_of, f.last_success_at)"
            f"{owner_clause}{loc_clause}{_NOT_IN_JOB_SNAPSHOT}",
            (product_type_id, *owner_params, *loc_params),
        ).fetchone()
    return float(row[0] or 0)


def esi_expected_invention_successes_by_type(
        owner_character_ids: Optional[list[int]] = None,
        owner_corporation_ids: Optional[list[int]] = None,
        exclude_location_ids: Optional[list[int]] = None) -> dict[int, tuple[float, float]]:
    """esi_expected_invention_successes for every product in one query per
    table: {product_type_id: (expected successes of jobs with a known
    probability, runs of jobs without one)}. The caller applies its own
    fallback probability to the second figure."""
    loc_clause, loc_params = _exclude_locations_clause(exclude_location_ids, "output_location_id")
    out: dict[int, tuple[float, float]] = {}
    with connect() as conn:
        for table in ("character_industry_jobs", "corp_industry_jobs"):
            id_clause, id_params = _owner_id_clause(table, owner_character_ids, owner_corporation_ids)
            rows = conn.execute(
                "SELECT product_type_id, COALESCE(SUM(runs * probability), 0), "
                f"COALESCE(SUM(runs) FILTER (WHERE probability IS NULL), 0) FROM {table} "
                "WHERE activity_id = 8 AND status IN ('active', 'paused', 'ready')"
                f"{id_clause}{loc_clause} GROUP BY product_type_id",
                (*id_params, *loc_params),
            ).fetchall()
            for type_id, known, unknown_runs in rows:
                before = out.get(type_id, (0.0, 0.0))
                out[type_id] = (before[0] + float(known), before[1] + float(unknown_runs))
    return out


def esi_expected_invention_successes(product_type_id: int, fallback_probability: float,
                                     owner_character_ids: Optional[list[int]] = None,
                                     owner_corporation_ids: Optional[list[int]] = None,
                                     exclude_location_ids: Optional[list[int]] = None) -> float:
    """Expected number of successful inventions (= invented BPCs) still
    outstanding for `product_type_id` (the invented T2/T3 blueprint):
    SUM(runs x probability) over active/paused/ready invention jobs (activity
    8), character + corp. `probability` is ESI's own per-job success chance;
    a row synced before that column existed falls back to
    `fallback_probability`. Turning BPCs into BPC runs needs the decryptor,
    which ESI does not report - done in engine.py.

    Same status set, owner and output-location filtering as
    esi_incoming_industry_qty."""
    total = 0.0
    loc_clause, loc_params = _exclude_locations_clause(exclude_location_ids, "output_location_id")
    with connect() as conn:
        for table in ("character_industry_jobs", "corp_industry_jobs"):
            id_clause, id_params = _owner_id_clause(table, owner_character_ids, owner_corporation_ids)
            row = conn.execute(
                f"SELECT COALESCE(SUM(runs * COALESCE(probability, ?)), 0) FROM {table} "
                "WHERE product_type_id = ? AND activity_id = 8 "
                "AND status IN ('active', 'paused', 'ready')"
                f"{id_clause}{loc_clause}",
                (fallback_probability, product_type_id, *id_params, *loc_params),
            ).fetchone()
            total += float(row[0])
    return total


def load_all_assets(owner_character_ids: Optional[list[int]] = None,
                     owner_corporation_ids: Optional[list[int]] = None) -> list[tuple]:
    """Returns (type_id, quantity) across character + corp assets, excluding
    blueprint items - those are valued separately via load_owned_blueprints
    (their own table carries the ME/TE that actually matters), never
    double-counted here. For Portfolio's Total Wealth (PORTFOLIO_REWORK_
    PLAN.md section 6) - `owner_character_ids`/`owner_corporation_ids`: see
    `_owner_id_clause`, both None is unfiltered.

    Excludes by `item_id` against the matching blueprints table
    (character_blueprints/corp_blueprints), NOT by the asset table's own
    `is_blueprint_copy` column - that column is only ever set `true` for a
    BPC; ESI omits the field entirely for a BPO (stored as 0/false the same
    as a genuinely non-blueprint item, per `_asset_rows`'s `int(bool(...))`
    conversion), so filtering on it alone leaves every BPO counted twice
    (once here, once via load_owned_blueprints) - confirmed real in review.
    A blueprint's item_id is always also present in its asset table's row
    (ESI's assets endpoint lists blueprints too; `replace_blueprints`
    already relies on this same overlap to resolve a blueprint's location),
    so the exclusion is exact for both BPOs and BPCs - as long as the
    owner's blueprints are synced. An owner sharing assets without
    blueprints has no blueprint rows, so its blueprints stay in here
    (load_assets_grouped flags their copies for that case)."""
    with connect() as conn:
        rows = []
        for asset_table, bp_table in (
            ("character_assets", "character_blueprints"),
            ("corp_assets", "corp_blueprints"),
        ):
            id_clause, id_params = _owner_id_clause(asset_table, owner_character_ids, owner_corporation_ids)
            where_clause = f"WHERE {id_clause[5:]} AND " if id_clause else "WHERE "
            rows.extend(conn.execute(
                f"SELECT type_id, quantity FROM {asset_table} {where_clause}"
                f"item_id NOT IN (SELECT item_id FROM {bp_table})",
                id_params,
            ).fetchall())
    return rows


def wallet_balances_by_owner(char_ids: Optional[list[int]] = None,
                              corp_ids: Optional[list[int]] = None) -> list[tuple]:
    """(owner_type, owner_id, balance) for the given owners. Empty lists
    return [] and do not query. Portfolio's breakdown attributes ISK to
    the owner who shared wallet_balance."""
    rows: list[tuple] = []
    with connect() as conn:
        if char_ids:
            fetched = conn.execute(
                "SELECT owner_character_id, COALESCE(SUM(balance), 0) "
                "FROM character_wallet_balances WHERE owner_character_id = ANY(?) "
                "GROUP BY owner_character_id",
                ([int(c) for c in char_ids],),
            ).fetchall()
            rows.extend(("character", int(owner_id), float(balance)) for owner_id, balance in fetched)
        if corp_ids:
            fetched = conn.execute(
                "SELECT owner_corporation_id, COALESCE(SUM(balance), 0) "
                "FROM corp_wallet_balances WHERE owner_corporation_id = ANY(?) "
                "GROUP BY owner_corporation_id",
                ([int(c) for c in corp_ids],),
            ).fetchall()
            rows.extend(("corporation", int(owner_id), float(balance)) for owner_id, balance in fetched)
    return rows


def sum_wallet_balances(char_ids: Optional[list[int]] = None,
                         corp_ids: Optional[list[int]] = None) -> float:
    """Sums character_wallet_balances + corp_wallet_balances (every
    division) for the given owner ids. Both None/empty is 0.0, not
    unfiltered - unlike load_all_assets/load_owned_blueprints above, an
    empty owner list here genuinely means "nobody shares wallet_balance
    with Portfolio yet", not "give me everyone's"."""
    total = 0.0
    with connect() as conn:
        if char_ids:
            placeholders = ",".join("?" * len(char_ids))
            row = conn.execute(
                f"SELECT COALESCE(SUM(balance), 0) FROM character_wallet_balances "
                f"WHERE owner_character_id IN ({placeholders})",
                char_ids,
            ).fetchone()
            total += row[0]
        if corp_ids:
            placeholders = ",".join("?" * len(corp_ids))
            row = conn.execute(
                f"SELECT COALESCE(SUM(balance), 0) FROM corp_wallet_balances "
                f"WHERE owner_corporation_id IN ({placeholders})",
                corp_ids,
            ).fetchone()
            total += row[0]
    return total


def load_owned_blueprints(owner_character_ids: Optional[list[int]] = None,
                           owner_corporation_ids: Optional[list[int]] = None,
                           exclude_hangar: Optional[ExcludedHangar] = None,
                           exclude_location_ids: Optional[list[int]] = None) -> list[tuple]:
    """Returns (type_id, quantity, material_efficiency, time_efficiency, runs)
    across character + corp blueprints, for informational display.

    `owner_character_ids`/`owner_corporation_ids`: see `_owner_id_clause` -
    both None (the default) is unfiltered. `exclude_location_ids`:
    Production's excluded systems (None = all)."""
    loc_clause, loc_params = _exclude_locations_clause(exclude_location_ids)
    with connect() as conn:
        rows = []
        for table in ("character_blueprints", "corp_blueprints"):
            id_clause, id_params = _owner_id_clause(table, owner_character_ids, owner_corporation_ids)
            hangar_clause, hangar_params = _exclude_hangar_blueprint_clause(table, exclude_hangar)
            id_clause += loc_clause + hangar_clause
            id_params = (*id_params, *loc_params, *hangar_params)
            where_clause = f"WHERE {id_clause[5:]}" if id_clause else ""
            rows.extend(conn.execute(
                f"SELECT type_id, quantity, material_efficiency, time_efficiency, runs FROM {table} {where_clause}",
                id_params,
            ).fetchall())
    return rows


def load_assets_grouped(owner_character_ids: Optional[list[int]] = None,
                        owner_corporation_ids: Optional[list[int]] = None) -> list[tuple]:
    """(owner_type, owner_id, location_id, type_id, quantity,
    is_blueprint_copy). Blueprints are excluded the same way as
    load_all_assets. That exclusion needs the owner's blueprint rows: an
    owner sharing assets without blueprints keeps its blueprints here, and
    `is_blueprint_copy` (ESI sets it only on copies) lets the caller keep
    those copies away from their original's market quote. Location is the
    resolved station or structure. Assembled ships stay: valuation still
    counts them. Both owner lists empty returns [] and does not query."""
    if not owner_character_ids and not owner_corporation_ids:
        return []
    rows: list[tuple] = []
    with connect() as conn:
        if owner_character_ids:
            fetched = conn.execute(
                "SELECT owner_character_id, COALESCE(resolved_location_id, location_id), "
                "type_id, quantity, is_blueprint_copy FROM character_assets "
                "WHERE owner_character_id = ANY(?) "
                "AND item_id NOT IN (SELECT item_id FROM character_blueprints)",
                ([int(c) for c in owner_character_ids],),
            ).fetchall()
            rows.extend(
                ("character", int(owner), int(loc) if loc is not None else None, int(type_id), int(qty or 0),
                 bool(copy))
                for owner, loc, type_id, qty, copy in fetched
            )
        if owner_corporation_ids:
            fetched = conn.execute(
                "SELECT owner_corporation_id, COALESCE(resolved_location_id, location_id), "
                "type_id, quantity, is_blueprint_copy FROM corp_assets "
                "WHERE owner_corporation_id = ANY(?) "
                "AND item_id NOT IN (SELECT item_id FROM corp_blueprints)",
                ([int(c) for c in owner_corporation_ids],),
            ).fetchall()
            rows.extend(
                ("corporation", int(owner), int(loc) if loc is not None else None, int(type_id), int(qty or 0),
                 bool(copy))
                for owner, loc, type_id, qty, copy in fetched
            )
    return rows


def load_blueprints_grouped(owner_character_ids: Optional[list[int]] = None,
                            owner_corporation_ids: Optional[list[int]] = None) -> list[tuple]:
    """(owner_type, owner_id, location_id, type_id, quantity, runs). Both
    owner lists empty returns [] and does not query."""
    if not owner_character_ids and not owner_corporation_ids:
        return []
    rows: list[tuple] = []
    with connect() as conn:
        if owner_character_ids:
            fetched = conn.execute(
                "SELECT owner_character_id, COALESCE(resolved_location_id, location_id), "
                "type_id, quantity, runs FROM character_blueprints "
                "WHERE owner_character_id = ANY(?)",
                ([int(c) for c in owner_character_ids],),
            ).fetchall()
            rows.extend(
                ("character", int(owner), int(loc) if loc is not None else None,
                 int(type_id), int(qty or 0), int(runs if runs is not None else 0))
                for owner, loc, type_id, qty, runs in fetched
            )
        if owner_corporation_ids:
            fetched = conn.execute(
                "SELECT owner_corporation_id, COALESCE(resolved_location_id, location_id), "
                "type_id, quantity, runs FROM corp_blueprints "
                "WHERE owner_corporation_id = ANY(?)",
                ([int(c) for c in owner_corporation_ids],),
            ).fetchall()
            rows.extend(
                ("corporation", int(owner), int(loc) if loc is not None else None,
                 int(type_id), int(qty or 0), int(runs if runs is not None else 0))
                for owner, loc, type_id, qty, runs in fetched
            )
    return rows


def load_sell_orders_grouped(owner_character_ids: Optional[list[int]] = None,
                             owner_corporation_ids: Optional[list[int]] = None) -> list[tuple]:
    """Open sell orders as (owner_type, owner_id, location_id, type_id,
    volume_remain). character_sell_orders holds sells only. Both owner
    lists empty returns [] and does not query."""
    if not owner_character_ids and not owner_corporation_ids:
        return []
    with connect() as conn:
        fetched = conn.execute(
            "SELECT owner_character_id, owner_corporation_id, location_id, type_id, volume_remain "
            "FROM character_sell_orders "
            "WHERE (owner_character_id = ANY(?) OR owner_corporation_id = ANY(?)) "
            "AND COALESCE(volume_remain, 0) > 0",
            ([int(c) for c in owner_character_ids or []], [int(c) for c in owner_corporation_ids or []]),
        ).fetchall()
    rows = []
    for char_id, corp_id, loc, type_id, qty in fetched:
        if char_id is not None:
            owner_type, owner_id = "character", int(char_id)
        elif corp_id is not None:
            owner_type, owner_id = "corporation", int(corp_id)
        else:
            continue
        rows.append((
            owner_type, owner_id, int(loc) if loc is not None else None, int(type_id), int(qty or 0),
        ))
    return rows


# --------------------------------------------------------- Asset Manager reads
# docs/ASSET_MANAGER_PLAN.md. Owner lists come from the caller's union of
# shares (esi_data.access.owners_shared_with_any); both empty returns [] and
# does not query, like load_assets_grouped above.

def load_asset_manager_assets(owner_character_ids: Optional[list[int]],
                              owner_corporation_ids: Optional[list[int]]) -> list[dict]:
    """Every stored asset row of the given owners, no flag or assembled
    filter (the Asset Manager shows everything and badges it, D4)."""
    out: list[dict] = []
    if not owner_character_ids and not owner_corporation_ids:
        return out
    cols = ("item_id, type_id, location_id, location_flag, quantity, is_blueprint_copy, owner_name, "
            "resolved_location_id, resolved_hangar_flag, is_singleton, assembled_or_fitted, item_name")
    with connect() as conn:
        for table, owner_type, column, ids in (
            ("character_assets", "character", "owner_character_id", owner_character_ids),
            ("corp_assets", "corporation", "owner_corporation_id", owner_corporation_ids),
        ):
            if not ids:
                continue
            for r in conn.execute(
                f"SELECT {column}, {cols} FROM {table} WHERE {column} = ANY(?)",
                ([int(i) for i in ids],),
            ).fetchall():
                out.append({
                    "owner_type": owner_type, "owner_id": int(r[0]), "item_id": int(r[1]),
                    "type_id": int(r[2]) if r[2] is not None else None,
                    "location_id": int(r[3]) if r[3] is not None else None,
                    "location_flag": r[4], "quantity": int(r[5] or 0),
                    "is_blueprint_copy": bool(r[6]), "owner_name": r[7],
                    "resolved_location_id": int(r[8]) if r[8] is not None else None,
                    "resolved_hangar_flag": r[9], "is_singleton": bool(r[10]),
                    "assembled_or_fitted": bool(r[11]), "item_name": r[12],
                })
    return out


def load_asset_manager_blueprints(owner_character_ids: Optional[list[int]],
                                  owner_corporation_ids: Optional[list[int]]) -> dict[tuple, tuple]:
    """(owner_type, owner_id, item_id) -> (material_efficiency,
    time_efficiency, runs, quantity) for the given owners' blueprints.
    runs -1 is a BPO (ESI)."""
    out: dict[tuple, tuple] = {}
    if not owner_character_ids and not owner_corporation_ids:
        return out
    with connect() as conn:
        for table, owner_type, column, ids in (
            ("character_blueprints", "character", "owner_character_id", owner_character_ids),
            ("corp_blueprints", "corporation", "owner_corporation_id", owner_corporation_ids),
        ):
            if not ids:
                continue
            for owner, item_id, me, te, runs, qty in conn.execute(
                f"SELECT {column}, item_id, material_efficiency, time_efficiency, runs, quantity "
                f"FROM {table} WHERE {column} = ANY(?)",
                ([int(i) for i in ids],),
            ).fetchall():
                out[(owner_type, int(owner), int(item_id))] = (me, te, runs, qty)
    return out


def load_asset_manager_job_outputs(owner_character_ids: Optional[list[int]],
                                   owner_corporation_ids: Optional[list[int]]) -> list[dict]:
    """Outstanding Manufacturing (1) and Reaction (11) jobs with their output
    quantity (runs x SDE product quantity per run). Same outstanding status
    set as esi_incoming_industry_qty (active, paused, ready). Other
    activities produce blueprints or research, not items, and are left out."""
    out: list[dict] = []
    if not owner_character_ids and not owner_corporation_ids:
        return out
    with connect() as conn:
        for table, owner_type, column, ids in (
            ("character_industry_jobs", "character", "owner_character_id", owner_character_ids),
            ("corp_industry_jobs", "corporation", "owner_corporation_id", owner_corporation_ids),
        ):
            if not ids:
                continue
            for owner, job_id, activity_id, product_type_id, runs, product_qty, loc, status, end_date in conn.execute(
                f"SELECT j.{column}, j.job_id, j.activity_id, j.product_type_id, j.runs, p.quantity, "
                f"j.output_location_id, j.status, j.end_date "
                f"FROM {table} j JOIN sde_blueprint_products p "
                f"  ON p.blueprint_type_id = j.blueprint_type_id AND p.activity_id = j.activity_id "
                f" AND p.product_type_id = j.product_type_id "
                f"WHERE j.{column} = ANY(?) AND j.activity_id IN (1, 11) "
                f"AND j.status IN ('active', 'paused', 'ready')",
                ([int(i) for i in ids],),
            ).fetchall():
                out.append({
                    "owner_type": owner_type, "owner_id": int(owner), "job_id": int(job_id),
                    "activity_id": int(activity_id), "type_id": int(product_type_id),
                    "quantity": float(runs or 0) * float(product_qty or 0),
                    "location_id": int(loc) if loc is not None else None,
                    "status": status, "end_date": end_date,
                })
    return out


def asset_manager_type_info(type_ids: Iterable[int]) -> dict[int, dict]:
    """type_id -> {type_name, group_id, group_name, category_id,
    category_name, volume, packaged_volume} from the SDE cache. Types the
    cache lacks are absent."""
    ids = sorted({int(t) for t in type_ids if t is not None})
    if not ids:
        return {}
    with connect() as conn:
        rows = conn.execute(
            "SELECT t.type_id, t.type_name, t.group_id, g.group_name, g.category_id, c.category_name, "
            "t.volume, pv.packaged_volume "
            "FROM sde_types t LEFT JOIN sde_groups g ON g.group_id = t.group_id "
            "LEFT JOIN sde_categories c ON c.category_id = g.category_id "
            "LEFT JOIN type_packaged_volume pv ON pv.type_id = t.type_id "
            "WHERE t.type_id = ANY(?)",
            (ids,),
        ).fetchall()
    return {
        int(r[0]): {
            "type_name": r[1], "group_id": r[2], "group_name": r[3], "category_id": r[4],
            "category_name": r[5], "volume": r[6], "packaged_volume": r[7],
        }
        for r in rows
    }


def asset_manager_location_details(location_ids: Iterable[int]) -> dict[int, dict]:
    """location_id -> {name, solar_system_id, solar_system_name, security,
    region_id, region_name, status}. Delegates to the central reader; anything
    unknown keeps None fields - never a guess. `status` is the registry's
    lookup status (None for stations and unregistered ids)."""
    from .locations import reader

    ids = sorted({int(i) for i in location_ids if i})
    return {
        i: {
            "name": info.name, "solar_system_id": info.solar_system_id,
            "solar_system_name": info.solar_system_name, "security": info.security,
            "region_id": info.region_id, "region_name": info.region_name,
            "status": info.status,
        }
        for i, info in reader.describe(ids).items()
    }


def list_asset_manager_views() -> list[tuple]:
    """(id, name, query dict, updated_at iso) per saved view, by name."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT id, name, query, updated_at FROM asset_manager_views ORDER BY lower(name)"
        ).fetchall()
    return [(int(r[0]), r[1], r[2], r[3].isoformat() if hasattr(r[3], "isoformat") else r[3]) for r in rows]


def save_asset_manager_view(name: str, query_json: str) -> int:
    """Insert or replace the view called `name`; returns its id."""
    with connect() as conn:
        row = conn.execute(
            "INSERT INTO asset_manager_views (name, query) VALUES (?, ?::jsonb) "
            "ON CONFLICT (tenant_id, name) DO UPDATE SET query = excluded.query, updated_at = now() "
            "RETURNING id",
            (name, query_json),
        ).fetchone()
    return int(row[0])


def delete_asset_manager_view(view_id: int) -> bool:
    with connect() as conn:
        cur = conn.execute("DELETE FROM asset_manager_views WHERE id = ?", (int(view_id),))
        return (cur.rowcount or 0) > 0


def write_asset_history(snapshot_date: date, rows: list[tuple]) -> int:
    """Replaces the day's history with `rows` = (owner_type, owner_id,
    location_id, type_id, quantity). One transaction, so a reader never sees
    half a day."""
    with connect() as conn:
        conn.execute("DELETE FROM asset_manager_history WHERE snapshot_date = ?", (snapshot_date,))
        if rows:
            conn.executemany(
                "INSERT INTO asset_manager_history (snapshot_date, owner_type, owner_id, location_id, "
                "type_id, quantity) VALUES (?,?,?,?,?,?)",
                [(snapshot_date, *row) for row in rows],
            )
    return len(rows)


def prune_asset_history(before: date) -> int:
    with connect() as conn:
        cur = conn.execute("DELETE FROM asset_manager_history WHERE snapshot_date < ?", (before,))
        return cur.rowcount or 0


def latest_asset_history_date() -> Optional[date]:
    """Newest history day, None if none - the scheduler's cheap due check."""
    with connect() as conn:
        row = conn.execute("SELECT MAX(snapshot_date) FROM asset_manager_history").fetchone()
    return row[0] if row and row[0] is not None else None


def asset_history_dates() -> list[date]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT DISTINCT snapshot_date FROM asset_manager_history ORDER BY snapshot_date"
        ).fetchall()
    return [r[0] for r in rows]


def load_asset_history(snapshot_date: date) -> list[tuple]:
    """(owner_type, owner_id, location_id, type_id, quantity) of one day."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT owner_type, owner_id, location_id, type_id, quantity FROM asset_manager_history "
            "WHERE snapshot_date = ?",
            (snapshot_date,),
        ).fetchall()
    return [(r[0], int(r[1]), int(r[2]), int(r[3]), float(r[4])) for r in rows]


def sde_volumes_for_types(type_ids: Iterable[int]) -> list[tuple]:
    """(type_id, sde_volume, category_id, cached_packaged_volume) per type
    in one read. cached_packaged_volume is None when type_packaged_volume
    has no row yet. Types missing from the SDE cache are absent."""
    ids = list({int(t) for t in type_ids})
    if not ids:
        return []
    with connect() as conn:
        rows = conn.execute(
            "SELECT t.type_id, t.volume, g.category_id, p.packaged_volume FROM sde_types t "
            "LEFT JOIN sde_groups g ON g.group_id = t.group_id "
            "LEFT JOIN type_packaged_volume p ON p.type_id = t.type_id "
            "WHERE t.type_id = ANY(?)",
            (ids,),
        ).fetchall()
    return [
        (int(type_id), None if volume is None else float(volume),
         None if category_id is None else int(category_id),
         None if packaged is None else float(packaged))
        for type_id, volume, category_id, packaged in rows
    ]


def sde_categories_for_types(type_ids: Iterable[int]) -> dict[int, str]:
    """type_id -> SDE category name. Types missing from the cache are absent."""
    ids = list({int(t) for t in type_ids})
    if not ids:
        return {}
    with connect() as conn:
        rows = conn.execute(
            "SELECT t.type_id, c.category_name FROM sde_types t "
            "JOIN sde_groups g ON g.group_id = t.group_id "
            "JOIN sde_categories c ON c.category_id = g.category_id "
            "WHERE t.type_id = ANY(?)",
            (ids,),
        ).fetchall()
    return {int(type_id): name for type_id, name in rows}


def get_owned_bpo_best_me_te(blueprint_type_id: int,
                              owner_character_ids: Optional[list[int]] = None,
                              owner_corporation_ids: Optional[list[int]] = None,
                              exclude_location_ids: Optional[list[int]] = None,
                              exclude_hangar: Optional[ExcludedHangar] = None) -> Optional[tuple[int, int]]:
    """Best (highest) ME and TE independently across every owned *Original*
    (runs = -1 in ESI's blueprint model - a BPC's ME/TE was fixed by whoever
    copied it, not your own research, so only BPOs count here) of
    `blueprint_type_id`, across character + corp blueprints. None if you
    don't own this BPO. Used by production/engine.py's _activity_mods to use
    your actual research level for Tech I items instead of the flat "perfect
    research" (ME10/TE20) assumption, when you actually own that BPO.
    Not cached (unlike SDE reads) - this is ESI-synced data that changes on
    every do_sync_esi() run, not static per-patch data.

    `owner_character_ids`/`owner_corporation_ids`: see `_owner_id_clause` -
    both None (the default) is unfiltered."""
    return get_owned_bpo_best_me_te_bulk(
        [blueprint_type_id],
        owner_character_ids=owner_character_ids,
        owner_corporation_ids=owner_corporation_ids,
        exclude_location_ids=exclude_location_ids,
        exclude_hangar=exclude_hangar,
    ).get(blueprint_type_id)


def get_owned_bpo_best_me_te_bulk(blueprint_type_ids: list[int],
                                   owner_character_ids: Optional[list[int]] = None,
                                   owner_corporation_ids: Optional[list[int]] = None,
                                   exclude_location_ids: Optional[list[int]] = None,
                                   exclude_hangar: Optional[ExcludedHangar] = None,
                                   ) -> dict[int, Optional[tuple[int, int]]]:
    """Same filters as get_owned_bpo_best_me_te, one GROUP BY type_id query
    per blueprint table. Missing ids map to None. Empty input is `{}` and
    opens no connection."""
    unique = list(dict.fromkeys(blueprint_type_ids))
    if not unique:
        return {}
    best_me: dict[int, int] = {}
    best_te: dict[int, int] = {}
    loc_clause, loc_params = _exclude_locations_clause(exclude_location_ids)
    with connect() as conn:
        for table in ("character_blueprints", "corp_blueprints"):
            id_clause, id_params = _owner_id_clause(table, owner_character_ids, owner_corporation_ids)
            hangar_clause, hangar_params = _exclude_hangar_blueprint_clause(table, exclude_hangar)
            rows = conn.execute(
                f"SELECT type_id, MAX(material_efficiency), MAX(time_efficiency) FROM {table} "
                f"WHERE type_id = ANY(?) AND runs = -1{id_clause}{loc_clause}{hangar_clause} "
                f"GROUP BY type_id",
                (list(unique), *id_params, *loc_params, *hangar_params),
            ).fetchall()
            for tid, me, te in rows:
                if me is not None:
                    best_me[tid] = me if tid not in best_me else max(best_me[tid], me)
                if te is not None:
                    best_te[tid] = te if tid not in best_te else max(best_te[tid], te)
    out: dict[int, Optional[tuple[int, int]]] = {}
    for tid in unique:
        me = best_me.get(tid)
        te = best_te.get(tid)
        out[tid] = None if me is None or te is None else (me, te)
    return out


def load_reaction_chain_choices() -> dict[int, str]:
    """Per-product buy/wait choices for the reaction capacity solver (D10).
    Missing type_id = buy (the default)."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT type_id, choice FROM reaction_chain_choice").fetchall()
    return {int(r[0]): str(r[1]) for r in rows}


def upsert_reaction_chain_choice(type_id: int, choice: str) -> None:
    """Set a product's chaining choice to ``buy`` or ``wait``."""
    if choice not in ("buy", "wait"):
        raise ValueError(f"choice must be 'buy' or 'wait', got {choice!r}")
    with connect() as conn:
        conn.execute(
            "INSERT INTO reaction_chain_choice (type_id, choice, updated_at) "
            "VALUES (?, ?, now()) "
            "ON CONFLICT(tenant_id, type_id) DO UPDATE SET "
            "choice=excluded.choice, updated_at=excluded.updated_at",
            (int(type_id), choice),
        )


def delete_reaction_chain_choice(type_id: int) -> None:
    """Remove a stored choice (back to the default buy)."""
    with connect() as conn:
        conn.execute(
            "DELETE FROM reaction_chain_choice WHERE type_id = ?",
            (int(type_id),),
        )


def count_owned_formula_originals(
    type_ids: Optional[list[int]] = None,
    owner_character_ids: Optional[list[int]] = None,
    owner_corporation_ids: Optional[list[int]] = None,
    exclude_location_ids: Optional[list[int]] = None,
    exclude_hangar: Optional[ExcludedHangar] = None,
) -> dict[int, int]:
    """Owned Reaction Formula *originals* per blueprint type_id, across
    character_blueprints + corp_blueprints (docs/REACTION_CAPACITY_PLAN.md
    D11). ESI's quantity field: -1 = one original, a positive value = that
    many stacked unresearched originals, -2 = a copy (never counts). Copies
    cannot start a reaction job; only originals can.

    `type_ids` None (or empty) returns every type that has at least one
    original; otherwise only the requested ids (missing ones are omitted,
    not zeroed - callers that need a zero default do `counts.get(id, 0)`).
    Owner filters: see `_owner_id_clause`, both None is unfiltered."""
    counts: dict[int, int] = {}
    id_filter = ""
    id_filter_params: tuple = ()
    if type_ids:
        placeholders = ",".join("?" * len(type_ids))
        id_filter = f" AND type_id IN ({placeholders})"
        id_filter_params = tuple(int(t) for t in type_ids)
    loc_clause, loc_params = _exclude_locations_clause(exclude_location_ids)
    with connect() as conn:
        for table in ("character_blueprints", "corp_blueprints"):
            owner_clause, owner_params = _owner_id_clause(
                table, owner_character_ids, owner_corporation_ids)
            hangar_clause, hangar_params = _exclude_hangar_blueprint_clause(table, exclude_hangar)
            # Parentheses required: AND binds tighter than OR, so without
            # them `quantity = -1 OR quantity > 0 AND type_id IN (...)`
            # would keep every -1 original regardless of the type filter.
            rows = conn.execute(
                f"SELECT type_id, quantity FROM {table} "
                f"WHERE (quantity = -1 OR quantity > 0)"
                f"{id_filter}{owner_clause}{loc_clause}{hangar_clause}",
                (*id_filter_params, *owner_params, *loc_params, *hangar_params),
            ).fetchall()
            for type_id, quantity in rows:
                qty = int(quantity)
                add = 1 if qty == -1 else qty
                tid = int(type_id)
                counts[tid] = counts.get(tid, 0) + add
    return counts


def available_blueprint_copies(type_id: int, location_id: Optional[int],
                                tables: tuple[str, str] = ("character_blueprints", "corp_blueprints"),
                                owner_character_ids: Optional[list[int]] = None,
                                owner_corporation_ids: Optional[list[int]] = None,
                                exclude_location_ids: Optional[list[int]] = None,
                                exclude_hangar: Optional[ExcludedHangar] = None) -> float:
    """Sums the remaining *runs* across owned blueprint copies of `type_id`
    sitting at `location_id` (None = all locations, mirroring esi_stock_at_
    location's own None branch - added for GitHub issue #114's "how many of
    this T2 BPC do I own anywhere" column, which has no single station to
    filter to), filtered on resolved_location_id (see replace_blueprints)
    the same way esi_stock_at_location filters on it. Also excludes
    NON_STOCK_LOCATION_FLAGS (GitHub issue #32) the same way
    esi_stock_at_location does - a BPC sitting in Asset Safety requires its
    own retrieval trip/fee, so it isn't actually usable for invention right
    now even though it shares this location's resolved_location_id.

    Copies are identified by remaining runs > 0, the same sentinel the
    Blueprints tab / get_owned_bpo_best_me_te / has_bpo_at_location already
    use on the BPO side (`runs == -1` = original). ESI's `quantity` field
    is *also* a BPO/BPC sentinel (-1 original / -2 copy, or a positive
    stack of unresearched originals fresh from the market), but requiring
    `quantity == -2` here silently dropped every copy whose quantity was
    anything else - the rest of this module already treats `runs != -1` as
    "this is a copy", and live Invention-tab reports (e.g. Equite II showing
    0% stockpile despite owned T2 BPC copies) matched that gap: T2 BPCs
    Owned / stockpile % went through this function, the Blueprints tab
    (which keys off runs) still listed the copies. A BPO's runs == -1
    sentinel must not be summed either way (it would subtract 1 per original
    from real copy capacity).

    Confirmed real bug (reported by a user, 2026-08-30; confirmed against
    wiki.eveuniversity.org/Invention, not just re-read from this function's
    own prior comment): this used to COUNT(*) - the number of separate BPC
    rows - not sum their runs. EVE's real mechanic is the opposite of what
    that implied: one invention attempt consumes exactly one *run* from a
    T1 BPC, not the whole copy ("Whether the invention job is successful or
    not, this BPC will be returned to you with one fewer run remaining on
    it. If it only has one run remaining, it will be consumed." - EVE
    University). A single 300-run copy supports 300 separate attempts, not
    one - COUNT(*) reported that copy as "1 available" instead of "300",
    understating real invention capacity by up to two orders of magnitude
    for anyone using multi-run T1 copies. COALESCE guards a table with zero
    matching rows, which SUM alone would return NULL for (breaking the `+=`
    accumulation below) rather than the 0 both COUNT(*) and callers here
    always got before.

    Used by production/engine.py's invention_logistics (GitHub issue #14)
    instead of the generic esi_stock_at_location: a T1 blueprint's BPO and
    BPC share the exact same type_id in EVE's data model, so a plain
    esi_stock_at_location call against character_assets/corp_assets (which
    has no is_blueprint_copy filter of its own) would count an owned BPO as
    if it were a usable invention input too - only copies actually are.

    `owner_character_ids`/`owner_corporation_ids`: see `_owner_id_clause` -
    both None (the default) is unfiltered."""
    flag_placeholders = ",".join("?" * len(NON_STOCK_LOCATION_FLAGS))
    loc_clause, loc_params = _exclude_locations_clause(exclude_location_ids)
    with connect() as conn:
        total = 0.0
        for table in tables:
            id_clause, id_params = _owner_id_clause(table, owner_character_ids, owner_corporation_ids)
            hangar_clause, hangar_params = _exclude_hangar_blueprint_clause(table, exclude_hangar)
            id_clause += loc_clause + hangar_clause
            id_params = (*id_params, *loc_params, *hangar_params)
            if location_id is None:
                row = conn.execute(
                    f"SELECT COALESCE(SUM(runs), 0) FROM {table} WHERE type_id = ? AND runs > 0 "
                    f"AND (location_flag IS NULL OR location_flag NOT IN ({flag_placeholders})){id_clause}",
                    (type_id, *NON_STOCK_LOCATION_FLAGS, *id_params),
                ).fetchone()
                total += row[0]
                continue
            row = conn.execute(
                f"SELECT COALESCE(SUM(runs), 0) FROM {table} WHERE type_id = ? AND resolved_location_id = ? "
                f"AND runs > 0 AND (location_flag IS NULL OR location_flag NOT IN ({flag_placeholders})){id_clause}",
                (type_id, location_id, *NON_STOCK_LOCATION_FLAGS, *id_params),
            ).fetchone()
            total += row[0]
    return total


def list_blueprint_copies(type_id: int,
                          owner_character_ids: Optional[list[int]] = None,
                          owner_corporation_ids: Optional[list[int]] = None,
                          exclude_location_ids: Optional[list[int]] = None,
                          exclude_hangar: Optional[ExcludedHangar] = None) -> list[tuple[int, int, int]]:
    """Every usable copy of `type_id` at any location as (material_efficiency,
    runs_per_copy, copy_count) groups: ESI copies (one group per row, count 1)
    plus manual copies (a manual row's `quantity` copies of `runs` runs each).
    Same copy sentinel (runs > 0) and NON_STOCK_LOCATION_FLAGS exclusion as
    available_blueprint_copies, whose run total this matches. Used by the
    "max buildable now" check, where each copy is its own job and so its own
    ME and material rounding."""
    flag_placeholders = ",".join("?" * len(NON_STOCK_LOCATION_FLAGS))
    groups: list[tuple[int, int, int]] = []
    loc_clause, loc_params = _exclude_locations_clause(exclude_location_ids)
    with connect() as conn:
        for table in ("character_blueprints", "corp_blueprints"):
            id_clause, id_params = _owner_id_clause(table, owner_character_ids, owner_corporation_ids)
            hangar_clause, hangar_params = _exclude_hangar_blueprint_clause(table, exclude_hangar)
            id_clause += loc_clause + hangar_clause
            id_params = (*id_params, *loc_params, *hangar_params)
            rows = conn.execute(
                f"SELECT material_efficiency, runs FROM {table} WHERE type_id = ? AND runs > 0 "
                f"AND (location_flag IS NULL OR location_flag NOT IN ({flag_placeholders})){id_clause}",
                (type_id, *NON_STOCK_LOCATION_FLAGS, *id_params),
            ).fetchall()
            groups.extend((int(me or 0), int(runs), 1) for me, runs in rows)
        manual_loc, manual_params = _exclude_locations_clause(exclude_location_ids, "location_id")
        rows = conn.execute(
            "SELECT material_efficiency, runs, quantity FROM manual_owned_blueprints "
            f"WHERE blueprint_type_id = ? AND is_original = ? AND runs > 0 AND quantity > 0{manual_loc}",
            (type_id, False, *manual_params),
        ).fetchall()
        groups.extend((int(me or 0), int(runs), int(qty)) for me, runs, qty in rows)
    return groups


def available_blueprint_copies_by_type(tables: tuple[str, str] = ("character_blueprints", "corp_blueprints"),
                                       owner_character_ids: Optional[list[int]] = None,
                                       owner_corporation_ids: Optional[list[int]] = None,
                                       exclude_location_ids: Optional[list[int]] = None,
                                       exclude_hangar: Optional[ExcludedHangar] = None) -> dict[int, float]:
    """available_blueprint_copies(type, None) for every type with a copy: same
    filters, one query per table instead of one per type and table."""
    flag_placeholders = ",".join("?" * len(NON_STOCK_LOCATION_FLAGS))
    loc_clause, loc_params = _exclude_locations_clause(exclude_location_ids)
    totals: dict[int, float] = {}
    with connect() as conn:
        for table in tables:
            id_clause, id_params = _owner_id_clause(table, owner_character_ids, owner_corporation_ids)
            hangar_clause, hangar_params = _exclude_hangar_blueprint_clause(table, exclude_hangar)
            rows = conn.execute(
                f"SELECT type_id, COALESCE(SUM(runs), 0) FROM {table} WHERE runs > 0 "
                f"AND (location_flag IS NULL OR location_flag NOT IN ({flag_placeholders}))"
                f"{id_clause}{loc_clause}{hangar_clause} GROUP BY type_id",
                (*NON_STOCK_LOCATION_FLAGS, *id_params, *loc_params, *hangar_params),
            ).fetchall()
            for type_id, runs in rows:
                totals[type_id] = totals.get(type_id, 0.0) + runs
    return totals


def has_bpo_at_location(type_id: int, location_id: int,
                         tables: tuple[str, str] = ("character_blueprints", "corp_blueprints"),
                         owner_character_ids: Optional[list[int]] = None,
                         owner_corporation_ids: Optional[list[int]] = None,
                         exclude_hangar: Optional[ExcludedHangar] = None) -> bool:
    """Whether an original BPO (runs == -1, see get_owned_bpo_best_me_te's
    own use of this same sentinel) of `type_id` sits at `location_id` -
    GitHub issue #114: the new T1 BPC Invention Needs table's "BPO on site"
    column, so a player can see at a glance whether a missing T1 BPC copy
    can just be re-printed from a BPO already on site, or needs to be
    imported/bought instead. Same NON_STOCK_LOCATION_FLAGS exclusion as
    available_blueprint_copies - a BPO sitting in Asset Safety isn't usable
    on site either.

    `owner_character_ids`/`owner_corporation_ids`: see `_owner_id_clause` -
    both None (the default) is unfiltered."""
    flag_placeholders = ",".join("?" * len(NON_STOCK_LOCATION_FLAGS))
    with connect() as conn:
        for table in tables:
            id_clause, id_params = _owner_id_clause(table, owner_character_ids, owner_corporation_ids)
            hangar_clause, hangar_params = _exclude_hangar_blueprint_clause(table, exclude_hangar)
            row = conn.execute(
                f"SELECT 1 FROM {table} WHERE type_id = ? AND resolved_location_id = ? AND runs = -1 "
                f"AND (location_flag IS NULL OR location_flag NOT IN ({flag_placeholders})){id_clause}{hangar_clause} "
                f"LIMIT 1",
                (type_id, location_id, *NON_STOCK_LOCATION_FLAGS, *id_params, *hangar_params),
            ).fetchone()
            if row is not None:
                return True
    return False


# ---------------------------------------------------------------------- reads
def read_table(table: str) -> pd.DataFrame:
    with connect() as conn:
        cur = conn.execute(f"SELECT * FROM {table}")
        columns = [d[0] for d in cur.description]
        return pd.DataFrame(cur.fetchall(), columns=columns)


def read_latest_new_candidates() -> pd.DataFrame:
    """Same shape as read_table("new_candidates"), limited to the newest
    run_ts. Every run appends its rows and nothing prunes them, so the whole
    table grows without bound while every reader only wants the latest run
    (served by idx_new_candidates_tenant_run)."""
    with connect() as conn:
        cur = conn.execute(
            "SELECT * FROM new_candidates "
            "WHERE run_ts = (SELECT max(run_ts) FROM new_candidates)"
        )
        columns = [d[0] for d in cur.description]
        return pd.DataFrame(cur.fetchall(), columns=columns)


def read_goonmetrics_history_for_types(type_ids: list[int], *,
                                        region_ids: Optional[list[int]] = None,
                                        after_date: Optional[str] = None) -> pd.DataFrame:
    """Same shape as read_table("goonmetrics_history") but filtered to just
    `type_ids` - confirmed real gap: do_shortlist_trends (called on every
    Shortlist page load, see its own docstring) used to pull the *entire*
    table (every candidate/focused-candidate type_id ever price-checked, not
    just the shortlist's own items) just to immediately discard every row
    outside compute_margin_trends' own `volumes` filter.

    `region_ids` and `after_date` (ISO date, rows with date > it, compared
    as text) narrow it further - every stored day of every region was still
    ~330k rows / ~1-2 s for a 3,700-item shortlist (2026-10-03), when the
    trend only uses two regions and the last 30 days."""
    if not type_ids:
        return pd.DataFrame()
    placeholders = ",".join("?" * len(type_ids))
    sql = f"SELECT * FROM goonmetrics_history WHERE type_id IN ({placeholders})"
    params: list = list(type_ids)
    if region_ids:
        sql += f" AND region_id IN ({','.join('?' * len(region_ids))})"
        params.extend(region_ids)
    if after_date is not None:
        sql += " AND date > ?"
        params.append(after_date)
    with connect() as conn:
        cur = conn.execute(sql, params)
        columns = [d[0] for d in cur.description]
        return pd.DataFrame(cur.fetchall(), columns=columns)


def read_goonmetrics_history(region_id: int, type_id: int) -> list[dict]:
    """One item's history in one region, oldest first. Filters on the full
    primary key prefix (region_id, type_id), the table's only index - unlike
    read_goonmetrics_history_for_types, whose `type_id IN (...)` cannot use
    it because type_id is not the leading column."""
    with connect() as conn:
        cur = conn.execute(
            "SELECT date, min_price, max_price, avg_price, movement, num_orders "
            "FROM goonmetrics_history WHERE region_id = ? AND type_id = ? ORDER BY date",
            (region_id, type_id),
        )
        columns = [d[0] for d in cur.description]
        return [dict(zip(columns, row)) for row in cur.fetchall()]


def read_goonmetrics_avg_prices_since(region_id: int, type_ids: list[int], since_date: str) -> dict[int, list[tuple[str, float]]]:
    """(date, avg_price) points for many items in one region, oldest first,
    only rows with date >= `since_date` (ISO YYYY-MM-DD, compared as text).
    One query for the whole id list; items with no rows are absent."""
    if not type_ids:
        return {}
    placeholders = ",".join("?" * len(type_ids))
    out: dict[int, list[tuple[str, float]]] = {}
    with connect() as conn:
        cur = conn.execute(
            f"SELECT type_id, date, avg_price FROM goonmetrics_history "
            f"WHERE region_id = ? AND type_id IN ({placeholders}) AND date >= ? ORDER BY type_id, date",
            (region_id, *type_ids, since_date),
        )
        for type_id, day, avg_price in cur.fetchall():
            out.setdefault(int(type_id), []).append((day, float(avg_price)))
    return out


def goonmetrics_history_type_ids_for_tenant() -> list[int]:
    """type_ids in goonmetrics_history (a global, shared-across-every-tenant
    cache - see this file's own module docstring) that are ALSO in this
    tenant's own shortlist or candidate_universe (T3-03, business-logic
    audit follow-up, 2026-09-26). The price DATA itself is legitimately
    shared/public (same real market history for every tenant, same
    reasoning as global_structure_names), but the previous "every type_id
    anyone has ever cached" listing leaked something tenant-private: which
    items another tenant is actively researching, via the Price History
    page's own item picker (api/routers/trading.py's GET /history/type-ids).
    Scoping the *listing* to this tenant's own known items of interest
    closes that without touching the shared cache's own architecture -
    still one shared fetch/cache per item, across every tenant; a specific
    already-known type_id's own history (GET /history/{type_id}) stays
    reachable regardless, same as querying Goonmetrics directly would be."""
    with connect() as conn:
        rows = conn.execute(
            # One index probe per item of this tenant (idx_goonmetrics_
            # history_type) instead of a DISTINCT over the whole shared table.
            "SELECT t.type_id FROM (SELECT item_id AS type_id FROM shortlist "
            "UNION SELECT type_id FROM candidate_universe) t "
            "WHERE EXISTS (SELECT 1 FROM goonmetrics_history gh WHERE gh.type_id = t.type_id)"
        ).fetchall()
    return [r[0] for r in rows]


def latest_snapshot() -> pd.DataFrame:
    with connect() as conn:
        run_ts = conn.execute("SELECT MAX(run_ts) FROM shortlist_snapshot").fetchone()[0]
        if not run_ts:
            return pd.DataFrame()
        cur = conn.execute("SELECT * FROM shortlist_snapshot WHERE run_ts = ?", (run_ts,))
        columns = [d[0] for d in cur.description]
        return pd.DataFrame(cur.fetchall(), columns=columns)


PRUNE_CHUNK_ROWS = 20_000


def prune_shortlist_snapshot(before_run_ts: str, chunk_rows: int = PRUNE_CHUNK_ROWS) -> int:
    """Deletes the current tenant's shortlist_snapshot rows with
    `run_ts < before_run_ts` (ISO text, same format as the column), but
    never the newest run - the pages read only that one. Deletes in chunks,
    one transaction each, so the first run on a large table does not hold
    locks for minutes. Returns the rows deleted."""
    total = 0
    while True:
        with connect() as conn:
            cur = conn.execute(
                "DELETE FROM shortlist_snapshot WHERE ctid IN ("
                "SELECT ctid FROM shortlist_snapshot WHERE run_ts < ? "
                "AND run_ts < (SELECT MAX(run_ts) FROM shortlist_snapshot) LIMIT ?)",
                (before_run_ts, chunk_rows),
            )
            deleted = cur.rowcount
        total += deleted
        if deleted < chunk_rows:
            return total


def prune_goonmetrics_history(before_date: str, chunk_rows: int = PRUNE_CHUNK_ROWS) -> int:
    """Global table (no tenant_id): deletes rows with `date < before_date`
    (ISO YYYY-MM-DD text, the format the Goonmetrics client stores), in
    chunks. Needs an ambient tenant only for the connection."""
    total = 0
    while True:
        with connect() as conn:
            cur = conn.execute(
                "DELETE FROM goonmetrics_history WHERE ctid IN ("
                "SELECT ctid FROM goonmetrics_history WHERE date < ? LIMIT ?)",
                (before_date, chunk_rows),
            )
            deleted = cur.rowcount
        total += deleted
        if deleted < chunk_rows:
            return total


# --------------------------------------------------- Ore & Minerals: Ore Shortlist
# GitHub issue #91. Same two-table shape as the writes-section shortlist/
# shortlist_snapshot functions above (composite-PK live list + no-PK append
# snapshot). Deliberately raw tuples in/out, not eve_trader.refining.models
# dataclasses - storage.py never imports a submodule's own models (see
# get_owned_bpo_best_me_te and friends for the same "doctrine.models gets
# built by doctrine/engine.py, not here" precedent) - refining/candidate_
# discovery.py and refining/actions.py do that wrapping.
def upsert_ore_shortlist(rows: Iterable[tuple[int, str, str, bool, bool]]) -> None:
    """rows: (item_id, item, family, is_ice, active)."""
    with connect() as conn:
        conn.executemany(
            "INSERT INTO ore_shortlist (item_id, item, family, is_ice, active) VALUES (?,?,?,?,?) "
            "ON CONFLICT(tenant_id, item_id) DO UPDATE SET item=excluded.item, family=excluded.family, "
            "is_ice=excluded.is_ice, active=excluded.active",
            [(item_id, item, family, bool(is_ice), bool(active)) for item_id, item, family, is_ice, active in rows],
        )


def load_ore_shortlist() -> list[tuple[int, str, str, bool, bool]]:
    """Returns (item_id, item, family, is_ice, active) rows."""
    with connect() as conn:
        return conn.execute("SELECT item_id, item, family, is_ice, active FROM ore_shortlist").fetchall()


def deactivate_ore_shortlist_items(item_ids: Iterable[int]) -> None:
    item_ids = list(item_ids)
    if not item_ids:
        return
    with connect() as conn:
        conn.executemany("UPDATE ore_shortlist SET active = false WHERE item_id = ?", [(i,) for i in item_ids])


def activate_ore_shortlist_items(item_ids: Iterable[int]) -> None:
    """Reactivation counterpart to deactivate_ore_shortlist_items above -
    same reasoning as Trading's own activate_shortlist_items (GitHub issue
    #35): without this, an item deactivated once stayed inactive forever
    even if its economics later recovered, since evaluate_ore_item's
    _decision short-circuits to "Inactive" whenever active=False."""
    item_ids = list(item_ids)
    if not item_ids:
        return
    with connect() as conn:
        conn.executemany("UPDATE ore_shortlist SET active = true WHERE item_id = ?", [(i,) for i in item_ids])


def save_ore_shortlist_snapshot(rows: list[tuple], run_ts: str) -> None:
    """rows: (item_id, item, family, is_ice, active, volume_m3, landed_cost,
    yield_pct, mineral_value, refining_tax, net_sell, sell_listed_qty,
    profit_per_unit, margin, profit_per_m3, decision, hub_region_id,
    breakeven_buy_price) - see refining/models.py's OreShortlistRow for field
    meanings."""
    with connect() as conn:
        conn.executemany(
            "INSERT INTO ore_shortlist_snapshot (run_ts, item_id, item, family, is_ice, active, volume_m3, "
            "landed_cost, yield_pct, mineral_value, refining_tax, net_sell, sell_listed_qty, profit_per_unit, "
            "margin, profit_per_m3, decision, hub_region_id, breakeven_buy_price) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            # rows without the trailing optional columns (older callers) store NULL.
            [(run_ts, *row, *([None] * (18 - len(row)))) for row in rows],
        )


def latest_ore_snapshot() -> pd.DataFrame:
    """Same pattern as latest_snapshot() (Trading's own shortlist_snapshot read) -
    the most recent run_ts's rows only, as a DataFrame the router converts via
    schemas.records()."""
    with connect() as conn:
        run_ts = conn.execute("SELECT MAX(run_ts) FROM ore_shortlist_snapshot").fetchone()[0]
        if not run_ts:
            return pd.DataFrame()
        cur = conn.execute("SELECT * FROM ore_shortlist_snapshot WHERE run_ts = ?", (run_ts,))
        columns = [d[0] for d in cur.description]
        return pd.DataFrame(cur.fetchall(), columns=columns)


def load_ore_ice_candidate_types() -> list[tuple[int, str, float, str]]:
    """Returns (type_id, type_name, volume, group_name) for every published
    compressed ore/ice type - GitHub issue #91's fixed, SDE-derived candidate
    universe (real SDE group taxonomy, not a per-type-name heuristic - see
    CLAUDE.md's "Real SDE data drives classification" section). category_id
    25 is Ore (mirrors refining.constants.ORE_ICE_CATEGORY_ID as a bare
    literal here - storage.py doesn't import a submodule's own constants,
    same reasoning as the models note above).

    Filters on t.type_name LIKE 'Compressed%', not group_name - confirmed
    live against a real Fuzzwork-fetched SDE (2026-08-23) that a compressed
    ore/ice type shares its *raw* ore's own group ("Compressed Veldspar"
    lives in group "Veldspar", right alongside raw "Veldspar" itself, same
    for every other family and for "Ice"/"Compressed Blue Ice") - there is
    no dedicated "Compressed <Family>" group in the real data. An earlier
    version of this query filtered on group_name LIKE 'Compressed%'
    instead, based on an assumption that couldn't be live-verified at the
    time (network egress blocked) - it matched essentially nothing in
    production (only the unrelated "Ancient Compressed Ice" group), so
    every "Refresh SDE" run silently produced an empty Ore Shortlist
    candidate universe."""
    with connect() as conn:
        return conn.execute(
            "SELECT t.type_id, t.type_name, t.volume, g.group_name FROM sde_types t "
            "JOIN sde_groups g ON g.group_id = t.group_id "
            "WHERE g.category_id = 25 AND t.type_name LIKE 'Compressed%' AND t.published = 1"
        ).fetchall()


# ---------------------------------------- Ore & Minerals: Mineral Shopping List
# GitHub issue #93. Same simple composite-PK key-value shape as stock_targets
# (docs/refining_schema.sql) - raw tuples in/out, not eve_trader.refining.models
# dataclasses, for the same reason spelled out above the Ore Shortlist section.
def replace_mineral_requirements(rows: Iterable[tuple[int, str, float]]) -> None:
    """rows: (mineral_type_id, mineral_name, required_qty). Replace-all, not
    upsert-only: the Mineral Shopping List's editor always submits the whole
    list (and #94's "Aus Production laden" overwrites it wholesale), so a
    mineral removed in the editor has to actually disappear here - an
    upsert-only write would silently keep it, and the optimizer would keep
    solving for a requirement the user already deleted. The DELETE is
    tenant-scoped by RLS like every other statement on this connection, so it
    can only ever clear this tenant's own rows."""
    rows = [(int(type_id), name, float(qty)) for type_id, name, qty in rows]
    with connect() as conn:
        conn.execute("DELETE FROM mineral_requirements")
        if rows:
            conn.executemany(
                "INSERT INTO mineral_requirements (mineral_type_id, mineral_name, required_qty) VALUES (?,?,?)",
                rows,
            )


def load_mineral_requirements() -> list[tuple[int, str, float]]:
    """Returns (mineral_type_id, mineral_name, required_qty) rows, name-ordered
    so the editor and the optimizer's output always list minerals the same way."""
    with connect() as conn:
        return conn.execute(
            "SELECT mineral_type_id, mineral_name, required_qty FROM mineral_requirements ORDER BY mineral_name"
        ).fetchall()


# --------------------------------------------------- Module Reprocessing Import
# Same two-table shortlist/snapshot shape as the Ore Shortlist above
# (docs/module_reprocessing_schema.sql mirrors docs/refining_schema.sql's own
# ore_shortlist/ore_shortlist_snapshot), but the candidate universe itself
# (module_reprocessing_candidate_types below) is large - unlike
# load_ore_ice_candidate_types, this is a Discover-time query, not something
# every row of gets auto-added to the shortlist (see module_reprocessing/
# candidate_discovery.py).
def upsert_module_reprocessing_shortlist(rows: Iterable[tuple[int, str]]) -> None:
    """rows: (item_id, item). Called on every Refresh Shortlist run (see
    module_reprocessing/actions.py's do_refresh_shortlist) with whatever
    candidate_discovery.discover_candidates just found - a re-discovered
    type_id refreshes its name but leaves `active` untouched (ON CONFLICT
    only sets the column actually passed in; a brand-new row still gets the
    table's own DEFAULT true) - same "don't silently reactivate a
    deliberately-deactivated row" reasoning as station_trading's own
    upsert_station_trading_shortlist. Without this, a user's manual
    Deactivate would be wiped out by the very next auto-discovery pass."""
    with connect() as conn:
        conn.executemany(
            "INSERT INTO module_reprocessing_shortlist (item_id, item) VALUES (?,?) "
            "ON CONFLICT(tenant_id, item_id) DO UPDATE SET item=excluded.item",
            [(item_id, item) for item_id, item in rows],
        )


def load_module_reprocessing_shortlist() -> list[tuple[int, str, bool]]:
    """Returns (item_id, item, active) rows."""
    with connect() as conn:
        return conn.execute("SELECT item_id, item, active FROM module_reprocessing_shortlist").fetchall()


def deactivate_module_reprocessing_shortlist_items(item_ids: Iterable[int]) -> None:
    item_ids = list(item_ids)
    if not item_ids:
        return
    with connect() as conn:
        conn.executemany(
            "UPDATE module_reprocessing_shortlist SET active = false WHERE item_id = ?", [(i,) for i in item_ids]
        )


def activate_module_reprocessing_shortlist_items(item_ids: Iterable[int]) -> None:
    """Reactivation counterpart - same reasoning as activate_ore_shortlist_items:
    without this, an item deactivated once would stay inactive forever even
    if its economics later recovered."""
    item_ids = list(item_ids)
    if not item_ids:
        return
    with connect() as conn:
        conn.executemany(
            "UPDATE module_reprocessing_shortlist SET active = true WHERE item_id = ?", [(i,) for i in item_ids]
        )


def save_module_reprocessing_shortlist_snapshot(rows: list[tuple], run_ts: str) -> None:
    """rows: (item_id, item, active, volume_m3, landed_cost, yield_pct,
    mineral_value, refining_tax, net_sell, sell_listed_qty, profit_per_unit,
    margin, profit_per_m3, decision, breakeven_buy_price) - see
    module_reprocessing/models.py's ModuleShortlistRow for field meanings."""
    with connect() as conn:
        conn.executemany(
            "INSERT INTO module_reprocessing_shortlist_snapshot (run_ts, item_id, item, active, volume_m3, "
            "landed_cost, yield_pct, mineral_value, refining_tax, net_sell, sell_listed_qty, profit_per_unit, "
            "margin, profit_per_m3, decision, breakeven_buy_price) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            # rows without the trailing optional column (older callers) store NULL.
            [(run_ts, *row, *([None] * (15 - len(row)))) for row in rows],
        )


def latest_module_reprocessing_snapshot() -> pd.DataFrame:
    """Same pattern as latest_ore_snapshot() - the most recent run_ts's rows
    only, as a DataFrame the router converts via schemas.records()."""
    with connect() as conn:
        run_ts = conn.execute("SELECT MAX(run_ts) FROM module_reprocessing_shortlist_snapshot").fetchone()[0]
        if not run_ts:
            return pd.DataFrame()
        cur = conn.execute("SELECT * FROM module_reprocessing_shortlist_snapshot WHERE run_ts = ?", (run_ts,))
        columns = [d[0] for d in cur.description]
        return pd.DataFrame(cur.fetchall(), columns=columns)


def module_reprocessing_candidate_types(type_ids: Optional[list[int]] = None) -> list[tuple[int, str, float]]:
    """Returns (type_id, type_name, volume) for every published T1/Meta
    module or drone - the Module Reprocessing Import tool's candidate
    universe (category_id 7 "Module" or 18 "Drone", see production/
    constants.py's MODULE_CATEGORY_ID/DRONE_CATEGORY_ID).

    Excludes, all via real SDE fields rather than name heuristics (see
    CLAUDE.md's "Real SDE data drives classification"):
      - Tech II (meta_group_id 2), Storyline (3), Faction (4), Officer (5),
        Deadspace (6) - confirmed with the user: these are almost always
        worth more sold than scrapped, out of scope for this tool. A NULL
        meta_group_id (plain Tech I) passes through, same as production/
        engine.py's classify_activity treats an unmatched meta_group_id as
        Tech I.
      - Rigs - real category_id 7 covers both regular modules and rigs (see
        eve_trader/candidate_discovery.py's own MODULE_CATEGORY_ID comment),
        distinguished via sde_type_slots.slot = 'rig' (populated from
        dgmTypeEffects.csv's rig-activation effect, see production/sde.py's
        refresh_sde) - confirmed with the user during planning to exclude
        rigs from this tool's scope entirely.

    `type_ids`, when given, narrows the scan to just those ids (used by
    module_reprocessing/candidate_discovery.py's arbitrary-type paste/lookup
    paths, if any are ever added) - the default (None) is the full-universe
    Discover scan."""
    query = (
        "SELECT t.type_id, t.type_name, t.volume FROM sde_types t "
        "JOIN sde_groups g ON g.group_id = t.group_id "
        "LEFT JOIN sde_type_slots s ON s.type_id = t.type_id "
        "WHERE g.category_id IN (7, 18) AND t.published = 1 "
        "AND (t.meta_group_id IS NULL OR t.meta_group_id NOT IN (2, 3, 4, 5, 6)) "
        "AND (s.slot IS NULL OR s.slot != 'rig')"
    )
    params: tuple = ()
    if type_ids is not None:
        if not type_ids:
            return []
        query += " AND t.type_id = ANY(?)"
        params = (list(type_ids),)
    with connect() as conn:
        return conn.execute(query, params).fetchall()


# ------------------------------- Module Reprocessing: Mineral Shopping List
# Same replace-all key-value shape as Ore & Minerals' own mineral_requirements
# above (replace_mineral_requirements - see its docstring for why replace-all,
# not upsert), but a separate table (module_reprocessing_mineral_requirements,
# docs/module_reprocessing_schema.sql): the two tools' shopping lists are
# independent, and saving one must never overwrite the other.
def replace_module_shopping_requirements(rows: Iterable[tuple[int, str, float]]) -> None:
    """rows: (mineral_type_id, mineral_name, required_qty). Replace-all - a
    mineral removed in the editor has to actually disappear here. The DELETE
    is tenant-scoped by RLS like every other statement on this connection."""
    rows = [(int(type_id), name, float(qty)) for type_id, name, qty in rows]
    with connect() as conn:
        conn.execute("DELETE FROM module_reprocessing_mineral_requirements")
        if rows:
            conn.executemany(
                "INSERT INTO module_reprocessing_mineral_requirements (mineral_type_id, mineral_name, required_qty) "
                "VALUES (?,?,?)",
                rows,
            )


def load_module_shopping_requirements() -> list[tuple[int, str, float]]:
    """Returns (mineral_type_id, mineral_name, required_qty) rows, name-ordered."""
    with connect() as conn:
        return conn.execute(
            "SELECT mineral_type_id, mineral_name, required_qty FROM module_reprocessing_mineral_requirements "
            "ORDER BY mineral_name"
        ).fetchall()


# ----------------------------------------------- Station Trading: candidate shortlist
def upsert_station_trading_shortlist(rows: Iterable[tuple[int, float, float, str]]) -> None:
    """rows: (type_id, spread_pct, avg_daily_volume, discovered_at) - a
    re-discovered type_id refreshes its spread/volume/discovered_at but
    leaves `active` untouched (ON CONFLICT only sets the columns actually
    passed in), same "don't silently reactivate a deliberately-deactivated
    row" reasoning as ore_shortlist's own upsert."""
    rows = [(int(type_id), float(spread_pct), float(avg_daily_volume), discovered_at)
            for type_id, spread_pct, avg_daily_volume, discovered_at in rows]
    with connect() as conn:
        conn.executemany(
            "INSERT INTO station_trading_shortlist (type_id, spread_pct, avg_daily_volume, discovered_at) "
            "VALUES (?,?,?,?) "
            "ON CONFLICT(tenant_id, type_id) DO UPDATE SET spread_pct=excluded.spread_pct, "
            "avg_daily_volume=excluded.avg_daily_volume, discovered_at=excluded.discovered_at",
            rows,
        )


def load_station_trading_shortlist() -> list[tuple[int, float, float, str, bool]]:
    """Returns (type_id, spread_pct, avg_daily_volume, discovered_at, active) rows."""
    with connect() as conn:
        return conn.execute(
            "SELECT type_id, spread_pct, avg_daily_volume, discovered_at, active FROM station_trading_shortlist"
        ).fetchall()


def deactivate_station_trading_shortlist_items(type_ids: Iterable[int]) -> None:
    type_ids = list(type_ids)
    if not type_ids:
        return
    with connect() as conn:
        conn.executemany("UPDATE station_trading_shortlist SET active = false WHERE type_id = ?",
                          [(i,) for i in type_ids])


def activate_station_trading_shortlist_items(type_ids: Iterable[int]) -> None:
    """Reactivation counterpart to deactivate_station_trading_shortlist_items
    above - same reasoning as ore_shortlist's own activate/deactivate pair:
    without this, an item deactivated once stays inactive forever even after
    a later Refresh Shortlist re-discovers it (upsert deliberately never
    touches `active` - see that function's own docstring)."""
    type_ids = list(type_ids)
    if not type_ids:
        return
    with connect() as conn:
        conn.executemany("UPDATE station_trading_shortlist SET active = true WHERE type_id = ?",
                          [(i,) for i in type_ids])


# ------------------------------------------------------------- Production: SDE reads
def resolve_type_names_exact(names: Iterable[str]) -> dict[str, tuple[int, str, Optional[int]]]:
    """Published types whose name matches one of `names` exactly, case-
    insensitively, in one query. Key is the lowercased stripped input.
    Value is (type_id, type_name, category_id). category_id comes from
    sde_groups and is None when the type has no group row. Blank names are
    skipped. Two published types that share a case-insensitive name resolve
    to the lower type_id."""
    keys: list[str] = []
    seen: set[str] = set()
    for raw in names:
        key = raw.strip().lower()
        if not key or key in seen:
            continue
        seen.add(key)
        keys.append(key)
    if not keys:
        return {}
    with connect() as conn:
        rows = conn.execute(
            "SELECT DISTINCT ON (LOWER(t.type_name)) "
            "LOWER(t.type_name), t.type_id, t.type_name, g.category_id "
            "FROM sde_types t "
            "LEFT JOIN sde_groups g ON g.group_id = t.group_id "
            "WHERE t.published = 1 AND LOWER(t.type_name) = ANY(?) "
            "ORDER BY LOWER(t.type_name), t.type_id",
            (keys,),
        ).fetchall()
    return {row[0]: (row[1], row[2], row[3]) for row in rows}


def suggest_type_names(names: Iterable[str]) -> dict[str, Optional[tuple[int, str]]]:
    """One search_sde_types(name, limit=1) per distinct non-blank name.
    Key is the lowercased stripped input. Value is that top type-ahead hit,
    or None when nothing matches. Callers pass the names
    resolve_type_names_exact did not return."""
    out: dict[str, Optional[tuple[int, str]]] = {}
    for raw in names:
        key = raw.strip().lower()
        if not key or key in out:
            continue
        matches = search_sde_types(raw, limit=1)
        out[key] = matches[0] if matches else None
    return out


def search_sde_types(query: str, limit: int = 20) -> list[tuple[int, str]]:
    """Type-ahead lookup for the Stock Targets editor. An exact (case-insensitive)
    match always sorts first, regardless of `limit` - otherwise e.g. "Vexor"
    could get pushed out of a small limit by the many longer names ("Guardian-
    Vexor", ...) that also contain it as a substring and sort earlier."""
    query = query.strip()
    with connect() as conn:
        rows = conn.execute(
            "SELECT type_id, type_name FROM sde_types "
            "WHERE published = 1 AND type_name ILIKE ? "
            "ORDER BY (LOWER(type_name) <> LOWER(?)), type_name LIMIT ?",
            (f"%{query}%", query, limit),
        ).fetchall()
    return rows


@lru_cache(maxsize=None)
def unrefined_type_ids() -> dict[str, int]:
    """Published SDE types whose name starts with "Unrefined ", keyed by
    lowercased stripped name. One query for the whole set - Production's
    alchemy path looks up "Unrefined <product>" for every reaction product
    and must not run a per-product ILIKE scan. ORDER BY type_id DESC so a
    later overwrite keeps the lower id on a name clash (same rule as
    resolve_type_names_exact). Cleared with the other SDE caches on apply."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT type_id, type_name FROM sde_types "
            "WHERE published = 1 AND type_name ILIKE 'Unrefined %' "
            "ORDER BY type_id DESC",
        ).fetchall()
    out: dict[str, int] = {}
    for type_id, type_name in rows:
        out[type_name.strip().lower()] = type_id
    return out


def list_all_sde_types() -> list[tuple[int, str]]:
    """Every published SDE type (type_id, type_name), name-ordered - the
    full candidate list for the item-name autocomplete (static-list-loaded-
    once approach, see frontend's useItemNameOptions), as opposed to
    search_sde_types' per-keystroke LIKE query above, which stays in place
    for server-side exact-match validation (do_add_stock_target and
    friends) and CLI use. ~27k rows, small enough to ship as one JSON
    payload and cache client-side indefinitely."""
    with connect() as conn:
        return conn.execute(
            "SELECT type_id, type_name FROM sde_types WHERE published = 1 ORDER BY type_name"
        ).fetchall()


# Sidecar for get_sde_types_bulk: lru_cache has no setter, so bulk fills
# this dict then calls get_sde_type (which reads it, no second DB trip) to
# keep the decorator cache in sync. replace_sde_data / cache_clear wipe both.
_sde_type_rows: dict[int, Optional[tuple]] = {}


@lru_cache(maxsize=None)
def get_sde_type(type_id: int) -> Optional[tuple]:
    """Returns (type_id, group_id, type_name, volume, published, market_group_id,
    meta_level, meta_group_id). meta_group_id is the real SDE metaGroupID
    (Fuzzwork invMetaTypes.csv - see production/sde.py): 1=Tech I, 2=Tech II,
    3=Storyline, 4=Faction, 5=Officer, 6=Deadspace, etc. - the authoritative
    field for "is this genuinely Tech II" questions (meta_level alone is not,
    see production/engine.py classify_activity's docstring for why). None for
    a type_id with no entry in invMetaTypes.csv (e.g. most Tech I items -
    only meta-variant types get a row at all) or an SDE cached before this
    field was added (Refresh SDE to populate it). Cached: static SDE data,
    called for the same type_ids repeatedly across a recursive BOM traversal
    (production/engine.py) - invalidated on replace_sde_data()
    (do_refresh_sde()). A 9th element, `portion_size` (SDE's invTypes.csv
    `portionSize` - reprocessing's whole-batch rounding unit, e.g.
    Veldspar=100, GitHub issue #90), was appended after the other 8 - existing
    positional readers (`sde_type[0]`..`sde_type[7]`) are unaffected; use
    get_portion_size(type_id) rather than indexing [8] directly."""
    if type_id in _sde_type_rows:
        return _sde_type_rows[type_id]
    with connect() as conn:
        row = conn.execute("SELECT * FROM sde_types WHERE type_id = ?", (type_id,)).fetchone()
    _sde_type_rows[type_id] = row
    return row


_orig_get_sde_type_cache_clear = get_sde_type.cache_clear


def _clear_sde_type_cache() -> None:
    _sde_type_rows.clear()
    _orig_get_sde_type_cache_clear()


get_sde_type.cache_clear = _clear_sde_type_cache  # type: ignore[method-assign]


def get_sde_types_bulk(type_ids: list[int]) -> dict[int, Optional[tuple]]:
    """One `WHERE type_id = ANY(?)` round-trip for every uncached id, then
    warms get_sde_type's lru_cache so later single-id lookups (and
    get_portion_size) don't go behind the cache. Missing SDE ids map to
    None, same as get_sde_type. Empty input is `{}` and opens no connection."""
    unique = list(dict.fromkeys(type_ids))
    if not unique:
        return {}
    missing = [tid for tid in unique if tid not in _sde_type_rows]
    if missing:
        with connect() as conn:
            rows = conn.execute(
                "SELECT * FROM sde_types WHERE type_id = ANY(?)",
                (list(missing),),
            ).fetchall()
        by_id = {row[0]: row for row in rows}
        for tid in missing:
            _sde_type_rows[tid] = by_id.get(tid)
            get_sde_type(tid)  # lru warm; sidecar hit, no extra query
    return {tid: _sde_type_rows[tid] for tid in unique}


def get_portion_size(type_id: int) -> Optional[int]:
    """The SDE's `portionSize` for `type_id` (GitHub issue #90) - reprocessing
    rounds down to whole portions before applying yield% (see refining/
    engine.py's apply_reprocessing_yield), not a continuous approximation.
    None if the type isn't in the SDE cache or predates this field."""
    row = get_sde_type(type_id)
    return row[8] if row else None


# Sidecar for get_type_category - lru_cache has no setter, so bulk warmers
# (prefetch_type_categories / planner_reads) fill this dict and the cached
# function reads it first. Cleared with the lru on replace_sde_data.
_type_category_rows: dict[int, Optional[int]] = {}


@lru_cache(maxsize=None)
def get_type_category(type_id: int) -> Optional[int]:
    """Returns the type's SDE category_id (e.g. 6 = Ship) via its group, or
    None if the type/group isn't in the SDE cache. Cached - see get_sde_type."""
    if type_id in _type_category_rows:
        return _type_category_rows[type_id]
    with connect() as conn:
        row = conn.execute(
            "SELECT g.category_id FROM sde_types t JOIN sde_groups g ON g.group_id = t.group_id "
            "WHERE t.type_id = ?", (type_id,),
        ).fetchone()
    value = row[0] if row else None
    _type_category_rows[type_id] = value
    return value


_orig_get_type_category_cache_clear = get_type_category.cache_clear


def _clear_type_category_cache() -> None:
    _type_category_rows.clear()
    _orig_get_type_category_cache_clear()


get_type_category.cache_clear = _clear_type_category_cache  # type: ignore[method-assign]


def prefetch_type_categories(type_ids: Iterable[int]) -> dict[int, Optional[int]]:
    """One JOIN for every uncached type_id; warms get_type_category via its
    sidecar (lru_cache has no setter). Missing ids map to None. Empty input
    is `{}` and opens no connection."""
    unique = list(dict.fromkeys(int(t) for t in type_ids))
    if not unique:
        return {}
    missing = [tid for tid in unique if tid not in _type_category_rows]
    if missing:
        found: dict[int, Optional[int]] = {tid: None for tid in missing}
        with connect() as conn:
            rows = conn.execute(
                "SELECT t.type_id, g.category_id FROM sde_types t "
                "JOIN sde_groups g ON g.group_id = t.group_id "
                "WHERE t.type_id = ANY(?)",
                (list(missing),),
            ).fetchall()
        for tid, cat in rows:
            found[int(tid)] = int(cat) if cat is not None else None
        _type_category_rows.update(found)
    return {tid: _type_category_rows.get(tid) for tid in unique}


def get_types_names_and_groups_bulk(type_ids: list[int]) -> dict[int, tuple[str, str, int]]:
    """Returns {type_id: (type_name, group_name, category_id)} for every
    type_id found (missing ones are simply absent, not None-valued - unlike
    get_sde_types_bulk). One round-trip for however many ids the caller has,
    same reasoning as get_sde_types_bulk. Empty input is `{}`, no connection
    opened. Used by refining/candidate_discovery.py's ore_ice_families_for_
    types - unlike load_ore_ice_candidate_types (a fixed, one-shot bulk scan
    for the Ore Shortlist candidate universe), this resolves arbitrary
    type_ids for the Reprocessing tab's paste-import (any item, not just the
    pre-scanned compressed-ore/ice ones)."""
    unique = list(dict.fromkeys(type_ids))
    if not unique:
        return {}
    with connect() as conn:
        rows = conn.execute(
            "SELECT t.type_id, t.type_name, g.group_name, g.category_id FROM sde_types t "
            "JOIN sde_groups g ON g.group_id = t.group_id WHERE t.type_id = ANY(?)",
            (unique,),
        ).fetchall()
    return {row[0]: (row[1], row[2], row[3]) for row in rows}


@lru_cache(maxsize=None)
def get_type_slot(type_id: int) -> Optional[str]:
    """Returns the type's fitting slot ("low"|"med"|"high"|"rig"|"subsystem"|
    "service"), derived from dgmTypeEffects.csv's slot-defining dogma
    effects (see production/sde.py's refresh_sde) - None if the type has no
    slot effect at all (not fittable - ammo, drones, ships, ...). Used by
    doctrine/parser.py's SDE-verification step, not by anything Trading/
    Production-side. Cached - see get_sde_type."""
    with connect() as conn:
        row = conn.execute("SELECT slot FROM sde_type_slots WHERE type_id = ?", (type_id,)).fetchone()
    return row[0] if row else None


@functools.lru_cache(maxsize=1)
def _sde_equivalence_class_map() -> dict[int, int]:
    with connect() as conn:
        rows = conn.execute("SELECT type_id, class_id FROM sde_type_equivalents").fetchall()
    return {int(t): int(c) for t, c in rows}


def get_sde_equivalence_class_map() -> dict[int, int]:
    """{type_id: class_id} of the SDE's functionally identical variants
    (eve_trader/sde_equivalence.py) - ~1.2k rows, read once and cached until
    the next SDE apply. A copy, so callers may modify it. Doctrine applies
    the tenant's own edits on top (doctrine/equivalents.py)."""
    return dict(_sde_equivalence_class_map())


def list_doctrine_equivalent_overrides() -> list[tuple[int, Optional[int], bool]]:
    """(type_id, anchor_type_id, excluded) - the tenant's Equivalents-tab
    edits (doctrine/equivalents.py), keyed by item so they survive an SDE
    update."""
    with connect() as conn:
        return [(int(t), (int(a) if a is not None else None), bool(x)) for t, a, x in conn.execute(
            "SELECT type_id, anchor_type_id, excluded FROM doctrine_equivalent_overrides").fetchall()]


def set_doctrine_equivalent_override(type_id: int, anchor_type_id: Optional[int], excluded: bool) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO doctrine_equivalent_overrides (type_id, anchor_type_id, excluded) VALUES (?, ?, ?) "
            "ON CONFLICT (tenant_id, type_id) DO UPDATE SET anchor_type_id = EXCLUDED.anchor_type_id, "
            "excluded = EXCLUDED.excluded",
            (int(type_id), anchor_type_id, bool(excluded)))


def delete_doctrine_equivalent_override(type_id: int) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM doctrine_equivalent_overrides WHERE type_id = ?", (int(type_id),))


def list_doctrine_disabled_equivalent_groups() -> set[int]:
    """Type ids whose equivalence group the tenant switched off."""
    with connect() as conn:
        return {int(r[0]) for r in conn.execute(
            "SELECT type_id FROM doctrine_equivalent_disabled_groups").fetchall()}


def set_doctrine_equivalent_group_disabled(type_ids: Iterable[int], disabled: bool) -> None:
    """Switching a group off records every current member, so the group
    stays off even when an SDE update removes one of them; switching it on
    clears all of them."""
    ids = sorted({int(t) for t in type_ids})
    with connect() as conn:
        if disabled:
            conn.executemany("INSERT INTO doctrine_equivalent_disabled_groups (type_id) VALUES (?) "
                             "ON CONFLICT DO NOTHING", [(t,) for t in ids])
        else:
            conn.execute("DELETE FROM doctrine_equivalent_disabled_groups WHERE type_id = ANY(?)", (ids,))


def search_published_types_in_group(group_id: int, query: str, limit: int = 20) -> list[tuple[int, str]]:
    """(type_id, name) of published, market-listed types in one SDE group
    whose name contains `query` (case-insensitive), by name."""
    pattern = "%" + query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    with connect() as conn:
        return [(int(t), n) for t, n in conn.execute(
            "SELECT type_id, type_name FROM sde_types WHERE group_id = ? AND published = 1 "
            "AND market_group_id IS NOT NULL AND type_name ILIKE ? ORDER BY type_name LIMIT ?",
            (int(group_id), pattern, int(limit))).fetchall()]


def get_group_names(group_ids: Iterable[int]) -> dict[int, str]:
    ids = sorted({int(g) for g in group_ids if g is not None})
    if not ids:
        return {}
    with connect() as conn:
        return {int(g): n for g, n in conn.execute(
            "SELECT group_id, group_name FROM sde_groups WHERE group_id = ANY(?)", (ids,)).fetchall()}


def get_cached_packaged_volume(type_id: int) -> Optional[float]:
    """None means "never looked up yet" - distinct from a cached value that
    happens to equal the flight volume, so callers know whether to fetch."""
    return get_cached_packaged_volumes_bulk([type_id]).get(type_id)


def get_cached_packaged_volumes_bulk(type_ids: list[int]) -> dict[int, float]:
    """Packaged volumes already stored for the given type_ids. Missing ids
    are absent (never looked up), same meaning as get_cached_packaged_volume
    returning None. Empty input is `{}` and opens no connection."""
    unique = list(dict.fromkeys(type_ids))
    if not unique:
        return {}
    with connect() as conn:
        rows = conn.execute(
            "SELECT type_id, packaged_volume FROM type_packaged_volume WHERE type_id = ANY(?)",
            (list(unique),),
        ).fetchall()
    return {int(tid): float(vol) for tid, vol in rows}


def set_cached_packaged_volume(type_id: int, packaged_volume: float) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO type_packaged_volume (type_id, packaged_volume) VALUES (?, ?) "
            "ON CONFLICT(type_id) DO UPDATE SET packaged_volume=excluded.packaged_volume",
            (type_id, packaged_volume),
        )


@lru_cache(maxsize=None)
def get_blueprint_for_product(product_type_id: int) -> Optional[tuple[int, int, float]]:
    """Returns (blueprint_type_id, activity_id, product_qty) for the blueprint/formula
    that produces `product_type_id` via Manufacturing (1) or Reaction (11), preferring
    Manufacturing if (implausibly) both exist. None if the type isn't producible.

    Confirmed real bug: some products (e.g. Tungsten Carbide, type 16672) have
    a leftover *unpublished* blueprint row in the SDE (CCP test/legacy data,
    e.g. "Test Reaction Blueprint") alongside the real published one, with
    wildly different quantity/materials - `t.published = 1` excludes those
    rows outright rather than merely deprioritizing them, since a product
    whose *only* blueprint is unpublished (e.g. Freki/Utu - CCP-unpublished,
    Faction-meta ships that classify_activity would otherwise treat as
    buildable, confirmed live 2026-08-19) isn't actually buildable by any
    player either; the extra `blueprint_type_id` tiebreak keeps the choice
    deterministic if several published blueprints somehow tie. Cached - see
    get_sde_type.

    Confirmed real bug (2026-09-16): a handful of rows in Fuzzwork's
    industryActivityProducts.csv (the source for sde_blueprint_products,
    see production/sde.py's refresh_sde) carry quantity=0 - never a
    legitimate value for a real producible blueprint (every actual EVE
    manufacturing/reaction job yields at least 1 unit per run). Left as-is,
    this silently propagated as a divide-by-zero risk into every caller
    that divides by this tuple's own product_qty (_unit_cost/
    unit_cost_detail would raise ZeroDivisionError outright; engine.
    _build_build_list's own defensive `if product_qty else None` masked it
    instead, silently showing job_cost as "-" for the whole Build List with
    no error at all). Normalized to 1 here, once, at the source - every
    caller across the codebase gets a trustworthy quantity without
    duplicating this same guard.

    Backed by the recipe sidecar (see "Recipe index" below): prefilled by
    prefetch_recipes / load_recipe_index, which pick the very same row as
    this query (published blueprint, lowest activity_id, then lowest
    blueprint_type_id)."""
    loaded = _recipe_index_complete  # read before the dict: see _commit_recipe_rows
    if product_type_id in _blueprint_for_product_rows:
        return _blueprint_for_product_rows[product_type_id]
    if loaded:
        return None
    with connect() as conn:
        rows = conn.execute(_BLUEPRINT_FOR_PRODUCT_SQL + " AND p.product_type_id = ? " + _BLUEPRINT_FOR_PRODUCT_ORDER,
                            (product_type_id,)).fetchall()
    row = _first_blueprint_row_per_product(rows).get(product_type_id)
    _blueprint_for_product_rows[product_type_id] = row
    return row


@lru_cache(maxsize=None)
def get_blueprint_materials(blueprint_type_id: int, activity_id: int) -> list[tuple[int, float]]:
    """Returns [(material_type_id, quantity), ...] for one run at ME 0 (before any reduction).
    Cached - see get_sde_type. The returned list is shared across callers
    (lru_cache returns the same object every time) - callers must treat it as
    read-only (all current callers only iterate it, never mutate)."""
    key = (blueprint_type_id, activity_id)
    loaded = _recipe_index_complete
    if key in _blueprint_materials_rows:
        return _blueprint_materials_rows[key]
    if loaded:
        return []
    with connect() as conn:
        rows = conn.execute(
            "SELECT material_type_id, quantity FROM sde_blueprint_materials "
            "WHERE blueprint_type_id = ? AND activity_id = ?",
            (blueprint_type_id, activity_id),
        ).fetchall()
    _blueprint_materials_rows[key] = rows
    return rows


@lru_cache(maxsize=None)
def get_blueprint_skills(blueprint_type_id: int, activity_id: int) -> list[tuple[int, int]]:
    """Returns [(skill_type_id, level), ...] from industryActivitySkills.csv -
    the skill(s) this blueprint's activity requires, at their minimum level.
    Used only for the job-time "specialist" skill bonus (production/engine.py
    _skill_time_mult, constants.SPECIALIST_TIME_SKILLS) - the universal
    Industry/Advanced Industry/Reactions bonus applies regardless of this
    table. `level` here is the minimum *required* level (often lower than
    what a character has actually trained - constants.SPECIALIST_TIME_SKILLS'
    own per-level percentage is applied against ProductionConfig.
    specialist_skill_level, not this column). Cached - see get_sde_type."""
    key = (blueprint_type_id, activity_id)
    loaded = _recipe_index_complete
    if key in _blueprint_skills_rows:
        return _blueprint_skills_rows[key]
    if loaded:
        return []
    with connect() as conn:
        return conn.execute(
            "SELECT skill_type_id, level FROM sde_blueprint_skills "
            "WHERE blueprint_type_id = ? AND activity_id = ?",
            (blueprint_type_id, activity_id),
        ).fetchall()


_type_materials_rows: dict[int, list[tuple[int, float]]] = {}


@lru_cache(maxsize=None)
def get_type_materials(type_id: int) -> list[tuple[int, float]]:
    """Returns [(material_type_id, quantity_per_portion), ...] from the SDE's
    invTypeMaterials.csv - GitHub issue #90's "Ore & Minerals" feature. Used
    by both the ore/ice and scrapmetal reprocessing paths (eve_trader/
    refining/engine.py) - both are "type -> material yield" lookups against
    this same table, unlike get_blueprint_materials (manufacturing/reaction
    only). `quantity_per_portion` is the raw SDE quantity, before any yield%
    or portion-size-batch rounding is applied (see refining/engine.py's
    apply_reprocessing_yield). Cached - see get_sde_type. The returned list
    is shared across callers (lru_cache returns the same object every time) -
    callers must treat it as read-only."""
    if type_id in _type_materials_rows:
        return _type_materials_rows[type_id]
    with connect() as conn:
        rows = conn.execute(
            "SELECT material_type_id, quantity FROM sde_type_materials WHERE type_id = ? "
            "ORDER BY material_type_id",
            (type_id,),
        ).fetchall()
    _type_materials_rows[type_id] = rows
    return rows


_orig_get_type_materials_cache_clear = get_type_materials.cache_clear


def _clear_type_materials_cache() -> None:
    _type_materials_rows.clear()
    _orig_get_type_materials_cache_clear()


get_type_materials.cache_clear = _clear_type_materials_cache  # type: ignore[method-assign]


def get_type_materials_bulk(type_ids: list[int]) -> dict[int, list[tuple[int, float]]]:
    """One query for every uncached id (`WHERE type_id = ANY(?)`), grouped
    per type. Types with no invTypeMaterials rows (or not in the SDE at
    all) map to `[]`, same as get_type_materials. Warms that function's
    lru_cache. Empty input is `{}` and opens no connection."""
    unique = list(dict.fromkeys(type_ids))
    if not unique:
        return {}
    missing = [tid for tid in unique if tid not in _type_materials_rows]
    if missing:
        grouped: dict[int, list[tuple[int, float]]] = {tid: [] for tid in missing}
        with connect() as conn:
            rows = conn.execute(
                "SELECT type_id, material_type_id, quantity FROM sde_type_materials "
                "WHERE type_id = ANY(?) ORDER BY type_id, material_type_id",
                (list(missing),),
            ).fetchall()
        for type_id, material_type_id, quantity in rows:
            grouped[type_id].append((material_type_id, quantity))
        for tid in missing:
            _type_materials_rows[tid] = grouped[tid]
            get_type_materials(tid)  # lru warm; sidecar hit, no extra query
    return {tid: _type_materials_rows[tid] for tid in unique}


@lru_cache(maxsize=None)
def get_blueprint_time(blueprint_type_id: int, activity_id: int) -> Optional[float]:
    """Cached - see get_sde_type."""
    key = (blueprint_type_id, activity_id)
    loaded = _recipe_index_complete
    if key in _blueprint_time_rows:
        return _blueprint_time_rows[key]
    if loaded:
        return None
    with connect() as conn:
        row = conn.execute(
            "SELECT time FROM sde_blueprint_time WHERE blueprint_type_id = ? AND activity_id = ?",
            (blueprint_type_id, activity_id),
        ).fetchone()
    value = row[0] if row else None
    _blueprint_time_rows[key] = value
    return value


def find_invention_recipe_by_product_name(product_name: str) -> Optional[tuple[int, int]]:
    """Given a T2/T3 blueprint's name (the thing you want to invent), returns
    (t1_blueprint_type_id, product_type_id) - the invention recipe that
    produces it. None if `product_name` isn't an invented type.

    Case-insensitive (confirmed real bug: "loki blueprint" - any case other
    than the SDE's exact stored casing - returned None even though
    search_sde_types elsewhere in this file already handles this correctly
    with LOWER()), and tolerant of incidental leading/trailing whitespace
    (matches search_sde_types' own .strip(), same fix)."""
    product_name = product_name.strip()
    with connect() as conn:
        return conn.execute(
            "SELECT p.blueprint_type_id, p.product_type_id FROM sde_blueprint_products p "
            "JOIN sde_types t ON t.type_id = p.product_type_id "
            "WHERE p.activity_id = 8 AND LOWER(t.type_name) = LOWER(?)",
            (product_name,),
        ).fetchone()


@lru_cache(maxsize=None)
def find_invention_recipe_candidates_by_product_type_id(product_blueprint_type_id: int) -> tuple[int, ...]:
    """Given a T2/T3 *blueprint*'s type_id (e.g. from get_blueprint_for_product),
    returns every valid invention source for it (best-probability-first),
    or an empty tuple if it isn't an invented type (e.g. a T1 item, or a BPO
    that was never invention-sourced).

    Confirmed real: 79 T2/T3 products have *more than one* valid invention
    source in the SDE - most visibly every Tech III hull/subsystem, which
    has 3 relic "blueprints" (Intact/Malfunctioning/Wrecked Hull Section,
    Armor Nanobot, Power Cores, Thruster Sections, or Weapon Subroutines,
    depending on which hull/subsystem - see production/constants.py's
    ANCIENT_RELIC_CATEGORY_ID) with materially different success probability
    (0.26/0.21/0.14) *and* output runs (20/10/3) but identical materials/
    time otherwise - a real buy-cost-vs-odds tradeoff, not a tiebreak to
    collapse away. Used to be exactly that: a single-result version of this
    function picked only the highest-probability row via `ORDER BY
    probability DESC LIMIT 1`, discarding the other two grades entirely -
    fine for Tech II (which only ever has one real candidate, a genuine T1
    BPO/BPC), but for Tech III this silently prevented ever considering the
    cheaper Malfunctioning/Wrecked grades at all (confirmed real, reported
    by a user, 2026-08-30). production/invention.py's best_recipe_and_
    decryptor is what actually explores every candidate this returns x every
    decryptor and picks the globally cheapest net cost - this function's own
    job is just "what are the options", ordered for a deterministic first
    element (still meaningful for T2's single-candidate case, and as a
    sensible default if a caller only wants "the best odds" without running
    the full cost comparison). Cached - see get_sde_type; also served from
    the recipe sidecar (see "Recipe index" below)."""
    loaded = _recipe_index_complete
    if product_blueprint_type_id in _invention_candidates_rows:
        return _invention_candidates_rows[product_blueprint_type_id]
    if loaded:
        return ()
    with connect() as conn:
        rows = conn.execute(
            "SELECT p.blueprint_type_id FROM sde_blueprint_products p "
            "LEFT JOIN sde_invention_probability prob "
            "  ON prob.t1_blueprint_type_id = p.blueprint_type_id "
            "  AND prob.product_type_id = p.product_type_id "
            "WHERE p.activity_id = 8 AND p.product_type_id = ? "
            "ORDER BY prob.probability DESC, p.blueprint_type_id",
            (product_blueprint_type_id,),
        ).fetchall()
    result = tuple(row[0] for row in rows)
    _invention_candidates_rows[product_blueprint_type_id] = result
    return result


# ---------------------------------------------------------------------------
# Recipe index
#
# get_blueprint_for_product / get_blueprint_materials / get_blueprint_time /
# find_invention_recipe_candidates_by_product_type_id follow the same shape as
# get_sde_type / get_type_materials: an lru_cache on top of a plain-dict
# sidecar that bulk loaders can fill (lru_cache has no setter), and a
# cache_clear that wipes both. The sidecars hold SDE rows only (global tables,
# no tenant_id), so they are shared by every tenant.
#
# Two ways to fill them:
#  * prefetch_recipes(product_ids): the planner entry points name the items
#    they are about to walk; one query per table fills recipe, materials, time,
#    invention candidates and the SDE type rows for exactly those items.
#    Absence is cached too (an unknown product maps to None), but only for the
#    ids that were asked for, so a row inserted later is still found.
#  * load_recipe_index(): every recipe in one go (~50k rows). It sets
#    _recipe_index_complete, after which a key missing from a sidecar is
#    answered ("no recipe", [], None, ()) without a query. Only warm_sde_caches()
#    calls it (server start); an SDE apply clears the flag again.
#
# Readers read the flag *before* the dict, and the loader sets the flag last, so
# a reader that sees "complete" also sees every row.
# ---------------------------------------------------------------------------
_recipe_lock = threading.RLock()  # serialises load_recipe_index against cache_clear
_recipe_generation = 0  # bumped by every cache_clear; a prefetch that raced one is discarded
_recipe_index_complete = False
_blueprint_for_product_rows: dict[int, Optional[tuple]] = {}
_blueprint_materials_rows: dict[tuple[int, int], list[tuple[int, float]]] = {}
_blueprint_time_rows: dict[tuple[int, int], Optional[float]] = {}
_invention_candidates_rows: dict[int, tuple[int, ...]] = {}
# Filled by load_recipe_index only (never by prefetch_recipes).
_blueprint_skills_rows: dict[tuple[int, int], list[tuple[int, int]]] = {}
# {source blueprint: {invented blueprint: (base runs, base probability)}}, products ascending.
_invention_outcome_rows: dict[int, dict[int, tuple[float, Optional[float]]]] = {}

_BLUEPRINT_FOR_PRODUCT_SQL = (
    "SELECT p.product_type_id, p.blueprint_type_id, p.activity_id, p.quantity FROM sde_blueprint_products p "
    "JOIN sde_types t ON t.type_id = p.blueprint_type_id "
    "WHERE p.activity_id IN (1, 11) AND t.published = 1"
)
_BLUEPRINT_FOR_PRODUCT_ORDER = "ORDER BY p.product_type_id, p.activity_id, p.blueprint_type_id"


def _first_blueprint_row_per_product(rows) -> dict[int, tuple[int, int, float]]:
    """The first row per product of a query ordered by _BLUEPRINT_FOR_PRODUCT_ORDER:
    the same published-first / Manufacturing-before-Reaction / lowest-blueprint
    pick as get_blueprint_for_product's `LIMIT 1`, with its quantity <= 0 -> 1
    normalisation."""
    out: dict[int, tuple[int, int, float]] = {}
    for product_id, blueprint_id, activity_id, quantity in rows:
        if product_id not in out:
            out[product_id] = (blueprint_id, activity_id, quantity if quantity > 0 else 1.0)
    return out


def _fetch_blueprints_for_products(conn, product_ids: Optional[list[int]]) -> dict[int, tuple[int, int, float]]:
    if product_ids is None:
        rows = conn.execute(_BLUEPRINT_FOR_PRODUCT_SQL + " " + _BLUEPRINT_FOR_PRODUCT_ORDER).fetchall()
    else:
        rows = conn.execute(_BLUEPRINT_FOR_PRODUCT_SQL + " AND p.product_type_id = ANY(?) "
                            + _BLUEPRINT_FOR_PRODUCT_ORDER, (list(product_ids),)).fetchall()
    return _first_blueprint_row_per_product(rows)


def _fetch_blueprint_materials(conn, blueprint_ids: Optional[list[int]]) -> dict[tuple[int, int], list]:
    sql = "SELECT blueprint_type_id, activity_id, material_type_id, quantity FROM sde_blueprint_materials"
    if blueprint_ids is None:
        rows = conn.execute(sql).fetchall()
    else:
        rows = conn.execute(sql + " WHERE blueprint_type_id = ANY(?)", (list(blueprint_ids),)).fetchall()
    grouped: dict[tuple[int, int], list] = {}
    for blueprint_id, activity_id, material_id, quantity in rows:
        grouped.setdefault((blueprint_id, activity_id), []).append((material_id, quantity))
    return grouped


def _fetch_blueprint_times(conn, blueprint_ids: Optional[list[int]]) -> dict[tuple[int, int], float]:
    sql = "SELECT blueprint_type_id, activity_id, time FROM sde_blueprint_time"
    if blueprint_ids is None:
        rows = conn.execute(sql).fetchall()
    else:
        rows = conn.execute(sql + " WHERE blueprint_type_id = ANY(?)", (list(blueprint_ids),)).fetchall()
    return {(blueprint_id, activity_id): value for blueprint_id, activity_id, value in rows}


def _fetch_invention_candidates(conn, product_ids: Optional[list[int]]) -> dict[int, tuple[int, ...]]:
    sql = (
        "SELECT p.product_type_id, p.blueprint_type_id FROM sde_blueprint_products p "
        "LEFT JOIN sde_invention_probability prob "
        "  ON prob.t1_blueprint_type_id = p.blueprint_type_id AND prob.product_type_id = p.product_type_id "
        "WHERE p.activity_id = 8"
    )
    order = " ORDER BY p.product_type_id, prob.probability DESC, p.blueprint_type_id"
    if product_ids is None:
        rows = conn.execute(sql + order).fetchall()
    else:
        rows = conn.execute(sql + " AND p.product_type_id = ANY(?)" + order, (list(product_ids),)).fetchall()
    grouped: dict[int, list[int]] = {}
    for product_id, source_id in rows:
        grouped.setdefault(product_id, []).append(source_id)
    return {pid: tuple(sources) for pid, sources in grouped.items()}


def _fetch_all_blueprint_skills(conn) -> dict[tuple[int, int], list[tuple[int, int]]]:
    grouped: dict[tuple[int, int], list[tuple[int, int]]] = {}
    for blueprint_id, activity_id, skill_id, level in conn.execute(
            "SELECT blueprint_type_id, activity_id, skill_type_id, level FROM sde_blueprint_skills").fetchall():
        grouped.setdefault((blueprint_id, activity_id), []).append((skill_id, level))
    return grouped


def _fetch_all_invention_outcomes(conn) -> dict[int, dict[int, tuple[float, Optional[float]]]]:
    grouped: dict[int, dict[int, tuple[float, Optional[float]]]] = {}
    for source_id, product_id, runs, probability in conn.execute(
            "SELECT p.blueprint_type_id, p.product_type_id, p.quantity, prob.probability "
            "FROM sde_blueprint_products p LEFT JOIN sde_invention_probability prob "
            "  ON prob.t1_blueprint_type_id = p.blueprint_type_id AND prob.product_type_id = p.product_type_id "
            "WHERE p.activity_id = 8 ORDER BY p.blueprint_type_id, p.product_type_id").fetchall():
        grouped.setdefault(source_id, {}).setdefault(product_id, (runs, probability))
    return grouped


def _reset_recipe_sidecar(rows: dict) -> None:
    global _recipe_generation, _recipe_index_complete
    with _recipe_lock:
        _recipe_generation += 1
        _recipe_index_complete = False
        rows.clear()


def _install_recipe_cache_clear(fn, rows: dict) -> None:
    """Makes fn.cache_clear() wipe the lru_cache, its sidecar and the
    "index is complete" flag (same trick as get_sde_type)."""
    original = fn.cache_clear

    def _clear() -> None:
        _reset_recipe_sidecar(rows)
        original()

    fn.cache_clear = _clear  # type: ignore[method-assign]


_install_recipe_cache_clear(get_blueprint_for_product, _blueprint_for_product_rows)
_install_recipe_cache_clear(get_blueprint_materials, _blueprint_materials_rows)
_install_recipe_cache_clear(get_blueprint_time, _blueprint_time_rows)
_install_recipe_cache_clear(find_invention_recipe_candidates_by_product_type_id, _invention_candidates_rows)
_install_recipe_cache_clear(get_blueprint_skills, _blueprint_skills_rows)


def _recipe_type_ids() -> list[int]:
    """Every type id the recipe sidecars mention: products, blueprints and
    materials."""
    ids: set[int] = set(_blueprint_for_product_rows)
    for row in list(_blueprint_for_product_rows.values()):
        if row is not None:
            ids.add(row[0])
    for (blueprint_id, _activity), materials in list(_blueprint_materials_rows.items()):
        ids.add(blueprint_id)
        ids.update(material_id for material_id, _qty in materials)
    return sorted(ids)


def prefetch_recipes(product_type_ids: Iterable[int]) -> None:
    """Fills the recipe sidecars (and the SDE type rows) for these products:
    their Manufacturing/Reaction blueprint, the blueprint's materials, times and
    invention sources, and the type rows of products, blueprints and materials -
    a handful of queries instead of several per item. Callers walk a recipe
    tree breadth-first and call this once per level (production.engine.
    _structural_material_closure). Ids already cached cost nothing; an id with
    no recipe is remembered as such. Safe to call from any thread."""
    ids = list(dict.fromkeys(int(i) for i in product_type_ids))
    if not ids:
        return
    generation = _recipe_generation
    complete = _recipe_index_complete
    todo_products = [] if complete else [i for i in ids if i not in _blueprint_for_product_rows]
    found: dict[int, tuple[int, int, float]] = {}
    materials: dict[tuple[int, int], list] = {}
    times: dict[tuple[int, int], float] = {}
    candidates: dict[int, tuple[int, ...]] = {}
    need_materials: list[int] = []
    need_times: list[int] = []
    need_candidates: list[int] = []
    if todo_products or not complete:
        with connect() as conn:
            if todo_products:
                found = _fetch_blueprints_for_products(conn, todo_products)
            blueprints = {i: found[i] if i in found else _blueprint_for_product_rows.get(i) for i in ids}
            pairs = {(row[0], row[1]) for row in blueprints.values() if row is not None}
            need_materials = sorted({bp for bp, act in pairs if (bp, act) not in _blueprint_materials_rows})
            need_times = sorted({bp for bp, act in pairs if (bp, act) not in _blueprint_time_rows})
            need_candidates = sorted({bp for bp, _act in pairs if bp not in _invention_candidates_rows})
            if need_materials:
                materials = _fetch_blueprint_materials(conn, need_materials)
            if need_times:
                times = _fetch_blueprint_times(conn, need_times)
            if need_candidates:
                candidates = _fetch_invention_candidates(conn, need_candidates)
        with _recipe_lock:
            if generation == _recipe_generation:  # an SDE apply in between: drop what was read
                for product_id in todo_products:
                    _blueprint_for_product_rows[product_id] = found.get(product_id)
                for key, value in materials.items():
                    _blueprint_materials_rows[key] = value
                for key, value in times.items():
                    _blueprint_time_rows[key] = value
                for bp, act in pairs:
                    if bp in need_materials:
                        _blueprint_materials_rows.setdefault((bp, act), [])
                    if bp in need_times:
                        _blueprint_time_rows.setdefault((bp, act), None)
                for bp in need_candidates:
                    _invention_candidates_rows[bp] = candidates.get(bp, ())
    type_ids: set[int] = set(ids)
    for i in ids:
        row = _blueprint_for_product_rows.get(i)
        if row is not None:
            type_ids.add(row[0])
            type_ids.update(m for m, _q in _blueprint_materials_rows.get((row[0], row[1]), ()))
    get_sde_types_bulk(sorted(type_ids))


def load_recipe_index() -> None:
    """Loads every Manufacturing/Reaction recipe (blueprint per product,
    materials, times, skills, invention sources and outcomes) in six queries and marks the index
    complete: from then on an unknown id is answered without a query. One
    loader at a time (a second caller waits, then finds it done); an SDE apply
    waits for a running load and then resets the flag."""
    global _recipe_index_complete
    with _recipe_lock:
        if _recipe_index_complete:
            return
        with connect() as conn:
            products = _fetch_blueprints_for_products(conn, None)
            materials = _fetch_blueprint_materials(conn, None)
            times = _fetch_blueprint_times(conn, None)
            candidates = _fetch_invention_candidates(conn, None)
            skills = _fetch_all_blueprint_skills(conn)
            outcomes = _fetch_all_invention_outcomes(conn)
        _blueprint_for_product_rows.clear()
        _blueprint_for_product_rows.update(products)
        _blueprint_materials_rows.clear()
        _blueprint_materials_rows.update(materials)
        _blueprint_time_rows.clear()
        _blueprint_time_rows.update(times)
        _invention_candidates_rows.clear()
        _invention_candidates_rows.update(candidates)
        _blueprint_skills_rows.clear()
        _blueprint_skills_rows.update(skills)
        _invention_outcome_rows.clear()
        _invention_outcome_rows.update(outcomes)
        _recipe_index_complete = True  # last: readers check it before the dicts


def warm_sde_caches() -> dict[str, int]:
    """Server-start warm-up (api/app.py, background thread): the whole recipe
    index plus the SDE type and category rows of every type a recipe mentions, so the first
    planner run after a restart does not pay thousands of one-row queries. SDE
    tables are global, so DEFAULT_TENANT_ID is only the connection's scope.
    Returns row counts for the log."""
    with tenant_context(DEFAULT_TENANT_ID):
        load_recipe_index()
        type_ids = _recipe_type_ids()
        for start in range(0, len(type_ids), 5000):
            get_sde_types_bulk(type_ids[start:start + 5000])
            prefetch_type_categories(type_ids[start:start + 5000])
    return {
        "recipes": len(_blueprint_for_product_rows),
        "materials": len(_blueprint_materials_rows),
        "types": len(type_ids),
    }


@lru_cache(maxsize=None)
def get_invention_recipe(t1_blueprint_type_id: int, product_type_id: Optional[int] = None) -> Optional[dict]:
    """Returns the full invention job definition for `t1_blueprint_type_id`:
    product_type_id, base_runs (the invented BPC's run count before decryptor
    bonus), base_probability, job time, and datacore requirements.

    Pass `product_type_id` (the invented T2/T3 *blueprint*) whenever the
    caller already knows which output it wants. A single T1 often invents
    into two T2s (Condor Blueprint → Crow Blueprint *and* Raptor Blueprint,
    both activity 8); without that filter an un-ORDERed fetchone() returns
    an arbitrary sibling, so Crow and Raptor would share one recipe's
    product_type_id (live: both Invention rows showed the same T2 BPC run
    count). Cached - see get_sde_type. Confirmed real perf bug (2026-09-01):
    every sibling SDE-lookup in this file already had this same @lru_cache,
    but this one didn't - invention.estimate() calls it once per decryptor
    candidate evaluated for the same t1_blueprint_type_id (~12x per Tech
    II/III item), so plan_production's Buy/Build-list computation re-ran
    its 4 queries thousands of times for data that never changes between
    decryptor choices. Profiled live: ~2100 calls/~8s of a ~39s run.
    Answered from the recipe index once load_recipe_index has run."""
    with _recipe_lock:  # one consistent view: an SDE apply resets the index under this lock
        if _recipe_index_complete:
            outcomes = _invention_outcome_rows.get(t1_blueprint_type_id) or {}
            if product_type_id is None:
                product_type_id = next(iter(outcomes), None)
            if product_type_id not in outcomes:
                return None
            base_runs, probability = outcomes[product_type_id]
            key = (t1_blueprint_type_id, 8)
            return {
                "product_type_id": product_type_id,
                "base_runs": base_runs,
                "base_probability": probability,
                "job_time": _blueprint_time_rows.get(key),
                "datacores": _blueprint_materials_rows.get(key, []),
            }
    with connect() as conn:
        if product_type_id is None:
            product = conn.execute(
                "SELECT product_type_id, quantity FROM sde_blueprint_products "
                "WHERE blueprint_type_id = ? AND activity_id = 8 "
                "ORDER BY product_type_id LIMIT 1",
                (t1_blueprint_type_id,),
            ).fetchone()
        else:
            product = conn.execute(
                "SELECT product_type_id, quantity FROM sde_blueprint_products "
                "WHERE blueprint_type_id = ? AND activity_id = 8 AND product_type_id = ?",
                (t1_blueprint_type_id, product_type_id),
            ).fetchone()
        if product is None:
            return None
        product_type_id, base_runs = product
        prob = conn.execute(
            "SELECT probability FROM sde_invention_probability "
            "WHERE t1_blueprint_type_id = ? AND product_type_id = ?",
            (t1_blueprint_type_id, product_type_id),
        ).fetchone()
        time_row = conn.execute(
            "SELECT time FROM sde_blueprint_time WHERE blueprint_type_id = ? AND activity_id = 8",
            (t1_blueprint_type_id,),
        ).fetchone()
        materials = conn.execute(
            "SELECT material_type_id, quantity FROM sde_blueprint_materials "
            "WHERE blueprint_type_id = ? AND activity_id = 8",
            (t1_blueprint_type_id,),
        ).fetchall()
    return {
        "product_type_id": product_type_id,
        "base_runs": base_runs,
        "base_probability": prob[0] if prob else None,
        "job_time": time_row[0] if time_row else None,
        "datacores": materials,
    }


# ------------------------------------------------------------------- Doctrine tool
# Returns plain tuples throughout, same convention as every other table in
# this file (production.jobs/engine.py unpack raw tuples too) - doctrine/
# engine.py is where these get wrapped into doctrine.models dataclasses,
# keeping this module free of any tool-specific dataclass import.

def create_doctrine(name: str, description: Optional[str]) -> str:
    with connect() as conn:
        row = conn.execute(
            "INSERT INTO doctrines (name, description) VALUES (?, ?) RETURNING doctrine_id",
            (name, description),
        ).fetchone()
    return str(row[0])


def list_doctrines() -> list[tuple]:
    """(doctrine_id, name, description, active, created_at) for every
    doctrine, most-recently-created first."""
    with connect() as conn:
        return conn.execute(
            "SELECT doctrine_id, name, description, active, created_at FROM doctrines ORDER BY created_at DESC"
        ).fetchall()


def get_doctrine(doctrine_id: str) -> Optional[tuple]:
    with connect() as conn:
        return conn.execute(
            "SELECT doctrine_id, name, description, active, created_at FROM doctrines WHERE doctrine_id = ?",
            (doctrine_id,),
        ).fetchone()


def update_doctrine(doctrine_id: str, updates: dict) -> None:
    """`updates` keys must be a subset of {"name", "description", "active"} -
    caller (actions.do_update_doctrine) is responsible for only passing
    real fields; this does no validation of its own (same "thin storage
    layer" convention as every other update_* function here)."""
    if not updates:
        return
    cols = ", ".join(f"{k} = ?" for k in updates)
    with connect() as conn:
        conn.execute(f"UPDATE doctrines SET {cols} WHERE doctrine_id = ?", (*updates.values(), doctrine_id))


def delete_doctrine(doctrine_id: str) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM doctrines WHERE doctrine_id = ?", (doctrine_id,))


def create_fitting(doctrine_id: str, name: str, hull_type_id: int, raw_eft: str,
                    variant_label: Optional[str], contract_target: int, stockpile_target: int,
                    cargo_tolerance_pct: Optional[float], fuel_bay_text: Optional[str] = None,
                    ship_maintenance_bay_text: Optional[str] = None) -> str:
    with connect() as conn:
        row = conn.execute(
            "INSERT INTO doctrine_fittings (doctrine_id, name, hull_type_id, raw_eft, variant_label, "
            "contract_target, stockpile_target, cargo_tolerance_pct, fuel_bay_text, "
            "ship_maintenance_bay_text) VALUES (?,?,?,?,?,?,?,?,?,?) RETURNING fitting_id",
            (doctrine_id, name, hull_type_id, raw_eft, variant_label, contract_target, stockpile_target,
             cargo_tolerance_pct, fuel_bay_text, ship_maintenance_bay_text),
        ).fetchone()
    return str(row[0])


_FITTING_COLUMNS = ("fitting_id", "doctrine_id", "name", "variant_label", "hull_type_id", "raw_eft",
                     "contract_target", "stockpile_target", "cargo_tolerance_pct", "active",
                     "created_at", "updated_at", "fuel_bay_text", "ship_maintenance_bay_text", "reserve_target")


def get_fitting(fitting_id: str) -> Optional[tuple]:
    with connect() as conn:
        return conn.execute(
            f"SELECT {', '.join(_FITTING_COLUMNS)} FROM doctrine_fittings WHERE fitting_id = ?",
            (fitting_id,),
        ).fetchone()


def list_fittings_for_doctrine(doctrine_id: str) -> list[tuple]:
    with connect() as conn:
        return conn.execute(
            f"SELECT {', '.join(_FITTING_COLUMNS)} FROM doctrine_fittings WHERE doctrine_id = ? ORDER BY created_at",
            (doctrine_id,),
        ).fetchall()


def list_active_fittings() -> list[tuple]:
    """Every active fitting belonging to an active doctrine, across the
    whole tenant - the candidate pool for Contract->Fitting matching
    (Phase 3 spec B.5) and Stockpile computation, in doctrine-then-fitting
    creation order (the priority order Phase 3 C.2's stockpile allocation
    relies on)."""
    with connect() as conn:
        return conn.execute(
            f"SELECT {', '.join('f.' + c for c in _FITTING_COLUMNS)} FROM doctrine_fittings f "
            "JOIN doctrines d ON d.doctrine_id = f.doctrine_id "
            "WHERE f.active = true AND d.active = true "
            "ORDER BY d.created_at, f.created_at"
        ).fetchall()


def list_all_fittings() -> list[tuple]:
    """Every fitting of every doctrine (active or not), same columns as
    list_active_fittings. Active fittings on active doctrines come first so
    Contract Market matching prefers them on a tie; creation order is the
    secondary sort. Own-contract / stockpile / shopping paths keep using
    list_active_fittings."""
    with connect() as conn:
        return conn.execute(
            f"SELECT {', '.join('f.' + c for c in _FITTING_COLUMNS)} FROM doctrine_fittings f "
            "JOIN doctrines d ON d.doctrine_id = f.doctrine_id "
            "ORDER BY (CASE WHEN f.active AND d.active THEN 0 ELSE 1 END), "
            "d.created_at, f.created_at"
        ).fetchall()


def update_fitting(fitting_id: str, updates: dict) -> None:
    """Always bumps updated_at server-side, even if `updates` only touches
    other fields - it exists specifically to mark "this fitting definition
    changed since its contracts were last validated" (see actions.
    do_update_fitting's re-validation trigger)."""
    if not updates:
        return
    set_clauses = [f"{k} = ?" for k in updates] + ["updated_at = now()"]
    params = list(updates.values()) + [fitting_id]
    with connect() as conn:
        conn.execute(f"UPDATE doctrine_fittings SET {', '.join(set_clauses)} WHERE fitting_id = ?", params)


def delete_fitting(fitting_id: str) -> None:
    """Only the fitting row itself + its own items/issues - contract rows
    that were matched to it are unmatched separately (see
    unmatch_contracts_for_fitting), never deleted (Phase 2 F: contracts
    persist, they just become unmatched)."""
    with connect() as conn:
        conn.execute("DELETE FROM doctrine_fitting_items WHERE fitting_id = ?", (fitting_id,))
        conn.execute("DELETE FROM doctrine_fitting_parse_issues WHERE fitting_id = ?", (fitting_id,))
        conn.execute("DELETE FROM doctrine_fittings WHERE fitting_id = ?", (fitting_id,))


def unmatch_contracts_for_fitting(fitting_id: str) -> None:
    with connect() as conn:
        conn.execute(
            "UPDATE doctrine_contracts SET matched_fitting_id = NULL, match_score = NULL, "
            "validation_status = 'unmatched' WHERE matched_fitting_id = ?",
            (fitting_id,),
        )
        conn.execute("DELETE FROM doctrine_contract_deviations WHERE contract_id IN "
                      "(SELECT contract_id FROM doctrine_contracts WHERE matched_fitting_id IS NULL)")


def replace_fitting_items(fitting_id: str, rows: list[tuple]) -> None:
    """rows: [(line_no, slot_section, type_id, quantity, is_offline), ...],
    in parse order. item_index (the PK's 4th component alongside line_no -
    see doctrine_schema.sql's own comment) is derived here automatically as
    each row's position among same-line_no rows in `rows`' own order -
    callers never construct it themselves. Needed because one EFT line can
    produce two items (a module + its comma-paired charge, Phase 3 spec
    A.5) that would otherwise collide on (fitting_id, line_no) alone."""
    counts: dict[int, int] = {}
    indexed_rows = []
    for line_no, slot_section, type_id, quantity, is_offline in rows:
        item_index = counts.get(line_no, 0)
        counts[line_no] = item_index + 1
        indexed_rows.append((fitting_id, line_no, item_index, slot_section, type_id, quantity, is_offline))
    with connect() as conn:
        conn.execute("DELETE FROM doctrine_fitting_items WHERE fitting_id = ?", (fitting_id,))
        conn.executemany(
            "INSERT INTO doctrine_fitting_items (fitting_id, line_no, item_index, slot_section, type_id, "
            "quantity, is_offline) VALUES (?,?,?,?,?,?,?)",
            indexed_rows,
        )


def load_fitting_items(fitting_id: str) -> list[tuple]:
    """(line_no, slot_section, type_id, quantity, is_offline), ordered by
    (line_no, item_index) - item_index itself isn't returned, callers never
    need it (see replace_fitting_items's own docstring)."""
    with connect() as conn:
        return conn.execute(
            "SELECT line_no, slot_section, type_id, quantity, is_offline FROM doctrine_fitting_items "
            "WHERE fitting_id = ? ORDER BY line_no, item_index",
            (fitting_id,),
        ).fetchall()


def load_fitting_items_bulk(fitting_ids: list[str]) -> dict[str, list[tuple]]:
    """`{fitting_id: load_fitting_items(fitting_id)}` for every given id in one
    query. Every requested id is a key (a fitting without items maps to
    `[]`), each list in the same (line_no, item_index) order and row shape as
    `load_fitting_items`."""
    ids = list(dict.fromkeys(str(f) for f in fitting_ids))
    out: dict[str, list[tuple]] = {fid: [] for fid in ids}
    if not ids:
        return out
    with connect() as conn:
        rows = conn.execute(
            "SELECT fitting_id, line_no, slot_section, type_id, quantity, is_offline "
            "FROM doctrine_fitting_items WHERE fitting_id = ANY(?::uuid[]) "
            "ORDER BY fitting_id, line_no, item_index",
            (ids,),
        ).fetchall()
    for fitting_id, *item in rows:
        out[str(fitting_id)].append(tuple(item))
    return out


def replace_fitting_parse_issues(fitting_id: str, rows: list[tuple]) -> None:
    """rows: [(line_no, raw_line, issue_kind, message), ...]."""
    with connect() as conn:
        conn.execute("DELETE FROM doctrine_fitting_parse_issues WHERE fitting_id = ?", (fitting_id,))
        conn.executemany(
            "INSERT INTO doctrine_fitting_parse_issues (fitting_id, line_no, raw_line, issue_kind, message) "
            "VALUES (?,?,?,?,?)",
            [(fitting_id, *r) for r in rows],
        )


def load_fitting_parse_issues(fitting_id: str) -> list[tuple]:
    with connect() as conn:
        return conn.execute(
            "SELECT line_no, raw_line, issue_kind, message FROM doctrine_fitting_parse_issues "
            "WHERE fitting_id = ? ORDER BY line_no",
            (fitting_id,),
        ).fetchall()


_CONTRACT_COLUMNS = ("contract_id", "source_role", "for_corporation", "issuer_id", "start_location_id",
                      "status", "title", "price", "date_expired", "matched_fitting_id", "match_score",
                      "validation_status", "synced_at")


def load_doctrine_contracts() -> list[tuple]:
    """The current full contract snapshot - esi_sync.py reads this before a
    new sync to know which contract_ids are already known+unchanged (so
    their items don't need re-fetching from ESI, see Phase 3 spec E.3) and
    to carry their existing items/deviations forward into the new
    snapshot."""
    with connect() as conn:
        return conn.execute(f"SELECT {', '.join(_CONTRACT_COLUMNS)} FROM doctrine_contracts").fetchall()


def doctrine_contract_ids_for_owner(owner_type: str, owner_id: int) -> set[int]:
    """Contract ids of one owner's partition of the doctrine-contract
    snapshot (the rows that owner's next sync replaces)."""
    column = "owner_character_id" if owner_type == "character" else "owner_corporation_id"
    with connect() as conn:
        rows = conn.execute(
            f"SELECT contract_id FROM doctrine_contracts WHERE {column} = ?", (int(owner_id),),
        ).fetchall()
    return {int(r[0]) for r in rows}


def load_doctrine_contract_items(contract_id: int) -> list[tuple]:
    """(record_id, type_id, quantity, is_included, is_singleton) for one
    contract - used to carry an unchanged contract's items forward without
    re-fetching them from ESI."""
    with connect() as conn:
        return conn.execute(
            "SELECT record_id, type_id, quantity, is_included, is_singleton FROM doctrine_contract_items "
            "WHERE contract_id = ?",
            (contract_id,),
        ).fetchall()


def load_doctrine_contract_deviations(contract_id: int) -> list[tuple]:
    with connect() as conn:
        return conn.execute(
            "SELECT type_id, kind, expected_qty, actual_qty, severity FROM doctrine_contract_deviations "
            "WHERE contract_id = ?",
            (contract_id,),
        ).fetchall()


def replace_doctrine_sync_snapshot(
    contracts: list[tuple],
    items: list[tuple],
    deviations: list[tuple],
    *,
    owner_character_id: Optional[int] = None,
    owner_corporation_id: Optional[int] = None,
    owner_name: Optional[str] = None,
) -> None:
    """Replaces one owner's doctrine-contract snapshot (Phase 2).

    contracts: rows matching _CONTRACT_COLUMNS (minus tenant_id).
    items: (contract_id, record_id, type_id, quantity, is_included, is_singleton).
    deviations: (contract_id, type_id, kind, expected_qty, actual_qty, severity).

    When owner ids are omitted (tests, do_validate_contracts), groups by
    (for_corporation, source_role) and preserves any owner ids already on
    those rows so a re-validate does not undo Phase 2 convergence.
    """
    if owner_character_id is None and owner_corporation_id is None and owner_name is None:
        groups: dict[tuple, list[tuple]] = {}
        for row in contracts:
            key = (bool(row[2]), row[1] or "")
            groups.setdefault(key, []).append(row)
        if not groups:
            return
        items_by: dict[int, list[tuple]] = {}
        for it in items:
            items_by.setdefault(it[0], []).append(it)
        devs_by: dict[int, list[tuple]] = {}
        for d in deviations:
            devs_by.setdefault(d[0], []).append(d)
        for (for_corp, role), group in groups.items():
            cids = {r[0] for r in group}
            _replace_doctrine_sync_one(
                group,
                [it for cid in cids for it in items_by.get(cid, [])],
                [d for cid in cids for d in devs_by.get(cid, [])],
                owner_character_id=None,
                owner_corporation_id=None,
                owner_name=role or None,
                for_corporation=for_corp,
            )
        return
    _replace_doctrine_sync_one(
        contracts, items, deviations,
        owner_character_id=owner_character_id,
        owner_corporation_id=owner_corporation_id,
        owner_name=owner_name,
        for_corporation=True if owner_corporation_id is not None else (
            False if owner_character_id is not None else None
        ),
    )


def _replace_doctrine_sync_one(
    contracts: list[tuple],
    items: list[tuple],
    deviations: list[tuple],
    *,
    owner_character_id: Optional[int],
    owner_corporation_id: Optional[int],
    owner_name: Optional[str],
    for_corporation: Optional[bool],
) -> None:
    insert_char = owner_character_id
    insert_corp = owner_corporation_id
    with connect() as conn:
        existing_owners = {
            r[0]: (r[1], r[2])
            for r in conn.execute(
                "SELECT contract_id, owner_character_id, owner_corporation_id FROM doctrine_contracts"
            ).fetchall()
        }
        _delete_doctrine_contract_partition(
            conn,
            owner_character_id=owner_character_id,
            owner_corporation_id=owner_corporation_id,
            owner_name=owner_name,
            incoming_ids=[int(r[0]) for r in contracts],
            for_corporation=for_corporation,
        )
        stamped = []
        for row in contracts:
            char_id, corp_id = insert_char, insert_corp
            if char_id is None and corp_id is None:
                prev = existing_owners.get(row[0])
                if prev is not None:
                    char_id, corp_id = prev
            stamped.append(row + (char_id, corp_id))
        cols = ", ".join(_CONTRACT_COLUMNS) + ", owner_character_id, owner_corporation_id"
        placeholders = ", ".join("?" for _ in _CONTRACT_COLUMNS) + ",?,?"
        # ON CONFLICT, not a bare INSERT (confirmed real bug, 2026-09-27): a
        # corp-shared contract_id (globally unique, not per-character) is
        # visible to every member's own sync too, not just the corp-level
        # one - each owner's delete-then-insert above only ever touches its
        # OWN partition (_delete_doctrine_contract_partition), so a second
        # owner who also sees the same real contract hit this table's
        # (tenant_id, contract_id) primary key head-on with a plain INSERT.
        # Updates every real contract-detail column on conflict (the CCP-side
        # state is the same regardless of which member's sync is currently
        # looking at it) but deliberately leaves source_role/owner_character_id/
        # owner_corporation_id alone - whichever owner recorded this contract
        # first keeps the attribution, a later sync from a different member
        # seeing the same shared contract shouldn't silently reassign it.
        update_cols = [c for c in _CONTRACT_COLUMNS if c not in ("contract_id", "source_role")]
        update_clause = ", ".join(f"{c} = excluded.{c}" for c in update_cols)
        conn.executemany(
            f"INSERT INTO doctrine_contracts ({cols}) VALUES ({placeholders}) "
            f"ON CONFLICT (tenant_id, contract_id) DO UPDATE SET {update_clause}",
            stamped,
        )
        # Same shared-contract case for the child rows: another member's
        # partition can still hold this contract's items/deviations, so a
        # plain INSERT hit their primary keys (confirmed on production,
        # 2026-10-02). Replace the child rows of exactly the contracts this
        # sync brings items for; a contract whose item fetch failed keeps
        # what it had.
        refreshed_ids = sorted({int(r[0]) for r in items} | {int(r[0]) for r in deviations})
        if refreshed_ids:
            marks = ",".join("?" * len(refreshed_ids))
            conn.execute(f"DELETE FROM doctrine_contract_items WHERE contract_id IN ({marks})", refreshed_ids)
            conn.execute(f"DELETE FROM doctrine_contract_deviations WHERE contract_id IN ({marks})", refreshed_ids)
        conn.executemany(
            "INSERT INTO doctrine_contract_items (contract_id, record_id, type_id, quantity, is_included, "
            "is_singleton) VALUES (?,?,?,?,?,?)",
            items,
        )
        conn.executemany(
            "INSERT INTO doctrine_contract_deviations (contract_id, type_id, kind, expected_qty, actual_qty, "
            "severity) VALUES (?,?,?,?,?,?)",
            deviations,
        )


def update_doctrine_contract_matches(matches: list[tuple], deviations: list[tuple]) -> None:
    """Writes match results for already-stored contracts, touching nothing
    else. matches: (contract_id, matched_fitting_id, match_score,
    validation_status); deviations: (contract_id, type_id, kind,
    expected_qty, actual_qty, severity), replacing the deviations of every
    contract in `matches`. Unlike replace_doctrine_sync_snapshot this never
    deletes or re-inserts contract rows, so it cannot drop a contract that
    an ESI sync wrote in the meantime."""
    if not matches:
        return
    with connect() as conn:
        conn.executemany(
            "UPDATE doctrine_contracts SET matched_fitting_id = ?, match_score = ?, validation_status = ? "
            "WHERE contract_id = ?",
            [(fid, score, status, cid) for cid, fid, score, status in matches],
        )
        ids = sorted({int(m[0]) for m in matches})
        marks = ",".join("?" * len(ids))
        conn.execute(f"DELETE FROM doctrine_contract_deviations WHERE contract_id IN ({marks})", ids)
        conn.executemany(
            "INSERT INTO doctrine_contract_deviations (contract_id, type_id, kind, expected_qty, actual_qty, "
            "severity) VALUES (?,?,?,?,?,?)",
            deviations,
        )


def list_doctrine_contracts(fitting_id: Optional[str] = None, status: Optional[str] = None,
                             fitting_ids: Optional[list[str]] = None) -> list[tuple]:
    """`fitting_id` is the single-fitting filter (fitting_status, etc.).
    `fitting_ids` is the bulk equivalent used by stockpile_rows_for_doctrine
    so N fittings are one query, not N. Empty `fitting_ids` is `[]` and
    opens no connection. Pass one or the other, not both - if both are set,
    `fitting_ids` wins."""
    if fitting_ids is not None:
        if not fitting_ids:
            return []
        ids = list(dict.fromkeys(fitting_ids))
    elif fitting_id is not None:
        ids = [fitting_id]
    else:
        ids = None
    query = f"SELECT {', '.join(_CONTRACT_COLUMNS)} FROM doctrine_contracts WHERE 1=1"
    params: list = []
    if ids is not None:
        query += " AND matched_fitting_id = ANY(?)"
        params.append(ids)
    if status is not None:
        query += " AND validation_status = ?"
        params.append(status)
    query += " ORDER BY synced_at DESC"
    with connect() as conn:
        return conn.execute(query, params).fetchall()


_CONTRACT_HISTORY_COLUMNS = ("contract_id", "source_role", "fitting_id", "fitting_name", "hull_type_id",
                             "title", "price", "acceptor_id", "acceptor_name", "date_issued", "date_completed")


def upsert_doctrine_contract_history(rows: list[tuple]) -> None:
    """GitHub issue #19 - rows matching _CONTRACT_HISTORY_COLUMNS. Upserted
    (never wholesale-replaced, unlike doctrine_contracts' own snapshot) -
    this table is permanent, append-only history: a contract only reaches a
    FINISHED_CONTRACT_STATUSES status once, but ON CONFLICT still updates
    rather than doing nothing, since a later sync might resolve an
    acceptor_name that failed to resolve (e.g. a transient ESI error) the
    first time it was recorded."""
    if not rows:
        return
    set_clause = ", ".join(f"{c}=excluded.{c}" for c in _CONTRACT_HISTORY_COLUMNS if c != "contract_id")
    with connect() as conn:
        conn.executemany(
            f"INSERT INTO doctrine_contract_history ({', '.join(_CONTRACT_HISTORY_COLUMNS)}) "
            f"VALUES ({', '.join('?' for _ in _CONTRACT_HISTORY_COLUMNS)}) "
            f"ON CONFLICT(tenant_id, contract_id) DO UPDATE SET {set_clause}",
            rows,
        )


def doctrine_contract_history_ids(contract_ids: list[int]) -> set[int]:
    """Which of `contract_ids` already have a history row."""
    if not contract_ids:
        return set()
    with connect() as conn:
        rows = conn.execute(
            "SELECT contract_id FROM doctrine_contract_history WHERE contract_id = ANY(?)",
            (list(contract_ids),),
        ).fetchall()
    return {r[0] for r in rows}


# ------------------------------------------------------------- Contract Market (GitHub #428)
_MARKET_CONTRACT_COLUMNS = (
    "contract_id", "source", "issuer_id", "issuer_name", "start_location_id", "system_id",
    "status", "title", "price", "date_issued", "date_expired", "matched_fitting_id",
    "match_score", "validation_status", "scanned_at",
)


def load_doctrine_market_contract_items(contract_id: int) -> list[tuple]:
    """(record_id, type_id, quantity, is_included, is_singleton) for one
    market contract - reused across scans so ESI items are not re-fetched."""
    with connect() as conn:
        return conn.execute(
            "SELECT record_id, type_id, quantity, is_included, is_singleton "
            "FROM doctrine_market_contract_items WHERE contract_id = ?",
            (contract_id,),
        ).fetchall()


def get_doctrine_market_scan() -> Optional[tuple]:
    """(scanned_at, system_id, include_public, include_alliance,
    public_candidates, alliance_candidates, matched, unknown_locations,
    items_pending, items_failed, asks_for_items, alliance_skipped) or None.
    New columns stay at the end so callers that unpack by index keep working."""
    with connect() as conn:
        return conn.execute(
            "SELECT scanned_at, system_id, include_public, include_alliance, "
            "public_candidates, alliance_candidates, matched, unknown_locations, "
            "items_pending, items_failed, asks_for_items, alliance_skipped "
            "FROM doctrine_market_scans"
        ).fetchone()


def load_all_doctrine_market_items() -> dict[int, list]:
    """contract_id -> its stored item rows, for every contract of the last scan.
    The list of a contract never changes, so a scan reuses these instead of
    asking ESI again."""
    from .doctrine.models import ContractItemRow
    with connect() as conn:
        rows = conn.execute(
            "SELECT contract_id, record_id, type_id, quantity, is_included, is_singleton "
            "FROM doctrine_market_contract_items ORDER BY contract_id, record_id"
        ).fetchall()
    out: dict[int, list] = {}
    for contract_id, record_id, type_id, quantity, is_included, is_singleton in rows:
        out.setdefault(int(contract_id), []).append(ContractItemRow(
            int(contract_id), record_id, type_id, quantity, is_included, is_singleton))
    return out


def load_doctrine_market_item_seen_at() -> dict[int, datetime]:
    """contract_id -> when its stored item list was last seen on an open
    contract (the newest row of the list). Kept apart from
    load_all_doctrine_market_items so ContractItemRow stays unchanged."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT contract_id, MAX(seen_at) FROM doctrine_market_contract_items "
            "GROUP BY contract_id"
        ).fetchall()
    return {int(cid): seen for cid, seen in rows}


def _market_item_params(row: tuple) -> tuple:
    """(contract_id, record_id, type_id, quantity, is_included, is_singleton,
    seen_at) - a six-column row has no date yet and gets now() in SQL."""
    return tuple(row[:6]) + ((row[6] if len(row) > 6 else None),)


_MARKET_ITEM_INSERT = (
    "INSERT INTO doctrine_market_contract_items "
    "(contract_id, record_id, type_id, quantity, is_included, is_singleton, seen_at) "
    "VALUES (?,?,?,?,?,?, COALESCE(?, now()))"
)


def list_doctrine_market_contracts() -> list[tuple]:
    """Current Contract Market snapshot rows matching _MARKET_CONTRACT_COLUMNS."""
    with connect() as conn:
        return conn.execute(
            f"SELECT {', '.join(_MARKET_CONTRACT_COLUMNS)} FROM doctrine_market_contracts "
            "ORDER BY matched_fitting_id, price NULLS LAST"
        ).fetchall()


def upsert_doctrine_market_contract_items(items: list[tuple]) -> None:
    """Insert or replace item rows without touching contracts or the scan
    row. A contract's item list never changes, so a scan that aborts after
    some successful fetches can still keep those lists for the next run.
    items: (contract_id, record_id, type_id, quantity, is_included, is_singleton
    [, seen_at]); without seen_at the list is dated now.
    No FK to doctrine_market_contracts - unmatched candidates are stored too."""
    if not items:
        return
    by_contract: dict[int, list[tuple]] = {}
    for row in items:
        by_contract.setdefault(int(row[0]), []).append(row)
    with connect() as conn:
        for cid, rows in by_contract.items():
            conn.execute(
                "DELETE FROM doctrine_market_contract_items WHERE contract_id = ?",
                (cid,),
            )
            conn.executemany(_MARKET_ITEM_INSERT, [_market_item_params(r) for r in rows])


def replace_doctrine_market_snapshot(
    contracts: list[tuple],
    items: list[tuple],
    *,
    scanned_at: str,
    system_id: int,
    include_public: bool,
    include_alliance: bool,
    public_candidates: int,
    alliance_candidates: int,
    matched: int,
    unknown_locations: int = 0,
    items_pending: int = 0,
    items_failed: int = 0,
    asks_for_items: int = 0,
    alliance_skipped: bool = False,
) -> None:
    """Wholesale-replace the Contract Market snapshot for this tenant.

    contracts: rows matching _MARKET_CONTRACT_COLUMNS.
    items: (contract_id, record_id, type_id, quantity, is_included, is_singleton
    [, seen_at]); a carried list passes its old seen_at, without one it is now.
    Never touches doctrine_contracts.
    """
    with connect() as conn:
        conn.execute("DELETE FROM doctrine_market_contract_items")
        conn.execute("DELETE FROM doctrine_market_contracts")
        conn.execute("DELETE FROM doctrine_market_scans")
        conn.execute(
            "INSERT INTO doctrine_market_scans "
            "(scanned_at, system_id, include_public, include_alliance, "
            "public_candidates, alliance_candidates, matched, "
            "unknown_locations, items_pending, items_failed, asks_for_items, "
            "alliance_skipped) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (scanned_at, system_id, include_public, include_alliance,
             public_candidates, alliance_candidates, matched,
             unknown_locations, items_pending, items_failed, asks_for_items,
             alliance_skipped),
        )
        if contracts:
            cols = ", ".join(_MARKET_CONTRACT_COLUMNS)
            placeholders = ", ".join("?" for _ in _MARKET_CONTRACT_COLUMNS)
            conn.executemany(
                f"INSERT INTO doctrine_market_contracts ({cols}) VALUES ({placeholders})",
                contracts,
            )
        if items:
            conn.executemany(_MARKET_ITEM_INSERT, [_market_item_params(r) for r in items])


def load_doctrine_contract_history() -> list[tuple]:
    """Most-recently-completed first; a history row with no date_completed
    at all (shouldn't normally happen - ESI sets it the moment a contract
    finishes - but the field is nullable in ESI's own model) sorts last
    rather than first."""
    with connect() as conn:
        return conn.execute(
            f"SELECT {', '.join(_CONTRACT_HISTORY_COLUMNS)} FROM doctrine_contract_history "
            "ORDER BY date_completed DESC NULLS LAST"
        ).fetchall()


def resolve_sde_type_by_name(name: str) -> Optional[tuple]:
    """Exact, case-insensitive type-name lookup for doctrine/parser.py's
    injected name resolver - (type_id, group_id, category_id, meta_group_id,
    meta_level, type_name), or None. Deliberately exact-only (no fuzzy
    matching in real resolution, ever - see parser.py's own docstring);
    Levenshtein suggestions for a *failed* lookup use list_hull_type_names
    separately, only for the hull-name case."""
    with connect() as conn:
        return conn.execute(
            "SELECT t.type_id, t.group_id, g.category_id, t.meta_group_id, t.meta_level, t.type_name "
            "FROM sde_types t JOIN sde_groups g ON g.group_id = t.group_id "
            "WHERE LOWER(t.type_name) = LOWER(?) LIMIT 1",
            (name,),
        ).fetchone()


def list_hull_type_names() -> list[str]:
    """Every published ship/structure type name - used only to compute a
    Levenshtein "did you mean" suggestion when a fitting's hull name fails
    to resolve (Phase 3 spec A.7)."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT t.type_name FROM sde_types t JOIN sde_groups g ON g.group_id = t.group_id "
            "WHERE g.category_id IN (6, 65) AND t.published = 1"
        ).fetchall()
    return [r[0] for r in rows]


def has_any_doctrine_synced_assets() -> bool:
    """True if the fail-closed accessor returns any asset rows shared with
    doctrine. Distinguishes "no assets at all yet" (never synced, or nothing
    shared with doctrine — gray ampel) from "assets synced, this type just
    isn't in stock" (a real shortfall). Production-only owners do not count:
    sharing, not a second table pair, is what keeps a Doctrine-only tenant
    standalone.
    """
    from .esi_data.access import read_esi
    return bool(read_esi("assets", "doctrine"))


# ------------------------------------------------------------- Special Orders (Production tool)
# One-off build orders, tracked separately from the permanent stock_targets
# list (production/engine.py's plan_special_order) - see docs/
# special_orders_schema.sql. Header/child pair, same CRUD shape as
# doctrines/doctrine_fittings above.

def _insert_special_order_event(conn, order_id: str, event: str,
                                detail: Optional[str] = None) -> None:
    conn.execute(
        "INSERT INTO special_order_events (order_id, event, detail) VALUES (?, ?, ?)",
        (order_id, event, detail),
    )


def create_special_order(note: Optional[str], net_against_stock: bool,
                         include_in_production: bool = False) -> str:
    """Header only — tests/audit use this to seed incomplete rows. Production
    create goes through create_special_order_with_items so items cannot be
    dropped mid-write."""
    with connect() as conn:
        row = conn.execute(
            "INSERT INTO special_orders (note, net_against_stock, include_in_production) "
            "VALUES (?, ?, ?) RETURNING order_id",
            (note, net_against_stock, include_in_production),
        ).fetchone()
        order_id = str(row[0])
        _insert_special_order_event(conn, order_id, "created")
    return order_id


def create_special_order_with_items(note: Optional[str], net_against_stock: bool,
                                    items: list[tuple[int, str, float]],
                                    include_in_production: bool = False) -> str:
    """Header + line items in one transaction (Phase E.2). `items` is
    `(type_id, type_name, quantity)` already pooled and validated. Uses
    batch_session so a failed item insert rolls back the header."""
    with batch_session():
        with connect() as conn:
            row = conn.execute(
                "INSERT INTO special_orders (note, net_against_stock, include_in_production) "
                "VALUES (?, ?, ?) RETURNING order_id",
                (note, net_against_stock, include_in_production),
            ).fetchone()
            order_id = str(row[0])
            for type_id, type_name, quantity in items:
                conn.execute(
                    "INSERT INTO special_order_items (order_id, type_id, type_name, quantity) "
                    "VALUES (?,?,?,?)",
                    (order_id, type_id, type_name, quantity),
                )
            _insert_special_order_event(conn, order_id, "created", f"{len(items)} item(s)")
    return order_id


# include_in_production last so legacy status index (row[3]) stays stable for
# callers that filter on status without unpacking every column.
_SPECIAL_ORDER_COLUMNS = (
    "order_id", "note", "net_against_stock", "status", "created_at", "include_in_production",
)


def list_special_orders() -> list[tuple]:
    """(order_id, note, net_against_stock, status, created_at, include_in_production),
    most-recently-created first."""
    with connect() as conn:
        return conn.execute(
            f"SELECT {', '.join(_SPECIAL_ORDER_COLUMNS)} FROM special_orders ORDER BY created_at DESC"
        ).fetchall()


def get_special_order(order_id: str) -> Optional[tuple]:
    with connect() as conn:
        return conn.execute(
            f"SELECT {', '.join(_SPECIAL_ORDER_COLUMNS)} FROM special_orders WHERE order_id = ?",
            (order_id,),
        ).fetchone()


def update_special_order(order_id: str, updates: dict) -> None:
    """`updates` keys must be a subset of {"note", "net_against_stock",
    "status", "include_in_production"} - caller (production/actions.py's
    do_update_special_order) is responsible for only passing real fields;
    this does no validation of its own (same "thin storage layer" convention
    as storage.update_doctrine)."""
    if not updates:
        return
    cols = ", ".join(f"{k} = ?" for k in updates)
    with connect() as conn:
        conn.execute(f"UPDATE special_orders SET {cols} WHERE order_id = ?", (*updates.values(), order_id))
        # Flags and status carry their new value (e.g.
        # "include_in_production=on"); a note edit only names the field.
        _insert_special_order_event(
            conn, order_id, "updated", ", ".join(
                key if key == "note"
                else f"{key}={'on' if value else 'off'}" if isinstance(value, bool)
                else f"{key}={value}"
                for key, value in sorted(updates.items())),
        )


def delete_special_order(order_id: str) -> None:
    """Deletes the order's own items first - no DB-level ON DELETE CASCADE
    on special_order_items, matching this codebase's explicit-not-implicit
    convention for cross-table deletes (see delete_fitting/
    unmatch_contracts_for_fitting above for the same explicit-ordering
    style). The append-only event log is written first and is not deleted.
    """
    with connect() as conn:
        _insert_special_order_event(conn, order_id, "deleted")
        conn.execute("DELETE FROM special_order_items WHERE order_id = ?", (order_id,))
        conn.execute("DELETE FROM special_orders WHERE order_id = ?", (order_id,))


def upsert_special_order_item(order_id: str, type_id: int, type_name: str, quantity: float) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO special_order_items (order_id, type_id, type_name, quantity) VALUES (?,?,?,?) "
            "ON CONFLICT(tenant_id, order_id, type_id) DO UPDATE SET "
            "type_name=excluded.type_name, quantity=excluded.quantity",
            (order_id, type_id, type_name, quantity),
        )
        _insert_special_order_event(
            conn, order_id, "item_set", f"{type_name} x{quantity:g}",
        )


def remove_special_order_item(order_id: str, type_id: int) -> None:
    """Deletes one line item. Callers must already have checked that the
    order exists and that this type_id is on it — this is a thin DELETE,
    not the ActionError boundary."""
    with connect() as conn:
        conn.execute("DELETE FROM special_order_items WHERE order_id = ? AND type_id = ?", (order_id, type_id))
        _insert_special_order_event(conn, order_id, "item_removed", str(type_id))


def list_special_order_items(order_id: str) -> list[tuple[int, str, float]]:
    """(type_id, type_name, quantity), name-ordered."""
    with connect() as conn:
        return conn.execute(
            "SELECT type_id, type_name, quantity FROM special_order_items WHERE order_id = ? ORDER BY type_name",
            (order_id,),
        ).fetchall()


def list_special_order_events(order_id: Optional[str] = None) -> list[tuple]:
    """(event_id, order_id, event, detail, at), oldest first. `order_id` None
    lists every event visible to the current tenant."""
    with connect() as conn:
        if order_id is None:
            return conn.execute(
                "SELECT event_id, order_id, event, detail, at FROM special_order_events "
                "ORDER BY at, event_id"
            ).fetchall()
        return conn.execute(
            "SELECT event_id, order_id, event, detail, at FROM special_order_events "
            "WHERE order_id = ? ORDER BY at, event_id",
            (order_id,),
        ).fetchall()


def list_all_special_order_item_rows() -> list[tuple[str, int, str, float]]:
    """(order_id, type_id, type_name, quantity) across every order — audit
    only (Phase E.2). Not a second listing API for the UI."""
    with connect() as conn:
        return conn.execute(
            "SELECT order_id, type_id, type_name, quantity FROM special_order_items "
            "ORDER BY order_id, type_name"
        ).fetchall()


def list_integrated_special_order_items() -> list[tuple[str, Optional[str], int, str, float]]:
    """Open orders with include_in_production: (order_id, note, type_id,
    type_name, quantity), oldest order first then type_name. One join — no
    per-header N+1 (SPECIAL_ORDERS_INTEGRATION_PLAN.md D1 / D13)."""
    with connect() as conn:
        return conn.execute(
            "SELECT o.order_id, o.note, i.type_id, i.type_name, i.quantity "
            "FROM special_orders o "
            "JOIN special_order_items i ON i.tenant_id = o.tenant_id AND i.order_id = o.order_id "
            "WHERE o.include_in_production AND o.status = 'open' "
            "ORDER BY o.created_at ASC, o.order_id ASC, i.type_name ASC"
        ).fetchall()


# --------------------------------------------------------------- Portfolio: snapshots
PORTFOLIO_SNAPSHOT_COLUMNS = (
    "trading_realized_profit", "trading_average_margin", "trading_daily_profit_volatility",
    "trading_trade_count", "production_stock_value", "production_stock_targets_configured",
    "combined_value", "total_wealth", "wealth_assets_value", "wealth_wallet_balance",
    "wealth_listed_value", "wealth_contract_value", "wealth_escrow",
    "wealth_in_production_value", "top_positions",
)


def upsert_portfolio_snapshot(snapshot_date: date, values: dict) -> None:
    """One row per tenant per day (PORTFOLIO_REWORK_PLAN.md section 5) - a
    second call on the same day overwrites that same row (including
    `taken_at`) rather than creating a duplicate, so calling this more than
    once a day (scheduler tick + lazy page-load fallback both firing) is
    safe. `values` is expected to carry every column in
    PORTFOLIO_SNAPSHOT_COLUMNS - a missing key raises KeyError rather than
    silently writing NULL/0 for a figure the caller forgot."""
    row = tuple(
        Jsonb(values[col]) if col == "top_positions" and values[col] is not None else values[col]
        for col in PORTFOLIO_SNAPSHOT_COLUMNS
    )
    with connect() as conn:
        conn.execute(
            "INSERT INTO portfolio_snapshots (snapshot_date, " + ", ".join(PORTFOLIO_SNAPSHOT_COLUMNS) + ", taken_at) "
            "VALUES (?, " + ", ".join(["?"] * len(PORTFOLIO_SNAPSHOT_COLUMNS)) + ", now()) "
            "ON CONFLICT (tenant_id, snapshot_date) DO UPDATE SET "
            + ", ".join(f"{col}=excluded.{col}" for col in PORTFOLIO_SNAPSHOT_COLUMNS)
            + ", taken_at=excluded.taken_at",
            (snapshot_date, *row),
        )


def load_portfolio_snapshots(since: Optional[date] = None) -> list[tuple]:
    """(snapshot_date, *PORTFOLIO_SNAPSHOT_COLUMNS), oldest first. `since`
    omitted returns every snapshot this tenant has ever taken (unbounded
    retention - decision in the plan) - the frontend's range buttons drive
    this query rather than filtering client-side against a potentially
    large result."""
    cols = ", ".join(PORTFOLIO_SNAPSHOT_COLUMNS)
    with connect() as conn:
        if since is None:
            return conn.execute(
                f"SELECT snapshot_date, {cols} FROM portfolio_snapshots ORDER BY snapshot_date"
            ).fetchall()
        return conn.execute(
            f"SELECT snapshot_date, {cols} FROM portfolio_snapshots "
            "WHERE snapshot_date >= ? ORDER BY snapshot_date",
            (since,),
        ).fetchall()


def latest_portfolio_snapshot_date() -> Optional[date]:
    """None if this tenant has never taken a snapshot."""
    with connect() as conn:
        row = conn.execute("SELECT MAX(snapshot_date) FROM portfolio_snapshots").fetchone()
    return row[0] if row and row[0] is not None else None


def upsert_manual_item_price(type_id: int, type_name: str, price: float) -> None:
    """Registers/updates a manual price for `type_id` - used only by
    Portfolio's Total Wealth calculation when Goonmetrics has no quote
    (PORTFOLIO_REWORK_PLAN.md section 7)."""
    with connect() as conn:
        conn.execute(
            "INSERT INTO manual_item_prices (type_id, type_name, price, updated_at) VALUES (?,?,?,now()) "
            "ON CONFLICT(tenant_id, type_id) DO UPDATE SET "
            "type_name=excluded.type_name, price=excluded.price, updated_at=excluded.updated_at",
            (type_id, type_name, price),
        )


def load_manual_item_prices() -> dict[int, float]:
    with connect() as conn:
        rows = conn.execute("SELECT type_id, price FROM manual_item_prices").fetchall()
    return {r[0]: r[1] for r in rows}


def list_manual_item_prices() -> list[tuple]:
    """Returns [(type_id, type_name, price, updated_at), ...], name-ordered -
    for the Manual Prices table on the Portfolio page. `updated_at` is
    always a string (isoformat), same conversion as
    newest_esi_freshness_success_at above - the API schema declares it as
    `str`, not a raw driver-specific datetime."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT type_id, type_name, price, updated_at FROM manual_item_prices ORDER BY type_name"
        ).fetchall()
    return [
        (type_id, type_name, price, ts.isoformat() if hasattr(ts, "isoformat") else str(ts))
        for type_id, type_name, price, ts in rows
    ]


def delete_manual_item_price(type_id: int) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM manual_item_prices WHERE type_id = ?", (type_id,))




# --------------------------------------- Discord alerts (CLAUDE.md "Discord alerts")
def get_alert_destination() -> Optional[str]:
    """This tenant's linked Discord user id, or None."""
    with connect() as conn:
        row = conn.execute("SELECT discord_user_id FROM alert_destinations").fetchone()
    return str(row[0]) if row else None


def get_alert_destination_linked_at() -> Optional[datetime]:
    """When this tenant's Discord destination was (last) linked, or None."""
    with connect() as conn:
        row = conn.execute("SELECT linked_at FROM alert_destinations").fetchone()
    return row[0] if row else None


def set_alert_destination(discord_user_id: str) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO alert_destinations (discord_user_id) VALUES (?) "
            "ON CONFLICT (tenant_id) DO UPDATE SET discord_user_id = excluded.discord_user_id, linked_at = now()",
            (discord_user_id,),
        )


def delete_alert_destination() -> bool:
    """Unlink Discord. Also switches every subscription off: an opt-in without
    a destination could never be delivered, and must not silently resume if a
    different account is linked later."""
    with connect() as conn:
        conn.execute("UPDATE alert_subscriptions SET enabled = FALSE, updated_at = now() WHERE enabled")
        return conn.execute("DELETE FROM alert_destinations").rowcount > 0


def list_alert_subscriptions() -> list[tuple]:
    """`(character_id, alert_type, enabled, include_content, lead_hours)`."""
    with connect() as conn:
        return conn.execute(
            "SELECT character_id, alert_type, enabled, include_content, lead_hours "
            "FROM alert_subscriptions ORDER BY character_id, alert_type"
        ).fetchall()


def get_alert_subscription(character_id: int, alert_type: str) -> Optional[tuple]:
    """`(enabled, include_content, lead_hours)` or None (never opted in)."""
    with connect() as conn:
        return conn.execute(
            "SELECT enabled, include_content, lead_hours FROM alert_subscriptions "
            "WHERE character_id = ? AND alert_type = ?", (character_id, alert_type),
        ).fetchone()


def upsert_alert_subscription(character_id: int, alert_type: str, enabled: bool,
                              include_content: bool, lead_hours: int) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO alert_subscriptions (character_id, alert_type, enabled, include_content, lead_hours) "
            "VALUES (?,?,?,?,?) ON CONFLICT (tenant_id, character_id, alert_type) DO UPDATE SET "
            "enabled = excluded.enabled, include_content = excluded.include_content, "
            "lead_hours = excluded.lead_hours, updated_at = now()",
            (character_id, alert_type, enabled, include_content, lead_hours),
        )


_CONTRACT_FILTER_COLUMNS = (
    "contract_min_interval_minutes", "contract_notify_finished", "contract_notify_expired",
    "contract_doctrine_only", "contract_sold_out_only",
)


def list_contract_alert_filters() -> dict[int, tuple]:
    """`{character_id: (min_interval_minutes, notify_finished, notify_expired,
    doctrine_only, sold_out_only)}` of every contract_status subscription."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT character_id, " + ", ".join(_CONTRACT_FILTER_COLUMNS) + " FROM alert_subscriptions "
            "WHERE alert_type = 'contract_status'"
        ).fetchall()
    return {int(r[0]): tuple(r[1:]) for r in rows}


def get_contract_alert_filters(character_id: int) -> Optional[tuple]:
    """Same tuple as `list_contract_alert_filters`, or None (never opted in)."""
    with connect() as conn:
        row = conn.execute(
            "SELECT " + ", ".join(_CONTRACT_FILTER_COLUMNS) + " FROM alert_subscriptions "
            "WHERE character_id = ? AND alert_type = 'contract_status'", (character_id,),
        ).fetchone()
    return tuple(row) if row else None


def set_contract_alert_filters(character_id: int, min_interval_minutes: Optional[int], notify_finished: bool,
                               notify_expired: bool, doctrine_only: bool, sold_out_only: bool) -> None:
    """Store the filters on the character's contract_status row (created
    switched off when it does not exist yet)."""
    with connect() as conn:
        conn.execute(
            "INSERT INTO alert_subscriptions (character_id, alert_type, " + ", ".join(_CONTRACT_FILTER_COLUMNS)
            + ") VALUES (?, 'contract_status', ?,?,?,?,?) ON CONFLICT (tenant_id, character_id, alert_type) "
            "DO UPDATE SET " + ", ".join(f"{c} = excluded.{c}" for c in _CONTRACT_FILTER_COLUMNS)
            + ", updated_at = now()",
            (character_id, min_interval_minutes, notify_finished, notify_expired, doctrine_only, sold_out_only),
        )


def delete_alert_data_for_character(character_id: int) -> None:
    """Drop subscriptions and dedupe state of a character (removed owner)."""
    with connect() as conn:
        conn.execute("DELETE FROM alert_subscriptions WHERE character_id = ?", (character_id,))
        conn.execute("DELETE FROM alert_state WHERE character_id = ?", (character_id,))
        conn.execute("DELETE FROM pi_alert_state WHERE character_id = ?", (character_id,))
        conn.execute("DELETE FROM contract_alert_state WHERE character_id = ?", (character_id,))


def get_alert_state(character_id: int, alert_type: str) -> Optional[tuple]:
    """`(last_seen_mail_id, last_key, last_sent_at, last_attempt_at)` or None."""
    with connect() as conn:
        return conn.execute(
            "SELECT last_seen_mail_id, last_key, last_sent_at, last_attempt_at FROM alert_state "
            "WHERE character_id = ? AND alert_type = ?", (character_id, alert_type),
        ).fetchone()


def save_alert_state(character_id: int, alert_type: str, *, last_seen_mail_id: Optional[int] = None,
                     last_key: Optional[str] = None, sent: bool = False,
                     at: Optional[datetime] = None) -> None:
    """Record an attempt at `at` (default now); `sent=True` also stamps
    `last_sent_at`. A None `last_seen_mail_id`/`last_key` keeps the stored
    value, so a failed send can note the attempt without advancing the dedupe
    cursor."""
    at = at or datetime.now(timezone.utc)
    with connect() as conn:
        conn.execute(
            "INSERT INTO alert_state (character_id, alert_type, last_seen_mail_id, last_key, last_sent_at, "
            "last_attempt_at) VALUES (?,?,?,?, CASE WHEN ? THEN ?::timestamptz END, ?) "
            "ON CONFLICT (tenant_id, character_id, alert_type) DO UPDATE SET "
            "last_seen_mail_id = COALESCE(excluded.last_seen_mail_id, alert_state.last_seen_mail_id), "
            "last_key = COALESCE(excluded.last_key, alert_state.last_key), "
            "last_sent_at = COALESCE(excluded.last_sent_at, alert_state.last_sent_at), "
            "last_attempt_at = excluded.last_attempt_at",
            (character_id, alert_type, last_seen_mail_id, last_key, sent, at, at),
        )


def reset_alert_state(character_id: int, alert_type: str) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM alert_state WHERE character_id = ? AND alert_type = ?", (character_id, alert_type))


def tenant_registry_suspension(tenant_id: str) -> Optional[bool]:
    """`access_suspended` of the tenant's registry entry, or None when the
    tenant has no registered character (removed user, orphaned tenant)."""
    with connect_unscoped() as conn:
        row = conn.execute(
            "SELECT access_suspended FROM tenant_registry_entries WHERE tenant_id = ?", (tenant_id,),
        ).fetchone()
    return None if row is None else bool(row[0])


# ===================================================== PI tool (docs/PI_PLAN.md)
# SDE reads (global tables, no RLS - but still through connect(), which needs
# an ambient tenant like every other storage call).

def load_pi_static_rows() -> dict[str, list[tuple]]:
    """Everything pi.static.StaticData is built from, one query per table.
    `types` covers every type the PI tables mention (commodities, structures,
    links) with name, group, category and volume."""
    with connect() as conn:
        schematics = conn.execute(
            "SELECT schematic_id, name, cycle_seconds FROM sde_pi_schematics"
        ).fetchall()
        schematic_types = conn.execute(
            "SELECT schematic_id, type_id, quantity, is_input FROM sde_pi_schematic_types"
        ).fetchall()
        schematic_pins = conn.execute(
            "SELECT schematic_id, pin_type_id FROM sde_pi_schematic_pins"
        ).fetchall()
        attributes = conn.execute(
            "SELECT type_id, attribute_id, value FROM sde_pi_type_attributes"
        ).fetchall()
        types = conn.execute(
            "SELECT t.type_id, t.type_name, t.group_id, g.category_id, t.volume "
            "FROM sde_types t LEFT JOIN sde_groups g ON g.group_id = t.group_id "
            "WHERE t.type_id IN (SELECT type_id FROM sde_pi_type_attributes "
            "                    UNION SELECT type_id FROM sde_pi_schematic_types "
            "                    UNION SELECT pin_type_id FROM sde_pi_schematic_pins)"
        ).fetchall()
    return {
        "schematics": [tuple(r) for r in schematics],
        "schematic_types": [tuple(r) for r in schematic_types],
        "schematic_pins": [tuple(r) for r in schematic_pins],
        "attributes": [tuple(r) for r in attributes],
        "types": [tuple(r) for r in types],
    }


def pi_planets_in_system(solar_system_id: int) -> list[tuple]:
    """(planet_id, planet_name, type_id, radius_km) of every PI planet in the
    system, ordered by name (= celestial order)."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT planet_id, planet_name, type_id, radius_km FROM sde_pi_planets "
            "WHERE solar_system_id = ? ORDER BY planet_name, planet_id",
            (int(solar_system_id),),
        ).fetchall()
    return [tuple(r) for r in rows]


def get_pi_planet(planet_id: int) -> Optional[tuple]:
    """(planet_id, planet_name, solar_system_id, type_id, radius_km) or None."""
    with connect() as conn:
        row = conn.execute(
            "SELECT planet_id, planet_name, solar_system_id, type_id, radius_km FROM sde_pi_planets "
            "WHERE planet_id = ?",
            (int(planet_id),),
        ).fetchone()
    return tuple(row) if row else None


def pi_planet_radius_medians() -> dict[int, float]:
    """Median radius (km) per PI planet type - the Planner's default radius
    for a planet type without a concrete planet."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT type_id, percentile_cont(0.5) WITHIN GROUP (ORDER BY radius_km) "
            "FROM sde_pi_planets GROUP BY type_id"
        ).fetchall()
    return {int(r[0]): float(r[1]) for r in rows}


def get_solar_system(solar_system_id: int) -> Optional[tuple]:
    """(solar_system_id, name, security, region_id) from the SDE, or None."""
    with connect() as conn:
        row = conn.execute(
            "SELECT solar_system_id, solar_system_name, security, region_id FROM sde_solar_systems "
            "WHERE solar_system_id = ?",
            (int(solar_system_id),),
        ).fetchone()
    return tuple(row) if row else None


def search_pi_systems(query: str, limit: int = 20) -> list[tuple]:
    """(solar_system_id, name, security, region_id, planet_count) for systems
    whose name contains `query` and that have at least one PI planet. Exact
    and prefix matches first."""
    q = (query or "").strip()
    if not q:
        return []
    with connect() as conn:
        rows = conn.execute(
            "SELECT s.solar_system_id, s.solar_system_name, s.security, s.region_id, COUNT(p.planet_id) "
            "FROM sde_solar_systems s JOIN sde_pi_planets p ON p.solar_system_id = s.solar_system_id "
            "WHERE s.solar_system_name ILIKE ? "
            "GROUP BY s.solar_system_id, s.solar_system_name, s.security, s.region_id "
            "ORDER BY (lower(s.solar_system_name) = lower(?)) DESC, "
            "         (s.solar_system_name ILIKE ?) DESC, s.solar_system_name "
            "LIMIT ?",
            (f"%{q}%", q, f"{q}%", int(limit)),
        ).fetchall()
    return [tuple(r) for r in rows]


# PI saved plans (D6) - per tenant, RLS.
_PI_PLAN_COLUMNS = (
    "plan_id, name, planet_id, planet_type_id, radius_km, character_id, design, owner_tax_rate, "
    "freight_per_m3, yield_override, notes, created_at, updated_at"
)


def _pi_plan_row(r) -> dict:
    design = r[6]
    return {
        "plan_id": int(r[0]), "name": r[1], "planet_id": r[2], "planet_type_id": int(r[3]),
        "radius_km": float(r[4]), "character_id": r[5], "design": design,
        "owner_tax_rate": r[7], "freight_per_m3": r[8], "yield_override": r[9], "notes": r[10],
        "created_at": r[11].isoformat() if r[11] else None,
        "updated_at": r[12].isoformat() if r[12] else None,
    }


def list_pi_plans() -> list[dict]:
    with connect() as conn:
        rows = conn.execute(f"SELECT {_PI_PLAN_COLUMNS} FROM pi_plans ORDER BY name, plan_id").fetchall()
    return [_pi_plan_row(r) for r in rows]


def get_pi_plan(plan_id: int) -> Optional[dict]:
    with connect() as conn:
        row = conn.execute(f"SELECT {_PI_PLAN_COLUMNS} FROM pi_plans WHERE plan_id = ?", (int(plan_id),)).fetchone()
    return _pi_plan_row(row) if row else None


def save_pi_plan(plan: dict, plan_id: Optional[int] = None) -> int:
    """Insert (plan_id None) or update; returns the plan id."""
    values = (
        plan["name"], plan.get("planet_id"), int(plan["planet_type_id"]), float(plan["radius_km"]),
        plan.get("character_id"), Jsonb(plan["design"]), plan.get("owner_tax_rate"),
        plan.get("freight_per_m3"), plan.get("yield_override"), plan.get("notes"),
    )
    with connect() as conn:
        if plan_id is None:
            row = conn.execute(
                "INSERT INTO pi_plans (name, planet_id, planet_type_id, radius_km, character_id, design, "
                "owner_tax_rate, freight_per_m3, yield_override, notes) VALUES (?,?,?,?,?,?,?,?,?,?) "
                "RETURNING plan_id",
                values,
            ).fetchone()
            return int(row[0])
        cur = conn.execute(
            "UPDATE pi_plans SET name = ?, planet_id = ?, planet_type_id = ?, radius_km = ?, character_id = ?, "
            "design = ?, owner_tax_rate = ?, freight_per_m3 = ?, yield_override = ?, notes = ?, "
            "updated_at = now() WHERE plan_id = ?",
            values + (int(plan_id),),
        )
        if cur.rowcount == 0:
            raise KeyError(plan_id)
        return int(plan_id)


def delete_pi_plan(plan_id: int) -> bool:
    with connect() as conn:
        cur = conn.execute("DELETE FROM pi_plans WHERE plan_id = ?", (int(plan_id),))
        return cur.rowcount > 0


# PI template library - per tenant, RLS.
_PI_TEMPLATE_COLUMNS = "template_id, name, comment, planet_type_id, cc_level, diameter_km, template, source, created_at"


def _pi_template_row(r, with_template: bool = True) -> dict:
    d = {
        "template_id": int(r[0]), "name": r[1], "comment": r[2], "planet_type_id": r[3],
        "cc_level": r[4], "diameter_km": r[5], "source": r[7],
        "created_at": r[8].isoformat() if r[8] else None,
    }
    if with_template:
        d["template"] = r[6]
    return d


def list_pi_templates() -> list[dict]:
    with connect() as conn:
        rows = conn.execute(f"SELECT {_PI_TEMPLATE_COLUMNS} FROM pi_templates ORDER BY name, template_id").fetchall()
    return [_pi_template_row(r, with_template=False) for r in rows]


def get_pi_template(template_id: int) -> Optional[dict]:
    with connect() as conn:
        row = conn.execute(f"SELECT {_PI_TEMPLATE_COLUMNS} FROM pi_templates WHERE template_id = ?",
                           (int(template_id),)).fetchone()
    return _pi_template_row(row) if row else None


def save_pi_template(name: str, comment: Optional[str], planet_type_id: Optional[int], cc_level: Optional[int],
                     diameter_km: Optional[float], template: dict, source: str,
                     template_id: Optional[int] = None) -> int:
    values = (name, comment, planet_type_id, cc_level, diameter_km, Jsonb(template), source)
    with connect() as conn:
        if template_id is None:
            row = conn.execute(
                "INSERT INTO pi_templates (name, comment, planet_type_id, cc_level, diameter_km, template, source) "
                "VALUES (?,?,?,?,?,?,?) RETURNING template_id",
                values,
            ).fetchone()
            return int(row[0])
        cur = conn.execute(
            "UPDATE pi_templates SET name = ?, comment = ?, planet_type_id = ?, cc_level = ?, diameter_km = ?, "
            "template = ?, source = ? WHERE template_id = ?",
            values + (int(template_id),),
        )
        if cur.rowcount == 0:
            raise KeyError(template_id)
        return int(template_id)


def delete_pi_template(template_id: int) -> bool:
    with connect() as conn:
        cur = conn.execute("DELETE FROM pi_templates WHERE template_id = ?", (int(template_id),))
        return cur.rowcount > 0


# PI colonies (ESI `planets` snapshot), calibration samples and alert state.
def replace_character_pi_colonies(character_id: int, rows: list[tuple]) -> None:
    """Replaces one character's colonies. `rows`: [(planet_id, planet_type,
    solar_system_id, upgrade_level, num_pins, last_update, layout_dict), ...]
    where `layout_dict` is the raw ESI planet detail {pins, links, routes}."""
    with connect() as conn:
        conn.execute("DELETE FROM character_pi_colonies WHERE owner_character_id = ?", (character_id,))
        if rows:
            conn.executemany(
                "INSERT INTO character_pi_colonies (owner_character_id, planet_id, planet_type, solar_system_id, "
                "upgrade_level, num_pins, last_update, layout) VALUES (?,?,?,?,?,?,?,?)",
                [(character_id, int(r[0]), r[1], r[2], r[3], r[4], r[5], Jsonb(r[6])) for r in rows],
            )


def load_character_pi_colonies(character_ids: list[int]) -> list[tuple]:
    """`(owner_character_id, planet_id, planet_type, solar_system_id,
    upgrade_level, num_pins, last_update, layout)`; `last_update` as an ISO
    string, `layout` the raw ESI detail dict."""
    if not character_ids:
        return []
    placeholders = ",".join("?" * len(character_ids))
    with connect() as conn:
        rows = conn.execute(
            "SELECT owner_character_id, planet_id, planet_type, solar_system_id, upgrade_level, num_pins, "
            "last_update, layout FROM character_pi_colonies "
            f"WHERE owner_character_id IN ({placeholders}) ORDER BY owner_character_id, planet_id",
            character_ids,
        ).fetchall()
    return [
        tuple(v.isoformat() if hasattr(v, "isoformat") else v for v in row) for row in rows
    ]


def upsert_pi_yield_samples(rows: list[dict]) -> None:
    """`rows`: dicts with character_id, planet_id, pin_id, install_time,
    p0_type_id, planet_type_id, security, heads, program_hours,
    per_head_per_hour. An existing (character, pin, install_time) is updated."""
    if not rows:
        return
    with connect() as conn:
        conn.executemany(
            "INSERT INTO pi_yield_samples (character_id, planet_id, pin_id, install_time, p0_type_id, "
            "planet_type_id, security, heads, program_hours, per_head_per_hour) VALUES (?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT (tenant_id, character_id, pin_id, install_time) DO UPDATE SET "
            "planet_id = excluded.planet_id, p0_type_id = excluded.p0_type_id, "
            "planet_type_id = excluded.planet_type_id, security = excluded.security, heads = excluded.heads, "
            "program_hours = excluded.program_hours, per_head_per_hour = excluded.per_head_per_hour, "
            "sampled_at = now()",
            [(int(r["character_id"]), int(r["planet_id"]), int(r["pin_id"]), r["install_time"],
              int(r["p0_type_id"]), int(r["planet_type_id"]), r.get("security"), int(r["heads"]),
              float(r["program_hours"]), float(r["per_head_per_hour"])) for r in rows],
        )


def list_pi_yield_samples() -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT character_id, planet_id, pin_id, install_time, p0_type_id, planet_type_id, security, heads, "
            "program_hours, per_head_per_hour FROM pi_yield_samples ORDER BY character_id, pin_id, install_time"
        ).fetchall()
    return [
        {"character_id": int(r[0]), "planet_id": int(r[1]), "pin_id": int(r[2]), "install_time": r[3],
         "p0_type_id": int(r[4]), "planet_type_id": int(r[5]), "security": r[6], "heads": int(r[7]),
         "program_hours": float(r[8]), "per_head_per_hour": float(r[9])}
        for r in rows
    ]


def get_pi_alert_states(character_id: int) -> dict[tuple[int, str], tuple]:
    """{(planet_id, alert_type): (last_key, last_sent_at)} of one character."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT planet_id, alert_type, last_key, last_sent_at FROM pi_alert_state WHERE character_id = ?",
            (character_id,),
        ).fetchall()
    return {(int(r[0]), r[1]): (r[2], r[3]) for r in rows}


def set_pi_alert_state(character_id: int, planet_id: int, alert_type: str, last_key: str,
                       at: Optional[datetime] = None) -> None:
    at = at or datetime.now(timezone.utc)
    with connect() as conn:
        conn.execute(
            "INSERT INTO pi_alert_state (character_id, planet_id, alert_type, last_key, last_sent_at) "
            "VALUES (?,?,?,?,?) ON CONFLICT (tenant_id, character_id, planet_id, alert_type) DO UPDATE SET "
            "last_key = excluded.last_key, last_sent_at = excluded.last_sent_at",
            (character_id, int(planet_id), alert_type, last_key, at),
        )


def reset_pi_alert_state(character_id: int, alert_type: str) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM pi_alert_state WHERE character_id = ? AND alert_type = ?",
                     (character_id, alert_type))


def seen_contract_alerts(character_id: int) -> set[tuple[int, str]]:
    """`(contract_id, event)` pairs already announced (or part of the opt-in
    baseline) for one character."""
    with connect() as conn:
        rows = conn.execute("SELECT contract_id, event FROM contract_alert_state WHERE character_id = ?",
                            (character_id,)).fetchall()
    return {(int(r[0]), r[1]) for r in rows}


def mark_contract_alerts(character_id: int, events: Iterable[tuple[int, str]],
                         at: Optional[datetime] = None) -> None:
    rows = [(character_id, int(cid), event, at or datetime.now(timezone.utc)) for cid, event in events]
    if not rows:
        return
    with connect() as conn:
        conn.executemany(
            "INSERT INTO contract_alert_state (character_id, contract_id, event, seen_at) VALUES (?,?,?,?) "
            "ON CONFLICT (tenant_id, character_id, contract_id, event) DO NOTHING", rows,
        )


def prune_contract_alerts(character_id: int, before: datetime) -> None:
    """ESI lists finished contracts for 30 days; older dedupe rows can go."""
    with connect() as conn:
        conn.execute("DELETE FROM contract_alert_state WHERE character_id = ? AND seen_at < ?",
                     (character_id, before))


def reset_contract_alert_state(character_id: int) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM contract_alert_state WHERE character_id = ?", (character_id,))
