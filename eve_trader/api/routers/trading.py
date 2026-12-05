"""Trading tool routes - thin wrappers around eve_trader/actions.py (do_*) and
eve_trader/storage.py (reads the old Streamlit page did directly). No business
logic here - see actions.py/storage.py for that."""
from __future__ import annotations

from datetime import timedelta
from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from .. import schemas
from ..partial import partial_model
from ... import actions, storage, timeutil
from ...esi_data import actions as esi_actions
from ...actions import ActionError
from ...config import TRADING_CONFIG
from ...trade_realized import actions as trade_realized_actions

router = APIRouter()


def _wrap(fn, **kwargs):
    try:
        return fn(**kwargs)
    except actions.ConflictError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except ActionError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


# ------------------------------------------------------------------- reads
@router.get("/shortlist/snapshot", response_model=list[schemas.ShortlistRow])
def get_shortlist_snapshot():
    df = storage.latest_snapshot()
    records = schemas.records(df)
    days_remaining = actions.shortlist_skip_deactivation_days()
    for r in records:
        r["days_until_deactivation"] = days_remaining.get(r.get("item_id"))
    return [schemas.ShortlistRow(**r) for r in records]


@router.get("/shortlist/items", response_model=list[schemas.ShortlistItem])
def get_shortlist_items():
    return storage.load_shortlist()


@router.get("/shortlist/trends", response_model=dict[int, schemas.MarginTrend])
def get_shortlist_trends():
    return _wrap(actions.do_shortlist_trends)


@router.get("/candidates/universe", response_model=list[schemas.Candidate])
def get_candidate_universe():
    df = storage.read_table("candidate_universe")
    return [schemas.Candidate(**r) for r in schemas.records(df)]


@router.get("/candidates/focused", response_model=list[schemas.Candidate])
def get_focused_candidates():
    df = storage.read_table("focused_candidates")
    return [schemas.Candidate(**r) for r in schemas.records(df)]


@router.get("/candidates/new", response_model=list[schemas.NewCandidateResult])
def get_new_candidates():
    df = storage.read_latest_new_candidates()
    if df.empty:
        return []
    latest = df.rename(columns={"add_flag": "add"})
    return [schemas.NewCandidateResult(**r) for r in schemas.records(latest)]


@router.get("/history/type-ids")
def get_history_type_ids():
    # Must be registered before /history/{type_id} - Starlette matches routes
    # in registration order, so the dynamic route would otherwise swallow
    # this literal path and fail trying to parse "type-ids" as an int.
    #
    # T3-03 (business-logic audit follow-up, 2026-09-26): scoped to this
    # tenant's own shortlist/candidate_universe items - the shared
    # goonmetrics_history cache's *full* type_id set used to be listed here
    # unfiltered, leaking which items *other* tenants had ever researched
    # (see storage.goonmetrics_history_type_ids_for_tenant's own docstring).
    type_ids = sorted(storage.goonmetrics_history_type_ids_for_tenant())
    if not type_ids:
        return []
    names = storage.sde_type_names(type_ids)
    # Falls back to the bare type_id (stringified) when the local SDE cache
    # has no row for it - e.g. a type_id from before the last Refresh SDE,
    # or one outside the published/market-grouped subset sde_type_names
    # covers. Still pickable, just unlabeled, rather than missing entirely.
    return [{"type_id": t, "type_name": names.get(t, str(t))} for t in type_ids]


SPARKLINE_MAX_IDS = 200
SPARKLINE_DAYS = 30


@router.get("/history/sparklines")
def get_history_sparklines(type_ids: str = ""):
    # Registered before /history/{type_id}, same reason as /history/type-ids.
    # Only the ids the table currently shows are requested (capped), and rows
    # are selected by calendar date (last 30 days before today), not "last N
    # stored rows", so stale data shows up as missing instead of as a trend.
    try:
        ids = sorted({int(t) for t in type_ids.split(",") if t.strip()})
    except ValueError:
        raise HTTPException(status_code=400, detail="type_ids must be a comma-separated list of integers.") from None
    if len(ids) > SPARKLINE_MAX_IDS:
        raise HTTPException(status_code=400, detail=f"At most {SPARKLINE_MAX_IDS} type_ids per request.")
    since = (timeutil.utc_today() - timedelta(days=SPARKLINE_DAYS)).isoformat()
    hub = storage.read_goonmetrics_avg_prices_since(TRADING_CONFIG.jita_region_id, ids, since)
    ref = storage.read_goonmetrics_avg_prices_since(TRADING_CONFIG.reference_region_id, ids, since)
    return {
        str(t): {"hub": [list(p) for p in hub.get(t, [])], "ref": [list(p) for p in ref.get(t, [])]}
        for t in ids
    }


@router.get("/history/{type_id}")
def get_price_history(type_id: int):
    # goonmetrics_history holds the buy hub's region and the reference
    # region side by side; returned as two separate series so a chart never
    # zigzags between two price levels. One indexed query per region.
    hub_region_id = TRADING_CONFIG.jita_region_id
    reference_region_id = TRADING_CONFIG.reference_region_id
    return {
        "hub_region_id": hub_region_id,
        "reference_region_id": reference_region_id,
        "hub": storage.read_goonmetrics_history(hub_region_id, type_id),
        "reference": storage.read_goonmetrics_history(reference_region_id, type_id),
    }


class TradingSettings(BaseModel):
    import_cost_per_m3: float
    structure_sell_haircut: float
    jita_buy_broker_fee: float
    fee_skill_character_id: Optional[int] = None
    min_profit_threshold: float
    min_margin_threshold: float
    skip_grace_period_days: int
    enforce_shortlist_cap: bool
    max_active_shortlist_items: int
    max_shortlist_growth_per_run: int
    min_hit_rate: float
    min_avg_movement: float
    min_paired_days: int = 5
    excluded_path_prefixes: list[str]
    safe_mode_max_ids: int
    lookback_days: int
    jita_region_id: int
    reference_region_id: int
    structure_id: Optional[int] = None
    structure_market_slug: Optional[str] = None
    buyer_character_name: Optional[str] = None
    seller_character_name: Optional[str] = None
    esi_frequent_interval_hours: float = 1.0
    esi_normal_interval_hours: float = 6.0
    esi_rare_interval_hours: float = 24.0
    esi_stale_clear_multiples: float = 3.0
    # Was previously reachable only via a direct tenant_settings write (no UI,
    # no route) - see CLAUDE.md's Scheduler section. This tenant's own switch;
    # it is also a no-op unless the Default tenant's own copy is on too
    # (scheduler.py's master switch), which the UI text below spells out.
    scheduler_enabled: bool = False


@router.get("/settings", response_model=TradingSettings)
def get_settings():
    return TradingSettings(**{f: getattr(TRADING_CONFIG, f) for f in TradingSettings.model_fields})


TradingSettingsUpdate = partial_model(TradingSettings, "TradingSettingsUpdate")


@router.post("/settings")
def update_settings(updates: TradingSettingsUpdate):  # type: ignore[valid-type]
    return _wrap(actions.do_update_settings, updates=updates.model_dump(exclude_unset=True))


@router.get("/fee-suggestions")
def get_fee_suggestions():
    """Suggested buy broker fee: standing buy order from the chosen
    character's skills and standings, and the wallet's observed buy quote.
    Never applied automatically."""
    return _wrap(actions.do_get_fee_suggestions)


@router.get("/esi/sync-time")
def get_esi_sync_time():
    return {"synced_at": storage.get_esi_sync_time("trading")}


@router.get("/esi/kind-sync-times")
def get_esi_kind_sync_times():
    # Per data kind, from esi_freshness - no live ESI.
    return _wrap(esi_actions.do_tool_kind_sync_times, tool_key="trading")


@router.get("/kpis")
def get_kpis():
    snap = storage.latest_snapshot()
    shortlist_items = storage.load_shortlist()
    new_candidates_df = storage.read_latest_new_candidates()
    import_count = int((snap["decision"] == "Import").sum()) if not snap.empty else 0
    own_orders_count = int(snap["own_orders_remaining"].gt(0).sum()) if not snap.empty else 0
    recommended_count = int(new_candidates_df["add_flag"].sum()) if not new_candidates_df.empty else 0
    return {
        "shortlist_count": len(shortlist_items),
        "import_candidates": import_count,
        "own_sell_orders": own_orders_count,
        "new_recommendations": recommended_count,
    }


# ------------------------------------------------------------------ actions
@router.post("/universe/build")
def build_universe():
    return _wrap(actions.do_build_universe)


@router.post("/universe/focus")
def build_focused():
    return _wrap(actions.do_build_focused)


@router.post("/candidates/find-new")
def find_new_candidates(safe: bool = True):
    return _wrap(actions.do_find_new_candidates, safe=safe)


@router.post("/shortlist/add-new")
def add_to_shortlist():
    return _wrap(actions.do_add_to_shortlist)


@router.post("/shortlist/refresh")
def refresh_shortlist():
    """Starts Refresh Shortlist as a background job and returns immediately
    ({run_id, status: running}). Poll GET /candidates/refresh-and-prune/status
    for progress; a second start while any Trading job is running is HTTP 409.
    Empty shortlist is still HTTP 400 (fail-fast, no pipeline_runs row)."""
    return _wrap(actions.do_start_refresh_shortlist)


@router.post("/shortlist/recategorize")
def recategorize_shortlist():
    return _wrap(actions.do_recategorize_shortlist)


@router.post("/candidates/refresh-and-prune")
def refresh_and_prune_candidates(safe: bool = True):
    """Starts Search + Add + Clean Up as a background job and returns
    immediately ({run_id, status: running}). Poll GET .../status for
    progress; a second start while any Trading job is running is HTTP 409."""
    return _wrap(actions.do_start_refresh_and_prune, safe=safe)


@router.get("/candidates/refresh-and-prune/status")
def refresh_and_prune_status():
    """Currently-running Trading job for this tenant (Refresh Shortlist,
    Search + Add + Clean Up, or Run Complete Pipeline), else the latest
    finished one. One poller - the three jobs share a lock."""
    return _wrap(actions.do_trading_job_status)


@router.post("/seller/unlisted-stock", response_model=list[schemas.UnlistedStockRow])
def check_seller_unlisted_stock():
    return _wrap(actions.do_check_seller_unlisted_stock)["rows"]


@router.post("/seller/undercut", response_model=list[schemas.UndercutRow])
def check_undercut():
    return _wrap(actions.do_check_undercut)["rows"]


@router.get("/realized/summary", response_model=schemas.RealizedChannelSummary, response_model_exclude_unset=True)
def trading_realized_summary(days: Optional[int] = None, start: Optional[str] = None,
                             end: Optional[str] = None, since_t0: bool = False):
    return _wrap(
        trade_realized_actions.do_get_trading_realized_summary,
        days=days, start=start, end=end, since_t0=since_t0,
    )


@router.get("/realized/items")
def trading_realized_items(days: Optional[int] = None, start: Optional[str] = None,
                           end: Optional[str] = None, since_t0: bool = False):
    return _wrap(
        trade_realized_actions.do_get_trading_realized_items,
        days=days, start=start, end=end, since_t0=since_t0,
    )


@router.get("/realized/items/{type_id}")
def trading_realized_item(type_id: int, days: Optional[int] = None, start: Optional[str] = None,
                          end: Optional[str] = None, since_t0: bool = False):
    return _wrap(
        trade_realized_actions.do_get_trading_realized_item,
        type_id=type_id, days=days, start=start, end=end, since_t0=since_t0,
    )


@router.get("/realized/sales")
def trading_realized_sale(sale_ref: str):
    return _wrap(trade_realized_actions.do_get_trading_realized_sale, sale_ref=sale_ref)


@router.get("/realized/observed-fees")
def trading_realized_observed_fees():
    return _wrap(trade_realized_actions.do_get_trading_realized_observed_fees)


@router.get("/realized/inventory")
def trading_realized_inventory():
    return _wrap(trade_realized_actions.do_get_trading_realized_inventory)


@router.get("/realized/warnings")
def trading_realized_warnings():
    return _wrap(trade_realized_actions.do_get_trading_realized_warnings)


@router.post("/realized/rebuild")
def trading_realized_rebuild():
    return _wrap(trade_realized_actions.do_start_trading_realized_rebuild)


@router.get("/realized/rebuild/status")
def trading_realized_rebuild_status():
    return _wrap(trade_realized_actions.do_trading_realized_rebuild_status)


# GitHub issue #46: buyer/seller are multi-character now, same pattern as
# Production's own /producer-characters + /auth/character/{role_key}.
@router.get("/buyer-characters")
def get_buyer_characters():
    return [
        {"role_key": role, "character_id": cid, "character_name": name}
        for role, cid, name in actions.do_list_buyer_characters()
    ]


@router.get("/seller-characters")
def get_seller_characters():
    return [
        {"role_key": role, "character_id": cid, "character_name": name}
        for role, cid, name in actions.do_list_seller_characters()
    ]


@router.delete("/auth/character/{role_key}")
def remove_trading_character(role_key: str):
    return _wrap(actions.do_remove_trading_character, role_key=role_key)


@router.get("/transaction-characters")
def get_transaction_characters():
    return [
        {"role_key": role, "character_id": cid, "character_name": name}
        for role, cid, name in actions.do_list_transaction_characters()
    ]


@router.get("/wallet-transactions", response_model=list[schemas.WalletTransaction])
def get_wallet_transactions(role_key: str, lookback_days: Optional[int] = None):
    return _wrap(actions.do_wallet_transactions, role_key=role_key, lookback_days=lookback_days)


@router.get("/wallet-balance", response_model=schemas.WalletBalance)
def get_wallet_balance(role_key: str):
    return _wrap(actions.do_wallet_balance, role_key=role_key)


@router.post("/pipeline/run")
def run_pipeline(safe: bool = True, rebuild_universe: bool = False):
    """Starts Run Complete Pipeline as a background job and returns
    immediately. Scheduler/CLI still call do_pipeline in-process."""
    return _wrap(actions.do_start_pipeline, safe=safe, rebuild_universe=rebuild_universe)
