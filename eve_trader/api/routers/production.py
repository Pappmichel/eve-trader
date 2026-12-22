"""Production tool routes - thin wrappers around production/actions.py (do_*)
and storage.py reads. No business logic here - see production/actions.py/
engine.py for that.

The last computed Buy/Build plan is cached in-process (module-level, keyed
by tenant_id - see _tenant_key) so /plan and /asset-plan can serve it
without recomputing. Confirmed real cross-tenant bug (GitHub issue #TBD,
found 2026-08-26): this used to be a single bare Optional[dict] each,
predating the multi-tenant migration and never revisited by it since this
file's in-memory state doesn't go through storage.py's RLS-scoped
connect() - whichever tenant last refreshed Build List/Asset-Optimized
List silently overwrote what *every* tenant saw on that page (their own
production data replaced by whichever tenant clicked Refresh last), until
someone refreshed again. Keying by tenant_id fixes this the same way RLS
already isolates every other piece of tenant state in this app.
"""
from __future__ import annotations

from typing import Annotated, Literal, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from .. import deferred, schemas
from ..partial import partial_model
from ... import storage
from ...actions import ConflictError
from ...production import actions
from ...esi_data import actions as esi_actions
from ...production.actions import ActionError
from ...production.config import PRODUCTION_CONFIG
from ..schemas import LongText, NameText, ShortTextList, UrlText

router = APIRouter()

_last_plan: dict[str, dict] = {}
_last_asset_plan: dict[str, dict] = {}


def _tenant_key() -> str:
    """Keys _last_plan/_last_asset_plan by the current request's tenant -
    storage.get_current_tenant() is always set inside a request handler
    (AccessGateMiddleware/the gate-disabled default path both call
    storage.set_current_tenant before any router code runs), same
    assumption storage.connect() itself already relies on."""
    tenant_id = storage.get_current_tenant()
    assert tenant_id is not None, "no current tenant set - must run inside a request"
    return tenant_id


def _mark_cached_plans_stale() -> None:
    """D9: flag this tenant's cached Build / Asset-Optimized plans as stale
    (integrated special-order demand changed since they were computed). The
    plans stay readable - Logistics, Invention and the order progress view
    keep working on them - and the pages show a recompute hint until the
    next refresh replaces the cache entry. No-op when no ambient tenant is
    set (CLI / unit tests without a request scope) - those have no router
    cache entry."""
    tenant_id = storage.get_current_tenant()
    if tenant_id is None:
        return
    for cache in (_last_plan, _last_asset_plan):
        plan = cache.get(tenant_id)
        if plan is not None:
            plan["stale"] = True


actions.register_plan_cache_invalidator(_mark_cached_plans_stale)


def _wrap(fn, **kwargs):
    try:
        return fn(**kwargs)
    except ConflictError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except ActionError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


# ------------------------------------------------------------------- reads
@router.get("/sde/counts")
def get_sde_counts():
    return storage.sde_row_counts()


@router.get("/sde/freshness")
def get_sde_freshness():
    return _wrap(actions.do_check_sde_freshness)


@router.get("/sde/item-names")
def get_sde_item_names():
    """Every published SDE item (type_id, type_name) - static full list for
    the item-name autocomplete's client-side, loaded-once dict search (see
    frontend's useItemNameOptions). Distinct from search_sde_types' LIKE
    query, which stays server-side-only for exact-match validation."""
    return [{"type_id": t, "type_name": n} for t, n in storage.list_all_sde_types()]


@router.get("/kpis")
def get_production_kpis():
    """Counts only, for the Landing dashboard tile. A bare storage read, no
    pricing/ESI/Goonmetrics: "below target" would need market_status or the
    plan, so it is deliberately not part of this."""
    return {
        "stock_targets": len(storage.load_stock_targets()),
        "active_jobs": len(storage.list_industry_jobs()) + len(storage.load_manual_industry_jobs()),
        "open_special_orders": sum(1 for row in storage.list_special_orders() if row[3] == "open"),
    }


@router.get("/stock-targets", response_model=list[schemas.StockTarget])
def get_stock_targets():
    """Configured values plus, for dynamic rows, the effective value and its
    inputs - merged in an action (docs/DYNAMIC_STOCK_TARGETS_PLAN.md P-35)."""
    return _wrap(actions.do_list_stock_targets)


@router.get("/manual-stock")
def get_manual_stock():
    return storage.load_manual_stock()


@router.get("/manual-stock/entries")
def get_manual_stock_entries():
    # Storage-only - no live ESI/Goonmetrics. One row per (type, location) -
    # docs/MANUAL_TRACKING_PLAN.md phase 3, decision 9.
    return _wrap(actions.do_list_manual_stock_entries)["rows"]


class AddManualStockEntryRequest(BaseModel):
    item_name: NameText
    count: float
    location_id: int = 0


@router.post("/manual-stock/entries")
def add_manual_stock_entry(req: AddManualStockEntryRequest):
    return _wrap(actions.do_add_manual_stock_entry, item_name=req.item_name,
                 count=req.count, location_id=req.location_id)


@router.delete("/manual-stock/entries/{type_id}/{location_id}")
def remove_manual_stock_entry(type_id: int, location_id: int):
    return _wrap(actions.do_remove_manual_stock_entry, type_id=type_id, location_id=location_id)


class AssetPasteRequest(BaseModel):
    # 500 KB cap (docs/MANUAL_TRACKING_PLAN.md phase 4) so a huge paste
    # can't block the server - a real inventory paste is a few hundred
    # lines at most, this is generous headroom, not a real-world limit.
    text: str = Field(max_length=500_000)
    location_id: int = 0
    mode: NameText = "merge"


@router.post("/manual-stock/paste/preview")
def preview_asset_paste(req: AssetPasteRequest):
    return _wrap(actions.do_preview_asset_paste, text=req.text, location_id=req.location_id, mode=req.mode)


@router.post("/manual-stock/paste/commit")
def commit_asset_paste(req: AssetPasteRequest):
    return _wrap(actions.do_commit_asset_paste, text=req.text, location_id=req.location_id, mode=req.mode)


@router.get("/manual-build-buy")
def get_manual_build_buy():
    return storage.load_manual_build_buy()


@router.get("/selected-decryptors")
def get_selected_decryptors():
    return storage.load_selected_decryptors()


@router.get("/plan", response_model=Optional[schemas.ProductionPlan])
def get_last_plan():
    return _last_plan.get(_tenant_key())


@router.get("/asset-plan", response_model=Optional[schemas.AssetPlan])
def get_last_asset_plan():
    return _last_asset_plan.get(_tenant_key())


def peek_cached_unit_build_cost(type_id: int):
    """(unit cost, source) from the in-memory Build or asset plan, or None.

    No tenant, no plan, or a plan row without a cost returns None. Never
    computes a plan and never calls the network. A plan whose job costs are
    unreliable (adjusted prices or cost indices missing) is skipped so an
    outage cannot freeze understated planned costs into the ledger.
    """
    try:
        key = _tenant_key()
    except Exception:  # noqa: BLE001
        return None

    def _plan_job_costs_reliable(plan: dict) -> bool:
        if plan.get("adjusted_prices_available") is False:
            return False
        if plan.get("cost_indices_available") is False:
            return False
        if plan.get("home_book_slow"):
            return False  # substitute C-J prices are for display only
        return True

    plan = _last_plan.get(key) or {}
    if _plan_job_costs_reliable(plan):
        for job in plan.get("build_list") or []:
            tid = getattr(job, "type_id", None)
            cost = getattr(job, "unit_build_cost", None)
            if tid is not None and int(tid) == int(type_id) and cost is not None:
                return float(cost), "build_plan"
    asset = _last_asset_plan.get(key) or {}
    if _plan_job_costs_reliable(asset):
        for job in asset.get("jobs") or []:
            tid = getattr(job, "type_id", None)
            cost = getattr(job, "unit_build_cost", None)
            if tid is not None and int(tid) == int(type_id) and cost is not None:
                return float(cost), "asset_plan"
    return None


@router.get("/market-status", response_model=list[schemas.MarketStatusRow])
def get_market_status():
    return _wrap(actions.do_market_status)["rows"]


@router.get("/stock-value")
def get_stock_value():
    return _wrap(actions.do_stock_value)


@router.get("/jobs", response_model=list[schemas.IndustryJobRow])
def get_current_jobs():
    # Live-prices output_value via pricing.home_prices/jita_prices, which
    # degrade to {} on ESI/Goonmetrics failure rather than raising. _wrap
    # still converts ActionError if a future change starts raising one.
    return _wrap(actions.do_list_current_jobs)["rows"]


class AddManualIndustryJobRequest(BaseModel):
    item_name: NameText
    quantity: Optional[float] = None
    runs: Optional[int] = None
    location_id: int = 0
    ready_at: Optional[NameText] = None


@router.post("/manual-jobs")
def add_manual_industry_job(req: AddManualIndustryJobRequest):
    return _wrap(actions.do_add_manual_industry_job, item_name=req.item_name, quantity=req.quantity,
                 runs=req.runs, location_id=req.location_id, ready_at=req.ready_at)


class UpdateManualIndustryJobRequest(BaseModel):
    quantity: Optional[float] = None
    runs: Optional[int] = None
    location_id: Optional[int] = None
    ready_at: Optional[NameText] = None


@router.patch("/manual-jobs/{manual_id}")
def update_manual_industry_job(manual_id: int, req: UpdateManualIndustryJobRequest):
    # exclude_unset, not the request body's raw values - do_update_manual_industry_job's
    # own _UNSET-sentinel defaults need to tell "field omitted" (keep the
    # existing value) apart from "field sent as null" (e.g. clear ready_at);
    # passing every field unconditionally would collapse that distinction.
    return _wrap(actions.do_update_manual_industry_job, manual_id=manual_id, **req.model_dump(exclude_unset=True))


@router.delete("/manual-jobs/{manual_id}")
def remove_manual_industry_job(manual_id: int):
    return _wrap(actions.do_remove_manual_industry_job, manual_id=manual_id)


class CompleteManualIndustryJobRequest(BaseModel):
    location_id: Optional[int] = None


@router.post("/manual-jobs/{manual_id}/complete")
def complete_manual_industry_job(manual_id: int, req: CompleteManualIndustryJobRequest):
    return _wrap(actions.do_complete_manual_industry_job, manual_id=manual_id, location_id=req.location_id)


@router.get("/manual-listed-stock")
def get_manual_listed_stock():
    # Storage-only - no live ESI/Goonmetrics.
    return _wrap(actions.do_list_manual_listed_stock)["rows"]


class SetManualListedStockRequest(BaseModel):
    type_id: int
    market: NameText
    quantity: float


@router.post("/manual-listed-stock")
def set_manual_listed_stock(req: SetManualListedStockRequest):
    return _wrap(actions.do_set_manual_listed_stock, type_id=req.type_id, market=req.market, quantity=req.quantity)


@router.delete("/manual-listed-stock/{type_id}/{market}")
def clear_manual_listed_stock(type_id: int, market: str):
    return _wrap(actions.do_clear_manual_listed_stock, type_id=type_id, market=market)


@router.get("/slots", response_model=list[schemas.CharacterSlotRow])
def get_character_slots():
    # Storage-only (synced industry_jobs/character_slots) - no live ESI.
    return actions.do_character_slot_overview()["rows"]


class SetCharacterSlotExcludedRequest(BaseModel):
    excluded: bool


# GitHub issue #39: excludes/includes a character from the shared free-slot
# pool and the asset-optimized build list's slot-splitting.
@router.put("/slots/{character_name}/excluded")
def set_character_slot_excluded(character_name: str, req: SetCharacterSlotExcludedRequest):
    return _wrap(actions.do_set_character_slot_excluded, character_name=character_name, excluded=req.excluded)


@router.get("/blueprints", response_model=list[schemas.OwnedBlueprintRow])
def get_owned_blueprints():
    # Storage-only (last ESI sync snapshot) - no live ESI/Goonmetrics.
    return actions.do_list_owned_blueprints()["rows"]


class AddManualOwnedBlueprintRequest(BaseModel):
    item_name: NameText
    is_original: bool
    material_efficiency: int
    time_efficiency: int
    runs: Optional[int] = None
    quantity: int = 1
    location_id: int = 0


@router.post("/manual-blueprints")
def add_manual_owned_blueprint(req: AddManualOwnedBlueprintRequest):
    return _wrap(actions.do_add_manual_owned_blueprint, item_name=req.item_name, is_original=req.is_original,
                 material_efficiency=req.material_efficiency, time_efficiency=req.time_efficiency,
                 runs=req.runs, quantity=req.quantity, location_id=req.location_id)


class UpdateManualOwnedBlueprintRequest(BaseModel):
    material_efficiency: int
    time_efficiency: int
    runs: Optional[int] = None
    quantity: int = 1


@router.patch("/manual-blueprints/{manual_id}")
def update_manual_owned_blueprint(manual_id: int, req: UpdateManualOwnedBlueprintRequest):
    return _wrap(actions.do_update_manual_owned_blueprint, manual_id=manual_id,
                 material_efficiency=req.material_efficiency, time_efficiency=req.time_efficiency,
                 runs=req.runs, quantity=req.quantity)


@router.delete("/manual-blueprints/{manual_id}")
def remove_manual_owned_blueprint(manual_id: int):
    return _wrap(actions.do_remove_manual_owned_blueprint, manual_id=manual_id)


@router.get("/blueprints/manual-copy-costs", response_model=list[schemas.ManualBlueprintCopyCostRow])
def get_manual_blueprint_copy_costs():
    # Storage-only - no live ESI/Goonmetrics.
    return actions.do_list_manual_blueprint_copy_costs()["rows"]


class AddManualBlueprintCopyCostRequest(BaseModel):
    item_name: NameText
    purchase_cost: float
    runs: int


@router.post("/blueprints/manual-copy-costs")
def add_manual_blueprint_copy_cost(req: AddManualBlueprintCopyCostRequest):
    return _wrap(actions.do_add_manual_blueprint_copy_cost, item_name=req.item_name,
                 purchase_cost=req.purchase_cost, runs=req.runs)


class UpdateManualBlueprintCopyCostRequest(BaseModel):
    purchase_cost: float
    runs: int


@router.put("/blueprints/manual-copy-costs/{type_id}")
def update_manual_blueprint_copy_cost(type_id: int, req: UpdateManualBlueprintCopyCostRequest):
    return _wrap(actions.do_update_manual_blueprint_copy_cost, type_id=type_id,
                 purchase_cost=req.purchase_cost, runs=req.runs)


@router.delete("/blueprints/manual-copy-costs/{type_id}")
def remove_manual_blueprint_copy_cost(type_id: int):
    return _wrap(actions.do_remove_manual_blueprint_copy_cost, type_id=type_id)


@router.get("/blueprints/manual-me-te-overrides", response_model=list[schemas.ManualBlueprintMeTeOverrideRow])
def get_manual_blueprint_me_te_overrides():
    # Storage-only - no live ESI/Goonmetrics.
    return actions.do_list_manual_blueprint_me_te_overrides()["rows"]


class AddManualBlueprintMeTeOverrideRequest(BaseModel):
    item_name: NameText
    material_efficiency: int
    time_efficiency: int


@router.post("/blueprints/manual-me-te-overrides")
def add_manual_blueprint_me_te_override(req: AddManualBlueprintMeTeOverrideRequest):
    return _wrap(actions.do_add_manual_blueprint_me_te_override, item_name=req.item_name,
                 material_efficiency=req.material_efficiency, time_efficiency=req.time_efficiency)


class UpdateManualBlueprintMeTeOverrideRequest(BaseModel):
    material_efficiency: int
    time_efficiency: int


@router.put("/blueprints/manual-me-te-overrides/{type_id}")
def update_manual_blueprint_me_te_override(type_id: int, req: UpdateManualBlueprintMeTeOverrideRequest):
    return _wrap(actions.do_update_manual_blueprint_me_te_override, type_id=type_id,
                 material_efficiency=req.material_efficiency, time_efficiency=req.time_efficiency)


@router.delete("/blueprints/manual-me-te-overrides/{type_id}")
def remove_manual_blueprint_me_te_override(type_id: int):
    return _wrap(actions.do_remove_manual_blueprint_me_te_override, type_id=type_id)


@router.get("/producer-characters")
def get_producer_characters():
    # Token-store listing (get_record, no refresh) - no live ESI.
    return [
        {"role_key": role, "character_id": cid, "character_name": name}
        for role, cid, name in actions.do_list_producer_characters()
    ]


class ProductionSettings(BaseModel):
    component_overbuild: float
    bpc_inventory: float
    market_fees: float
    min_margin: float
    min_daily_profit: float
    haul_cost_per_m3: float
    hub_region_id: int = 10000002
    facility_tax_rate: float
    home_market: Optional[str] = None
    home_location_id: Optional[int] = None
    distribution_source_location_id: Optional[int] = None
    invention_location_id: Optional[int] = None
    stock_hangar_flags: tuple[str, ...] = ()
    excluded_system_ids: tuple[int, ...] = ()
    reaction_structure_type: str
    reaction_rig_tier: str
    component_structure_type: str
    component_rig_tier: str
    supercapital_structure_type: str
    supercapital_rig_tier: str
    manufacturing_structure_type: str
    manufacturing_rig_tier: str
    reaction_te_rig_tier: Optional[str] = None
    component_te_rig_tier: Optional[str] = None
    supercapital_te_rig_tier: Optional[str] = None
    manufacturing_te_rig_tier: Optional[str] = None
    invention_rig_tier: str = "No Rig"
    rig_sheet_url: UrlText = ""
    encryption_skill_level: int
    datacore_skill_1_level: int
    datacore_skill_2_level: int
    industry_skill_level: int
    advanced_industry_skill_level: int
    reactions_skill_level: int
    specialist_skill_level: int
    reaction_cost_index_override: Optional[float] = None
    component_cost_index_override: Optional[float] = None
    manufacturing_cost_index_override: Optional[float] = None
    asset_plan_slot_days_target: Optional[float] = None
    asset_plan_ready_at_build_location: bool = False
    alchemy_reactions_enabled: bool = False
    # docs/REACTION_CAPACITY_PLAN.md phase 4
    reaction_capacity_enabled: bool = False
    reaction_cycle_days: float = 13.0
    reaction_slot_override: Optional[int] = None
    reaction_window_next: Optional[str] = None
    reaction_window_interval_days: float = 14.0
    reaction_formula_payback_cycles: float = 1.0
    reaction_next_window_demand_factor: float = 1.0
    reaction_stock_carry_value: bool = True
    reaction_w2_from_sales: bool = True


@router.get("/settings", response_model=ProductionSettings)
def get_settings():
    return ProductionSettings(**{f: getattr(PRODUCTION_CONFIG, f) for f in ProductionSettings.model_fields})


ProductionSettingsUpdate = partial_model(ProductionSettings, "ProductionSettingsUpdate")


@router.post("/settings")
def update_settings(updates: ProductionSettingsUpdate):  # type: ignore[valid-type]
    return _wrap(actions.do_update_settings, updates=updates.model_dump(exclude_unset=True))


@router.get("/settings/reaction-capacity")
def get_reaction_capacity_status():
    """Derived slots / busy / capacity for the Settings card (read-only)."""
    return _wrap(actions.do_get_reaction_capacity_status)


class ReactionChainChoiceRequest(BaseModel):
    type_id: int
    # None deletes the row (= back to the default buy).
    choice: Optional[Literal["buy", "wait"]] = None


@router.get("/reaction-chain-choices")
def get_reaction_chain_choices():
    return storage.load_reaction_chain_choices()


@router.put("/reaction-chain-choice")
def set_reaction_chain_choice(req: ReactionChainChoiceRequest):
    return _wrap(actions.do_set_reaction_chain_choice, type_id=req.type_id, choice=req.choice)


class DynamicTargetSettings(BaseModel):
    """Separate from ProductionSettings on purpose: POST /settings saves every
    field of its model, so the dynamic fields in there would make each plain
    settings save look like a dynamic-target change (review finding V-06 and
    the invalidation allowlist of V-01)."""
    dynamic_targets_enabled: bool
    dynamic_target_window_days: int
    dynamic_target_min_history_days: int
    dynamic_target_market_share: float
    dynamic_target_coverage_days: float
    dynamic_target_reference_margin: float
    dynamic_target_factor_min: float
    dynamic_target_factor_max: float
    dynamic_target_smoothing: float
    dynamic_target_deadband: float
    dynamic_target_day_cap_multiple: float
    dynamic_target_margin_hysteresis: float


@router.get("/settings/dynamic-targets", response_model=DynamicTargetSettings)
def get_dynamic_target_settings():
    return DynamicTargetSettings(**{f: getattr(PRODUCTION_CONFIG, f) for f in DynamicTargetSettings.model_fields})


@router.post("/settings/dynamic-targets")
def update_dynamic_target_settings(updates: DynamicTargetSettings):
    return _wrap(actions.do_update_settings, updates=updates.model_dump())


@router.get("/settings/system-cost-indices")
def get_system_cost_indices():
    return _wrap(actions.do_get_system_cost_indices)


@router.get("/settings/structure-options")
def get_structure_options():
    from ...production.constants import HANGAR_DIVISION_FLAGS, INVENTION_RIG_TIERS, RIG_TIERS, STRUCTURE_TYPES
    return {"structure_types": list(STRUCTURE_TYPES), "rig_tiers": list(RIG_TIERS),
            "invention_rig_tiers": list(INVENTION_RIG_TIERS),
            "hangar_division_flags": list(HANGAR_DIVISION_FLAGS)}


@router.get("/settings/systems")
def get_system_settings():
    return {
        "component_system_name": PRODUCTION_CONFIG.component_system_name,
        "component_system_id": PRODUCTION_CONFIG.component_system_id,
        "manufacturing_system_name": PRODUCTION_CONFIG.manufacturing_system_name,
        "manufacturing_system_id": PRODUCTION_CONFIG.manufacturing_system_id,
    }


@router.get("/systems")
def get_all_solar_systems():
    """Every SDE solar system (solar_system_id, solar_system_name) - static
    full list for the system-name autocomplete's client-side, loaded-once
    dict search. Distinct from GET /settings/systems above, which returns
    only the currently-selected component/manufacturing system."""
    return [{"solar_system_id": s, "solar_system_name": n} for s, n in storage.list_all_solar_systems()]


class SetSystemRequest(BaseModel):
    profile: NameText
    system_id: int
    system_name: NameText


@router.post("/settings/systems")
def set_system(req: SetSystemRequest):
    return _wrap(actions.do_set_system, profile=req.profile, system_id=req.system_id, system_name=req.system_name)


@router.get("/decryptors")
def get_decryptors():
    from ...production.constants import DECRYPTORS
    return list(DECRYPTORS)


@router.get("/job-categories")
def get_job_categories():
    from ...production.constants import JOB_CATEGORIES
    return list(JOB_CATEGORIES)


@router.get("/logistics/locations")
def get_category_locations():
    return storage.load_category_locations()


@router.get("/logistics/cost-index-overrides")
def get_category_cost_index_overrides():
    return storage.load_category_cost_index_overrides()


LogisticsScope = Literal["build_list", "asset_ready"]


def _logistics_jobs_kwargs(scope: LogisticsScope) -> Optional[dict]:
    """Which cached plan the Logistics material tables read
    (docs/LOGISTICS_SCOPE_TOGGLE_PLAN.md). "build_list" needs a non-empty
    Build List, as before. "asset_ready" needs a computed asset plan, but an
    empty jobs list is a valid state (nothing to build) - the action then
    returns no rows. None means "not computed yet": a normal state (the plans
    live in memory, so every restart starts there), answered as 200
    `{computed: false, rows: []}` rather than an error."""
    if scope == "asset_ready":
        asset = _last_asset_plan.get(_tenant_key())
        if asset is None:
            return None
        return {"asset_jobs": asset.get("jobs") or []}
    plan = _last_plan.get(_tenant_key())
    if not plan or not plan.get("build_list"):
        return None
    return {"build_list": plan["build_list"]}


@router.get("/logistics", response_model=schemas.LogisticsResponse)
def get_logistics_status(scope: LogisticsScope = "build_list"):
    kwargs = _logistics_jobs_kwargs(scope)
    if kwargs is None:
        return {"computed": False, "rows": []}
    return {"computed": True, "rows": _wrap(actions.do_get_logistics_status, **kwargs)}


@router.get("/logistics/distribution", response_model=schemas.DistributionResponse)
def get_distribution_recommendations(scope: LogisticsScope = "build_list"):
    kwargs = _logistics_jobs_kwargs(scope)
    if kwargs is None:
        return {"computed": False, "rows": []}
    return {"computed": True, "rows": _wrap(actions.do_get_distribution_recommendations, **kwargs)}


@router.get("/logistics/market-restock", response_model=list[schemas.MarketRestockRow])
def get_market_restock():
    # No _last_plan check: reads stock targets/assets/orders, not the Build List.
    return _wrap(actions.do_get_market_restock)


@router.get("/logistics/invention", response_model=schemas.LogisticsResponse)
def get_invention_logistics():
    # Deliberately only checks plan is None (not invention_list's own
    # truthiness, unlike the sibling endpoints above) - an empty
    # invention_list is a real, valid "nothing needs inventing right now"
    # state (no Tech II stock targets configured): computed true, no rows.
    plan = _last_plan.get(_tenant_key())
    if plan is None:
        return {"computed": False, "rows": []}
    return {"computed": True,
            "rows": _wrap(actions.do_get_invention_logistics, invention_list=plan.get("invention_list") or [])}


@router.get("/invention/t1-bpc-needs", response_model=schemas.T1BpcInventionNeedsResponse)
def get_t1_bpc_invention_needs():
    # Same "plan is None, not invention_list's own truthiness" rule as
    # get_invention_logistics above - an empty list is a valid state.
    plan = _last_plan.get(_tenant_key())
    if plan is None:
        return {"computed": False, "rows": []}
    return {"computed": True,
            "rows": _wrap(actions.do_get_t1_bpc_invention_needs, invention_list=plan.get("invention_list") or [])}


@router.get("/logistics/structure-names")
def get_structure_names():
    """Every location_id this tenant has ever cached a structure-name
    resolution for (the location registry) - broadened from the original
    config-assigned-IDs-only filter (GitHub issue #21) so this can also back
    the structure-ID picker's option list across Trading/Production/Doctrine
    Settings, not just Distribution's "From" column and the Invention
    station's inline name display - never makes a live ESI call itself, so
    this is always fast; use POST resolve-structure-name to (re-)resolve
    one, or Sync ESI Data for the proactive bulk discovery pass."""
    return {str(loc_id): name for loc_id, name in storage.list_cached_structure_names()}


@router.get("/logistics/structure-system-ids")
def get_structure_system_ids():
    """Every location_id this tenant has cached a structure resolution for,
    mapped to its solar_system_id (null if never captured) - a separate
    endpoint from GET structure-names above (rather than folding this into
    that one's response shape) since that one is shared across Trading/
    Production/Doctrine Settings and changing its shape would ripple into
    every consumer; this is Logistik-specific. Lets the Logistik page's
    "resolve" link appear even when the structure's name is already known
    but its system isn't (storage.list_structure_system_ids - see that
    function's own docstring for why a name-only check can't tell)."""
    return {str(loc_id): system_id for loc_id, system_id in storage.list_structure_system_ids()}


class ResolveStructureNameRequest(BaseModel):
    location_id: int
    force: bool = False


@router.post("/logistics/resolve-structure-name")
def resolve_structure_name(req: ResolveStructureNameRequest):
    return _wrap(actions.do_resolve_structure_name, location_id=req.location_id, force=req.force)


@router.get("/locations/search")
def search_locations(q: str = ""):
    # Storage-only type-ahead - no live ESI/Goonmetrics. See
    # storage.search_locations for the three sources it combines.
    return _wrap(actions.do_search_locations, query=q)["rows"]


class SetManualLocationNameRequest(BaseModel):
    location_id: int
    name: NameText


@router.post("/locations/manual-names")
def set_manual_location_name(req: SetManualLocationNameRequest):
    return _wrap(actions.do_set_manual_location_name, location_id=req.location_id, name=req.name)


@router.delete("/locations/manual-names/{location_id}")
def remove_manual_location_name(location_id: int):
    return _wrap(actions.do_remove_manual_location_name, location_id=location_id)


# ------------------------------------------------------------------ actions
# POST /sde/refresh moved to /api/admin/sde/refresh (GitHub issue #34) - the
# SDE cache is global/shared, not per-tenant, so triggering a refresh is a
# cross-tenant-impacting action that belongs in the Admin tool. GET
# /sde/counts and /sde/freshness (above) stay here - read-only, still
# legitimately informs this tenant's own Production/Trading sidebars.


@router.delete("/auth/character/{role_key}")
def remove_producer_character(role_key: str):
    return _wrap(actions.do_remove_producer_character, role_key=role_key)


@router.post("/esi/sync")
def sync_esi():
    return _wrap(actions.do_sync_esi)


@router.get("/esi/sync-time")
def get_esi_sync_time():
    # Storage-only timestamp - no live ESI.
    return actions.do_get_esi_sync_time()


@router.get("/esi/kind-sync-times")
def get_esi_kind_sync_times():
    # Per data kind, from esi_freshness - no live ESI.
    return _wrap(esi_actions.do_tool_kind_sync_times, tool_key="production")


@router.post("/unlisted-stock/check")
def check_unlisted_stock():
    """Starts the check as a background job and returns {run_id, status}
    (corporation ESI reads can take minutes). Missing location / targets /
    characters are an immediate 400; a second start while any background job
    runs is HTTP 409. Poll GET .../check/status; its `result.rows` holds the
    rows (same fields as schemas.ProductionUnlistedStockRow)."""
    return _wrap(actions.do_start_unlisted_stock)


@router.get("/unlisted-stock/check/status")
def check_unlisted_stock_status():
    return _wrap(actions.do_unlisted_stock_status)


@router.post("/build-candidates/discover")
def discover_build_candidates(top_n: int = 200):
    """Starts Discover Build Candidates as a background job and returns
    immediately ({run_id, status: running}) - the scan can walk up to
    ~19,400 SDE items on a cold cache (see production/engine.py's
    _scan_build_candidates docstring). Poll GET .../discover/status, then
    fetch the actual rows from GET /build-candidates once it succeeds; a
    second start while any background job is running is HTTP 409."""
    return _wrap(actions.do_start_discover_build_candidates, top_n=top_n)


@router.get("/build-candidates/discover/status")
def discover_build_candidates_status():
    return _wrap(actions.do_discover_build_candidates_status)


@router.get("/build-candidates", response_model=list[schemas.BuildCandidate])
def get_build_candidates(top_n: int = 200):
    """Read-only: the last-computed Discover Build Candidates result for
    this tenant, without triggering a scan - empty until the background job
    above has completed at least once."""
    return _wrap(actions.do_get_build_candidates, top_n=top_n)["rows"]


@router.get("/margins", response_model=list[schemas.ShipMarginRow])
def get_ship_margins():
    return _wrap(actions.do_get_ship_margins)["rows"]


class ItemMarginSearchRequest(BaseModel):
    item_name: NameText


@router.post("/margins/search", response_model=schemas.ShipMarginRow)
def search_item_margin(req: ItemMarginSearchRequest):
    return _wrap(actions.do_get_item_margin, item_name=req.item_name)


class AddStockTargetRequest(BaseModel):
    type_name: NameText
    backup_stock: float = 0
    home_market_stock: Optional[float] = None
    jita_market_stock: Optional[float] = None


@router.post("/stock-targets")
def add_stock_target(req: AddStockTargetRequest):
    return _wrap(actions.do_add_stock_target, **req.model_dump())


class UpdateStockTargetRequest(BaseModel):
    backup_stock: Optional[float] = None
    home_market_stock: Optional[float] = None
    jita_market_stock: Optional[float] = None


@router.patch("/stock-targets/{type_id}")
def update_stock_target(type_id: int, req: UpdateStockTargetRequest):
    return _wrap(actions.do_update_stock_target, type_id=type_id, **req.model_dump())


@router.delete("/stock-targets/{type_id}")
def remove_stock_target(type_id: int):
    return _wrap(actions.do_remove_stock_target, type_id=type_id)


# Dynamic stock targets (docs/DYNAMIC_STOCK_TARGETS_PLAN.md section 10). Routes go
# through the `actions` module object (not `from ... import do_x`) so router
# tests can monkeypatch them (P-04).
class StockTargetModeRequest(BaseModel):
    mode: Literal["fixed", "dynamic"]
    dynamic_min: Optional[float] = None
    dynamic_max: Optional[float] = None


class AllStockTargetModesRequest(BaseModel):
    mode: Literal["fixed", "dynamic"]


@router.put("/stock-targets/mode")
def set_all_stock_target_modes(req: AllStockTargetModesRequest):
    return _wrap(actions.do_set_all_stock_target_modes, mode=req.mode)


@router.put("/stock-targets/{type_id}/mode")
def set_stock_target_mode(type_id: int, req: StockTargetModeRequest):
    return _wrap(actions.do_set_stock_target_mode, type_id=type_id, **req.model_dump())


@router.post("/stock-targets/recalculate")
def recalculate_dynamic_targets():
    return _wrap(actions.do_recalculate_dynamic_targets)


class ManualStockRequest(BaseModel):
    type_id: int
    count: float
    location_id: int = 0


@router.post("/manual-stock")
def set_manual_stock(req: ManualStockRequest):
    return _wrap(actions.do_set_manual_stock, type_id=req.type_id, count=req.count, location_id=req.location_id)


class ManualBuildBuyRequest(BaseModel):
    type_id: int
    decision: NameText


@router.post("/manual-build-buy")
def set_manual_build_buy(req: ManualBuildBuyRequest):
    return _wrap(actions.do_set_manual_build_buy, type_id=req.type_id, decision=req.decision)


@router.delete("/manual-build-buy/{type_id}")
def clear_manual_build_buy(type_id: int):
    return _wrap(actions.do_clear_manual_build_buy, type_id=type_id)


class SelectedDecryptorRequest(BaseModel):
    type_id: int
    decryptor: NameText


@router.post("/selected-decryptors")
def set_selected_decryptor(req: SelectedDecryptorRequest):
    return _wrap(actions.do_set_selected_decryptor, type_id=req.type_id, decryptor=req.decryptor)


@router.delete("/selected-decryptors/{type_id}")
def clear_selected_decryptor(type_id: int):
    return _wrap(actions.do_clear_selected_decryptor, type_id=type_id)


class CategoryLocationRequest(BaseModel):
    category: NameText
    location_id: int


@router.post("/logistics/locations")
def set_category_location(req: CategoryLocationRequest):
    return _wrap(actions.do_set_category_location, category=req.category, location_id=req.location_id)


@router.delete("/logistics/locations/{category}")
def clear_category_location(category: str):
    return _wrap(actions.do_clear_category_location, category=category)


@router.get("/logistics/facilities")
def get_category_facilities():
    return _wrap(actions.do_list_category_facilities)


@router.post("/logistics/rig-sheet/reload")
def reload_rig_sheet():
    """Fetches the tenant's rig sheet now (the Logistics page's button and its
    automatic reload of a state older than 24 h). A failure is stored and
    returned in the response, not raised: the page shows it next to the age."""
    return _wrap(actions.do_reload_rig_sheet)


class CategoryFacilityRequest(BaseModel):
    category: NameText
    structure_type: Optional[NameText] = None
    rig_tier_basic: Optional[NameText] = None
    rig_tier_advanced: Optional[NameText] = None
    te_rig_tier_basic: Optional[NameText] = None
    te_rig_tier_advanced: Optional[NameText] = None
    facility_tax_rate: Optional[float] = None  # fraction; None = observed rate, then Settings


@router.post("/logistics/facilities")
def set_category_facility(req: CategoryFacilityRequest):
    te_rigs = {key: value for key, value in (("te_rig_tier_basic", req.te_rig_tier_basic),
                                             ("te_rig_tier_advanced", req.te_rig_tier_advanced)) if value is not None}
    return _wrap(actions.do_set_category_facility, category=req.category, structure_type=req.structure_type,
                 rig_tier_basic=req.rig_tier_basic, rig_tier_advanced=req.rig_tier_advanced,
                 facility_tax_rate=req.facility_tax_rate, **te_rigs)


@router.delete("/logistics/facilities/{category}")
def clear_category_facility(category: str):
    return _wrap(actions.do_clear_category_facility, category=category)


class CategoryCostIndexOverrideRequest(BaseModel):
    category: NameText
    value: float


@router.post("/logistics/cost-index-overrides")
def set_category_cost_index_override(req: CategoryCostIndexOverrideRequest):
    return _wrap(actions.do_set_category_cost_index_override, category=req.category, value=req.value)


@router.delete("/logistics/cost-index-overrides/{category}")
def clear_category_cost_index_override(category: str):
    return _wrap(actions.do_clear_category_cost_index_override, category=category)


@router.get("/logistics/location-options")
def get_category_location_options():
    return storage.load_category_location_options()


@router.post("/logistics/location-options")
def add_category_location_option(req: CategoryLocationRequest):
    return _wrap(actions.do_add_category_location_option, category=req.category, location_id=req.location_id)


@router.delete("/logistics/location-options/{category}/{location_id}")
def remove_category_location_option(category: str, location_id: int):
    return _wrap(actions.do_remove_category_location_option, category=category, location_id=location_id)


class InventionEstimateRequest(BaseModel):
    product_name: NameText
    decryptor_name: Optional[NameText] = None


@router.post("/invention/estimate", response_model=list[schemas.InventionResult])
def estimate_invention(req: InventionEstimateRequest):
    result = _wrap(actions.do_estimate_invention, product_name=req.product_name,
                    decryptor_name=req.decryptor_name)
    return result["results"]


class MaterialTreeRequest(BaseModel):
    type_name: NameText
    quantity: float = 1.0


@router.post("/material-tree", response_model=schemas.MaterialTreeNode)
def get_material_tree(req: MaterialTreeRequest):
    return _wrap(actions.do_build_material_tree, type_name=req.type_name, quantity=req.quantity)


def _refresh_production() -> dict:
    result = actions.do_refresh_production()
    plan = result["plan"]
    _last_plan[_tenant_key()] = {
        "inventory": plan["inventory"],
        "buy_list": plan["buy_list"],
        "build_list": plan["build_list"],
        "invention_list": plan["invention_list"],
        "adjusted_prices_available": plan["adjusted_prices_available"],
        "cost_indices_available": plan.get("cost_indices_available", True),
        "prices_available": plan.get("prices_available", True),
        "price_data_stale_hours": plan.get("price_data_stale_hours"),
        "home_book_slow": plan.get("home_book_slow", False),
        "adjusted_prices_missing": plan.get("adjusted_prices_missing", []),
        "order_progress": plan.get("order_progress", []),
        "reaction_capacity": plan.get("reaction_capacity"),
        "stale": False,
    }
    return {
        "stock_targets": result["stock_targets"],
        "missing_types": result["missing_types"],
        "buy_entries": result["buy_entries"],
        "build_jobs": result["build_jobs"],
        "invention_needs": len(plan["invention_list"]),
    }


def _refresh_asset_plan() -> dict:
    result = actions.do_refresh_asset_plan()
    _last_asset_plan[_tenant_key()] = {**result["plan"], "stale": False}
    return {"jobs": result["jobs"]}


# A run over deferred.WAIT_SECONDS answers 202 {"pending": run_id}; the
# client then asks the status route (api/deferred.py).
@router.post("/plan/refresh")
def refresh_production():
    return _wrap(deferred.run, name="plan", work=_refresh_production)


@router.get("/plan/refresh/status")
def refresh_production_status(run_id: str):
    return _wrap(deferred.wait, name="plan", run_id=run_id)


@router.post("/asset-plan/refresh")
def refresh_asset_plan():
    return _wrap(deferred.run, name="asset-plan", work=_refresh_asset_plan)


@router.get("/asset-plan/refresh/status")
def refresh_asset_plan_status(run_id: str):
    return _wrap(deferred.wait, name="asset-plan", run_id=run_id)


# --------------------------------------------------------- special orders
class SpecialOrderItemInput(BaseModel):
    type_id: Optional[int] = None
    name: Optional[NameText] = None
    quantity: float


class CreateSpecialOrderRequest(BaseModel):
    items: Annotated[list[SpecialOrderItemInput], Field(max_length=1_000)]
    note: Optional[LongText] = None
    net_against_stock: bool = False
    include_in_production: bool = False


@router.post("/special-orders")
def create_special_order(req: CreateSpecialOrderRequest):
    return _wrap(actions.do_create_special_order, items=[i.model_dump(exclude_none=True) for i in req.items],
                 note=req.note, net_against_stock=req.net_against_stock,
                 include_in_production=req.include_in_production)


@router.get("/special-orders", response_model=list[schemas.SpecialOrder])
def list_special_orders(status: Optional[str] = None):
    return _wrap(actions.do_list_special_orders, status=status)


class CombineSpecialOrdersRequest(BaseModel):
    order_ids: ShortTextList
    net_against_stock: bool = False


# Registered before the /special-orders/{order_id}* routes below,
# deliberately - "/special-orders/combine/compute" has the same segment
# shape as "/special-orders/{order_id}/compute" (both are two segments
# after "special-orders"), so FastAPI would otherwise match a request here
# against the earlier-registered {order_id} route first (order_id="combine")
# and never reach this one at all. Same for /audit and /events.
@router.post("/special-orders/combine/compute", response_model=schemas.SpecialOrderComputeResult)
def compute_combined_special_orders(req: CombineSpecialOrdersRequest):
    return _wrap(actions.do_compute_combined_special_orders, order_ids=req.order_ids,
                 net_against_stock=req.net_against_stock)


class MaxBuildableRequest(BaseModel):
    item: NameText
    mode: Literal["full", "direct"] = "full"
    target_quantity: Optional[int] = Field(default=None, ge=1)


@router.post("/max-buildable")
def max_buildable(req: MaxBuildableRequest):
    return _wrap(actions.do_max_buildable, item=req.item, mode=req.mode,
                 target_quantity=req.target_quantity)


@router.get("/special-orders/audit")
def audit_special_orders():
    return _wrap(actions.do_audit_special_orders)


@router.get("/special-orders/events")
def list_special_order_events(order_id: Optional[str] = None):
    return _wrap(actions.do_list_special_order_events, order_id=order_id)


@router.get("/special-orders/{order_id}")
def get_special_order(order_id: str):
    return _wrap(actions.do_get_special_order, order_id=order_id)


class UpdateSpecialOrderRequest(BaseModel):
    status: Optional[NameText] = None
    note: Optional[LongText] = None
    net_against_stock: Optional[bool] = None
    include_in_production: Optional[bool] = None


@router.patch("/special-orders/{order_id}")
def update_special_order(order_id: str, req: UpdateSpecialOrderRequest):
    return _wrap(actions.do_update_special_order, order_id=order_id, **req.model_dump())


@router.delete("/special-orders/{order_id}")
def remove_special_order(order_id: str):
    return _wrap(actions.do_remove_special_order, order_id=order_id)


@router.get("/special-orders/{order_id}/events")
def list_one_special_order_events(order_id: str):
    return _wrap(actions.do_list_special_order_events, order_id=order_id)


class SetSpecialOrderItemRequest(BaseModel):
    type_id: Optional[int] = None
    name: Optional[NameText] = None
    quantity: float


@router.put("/special-orders/{order_id}/items")
def set_special_order_item(order_id: str, req: SetSpecialOrderItemRequest, recompute: bool = False):
    type_ref = req.type_id if req.type_id is not None else req.name
    if recompute:
        from ...production import preview_refresh
        return _wrap(preview_refresh.set_item_and_preview, order_id=order_id,
                     type_id=type_ref, quantity=req.quantity)
    return _wrap(actions.do_set_special_order_item, order_id=order_id, type_id=type_ref, quantity=req.quantity)


@router.delete("/special-orders/{order_id}/items/{type_id}")
def remove_special_order_item(order_id: str, type_id: int, recompute: bool = False):
    if recompute:
        from ...production import preview_refresh
        return _wrap(preview_refresh.remove_item_and_preview, order_id=order_id, type_id=type_id)
    return _wrap(actions.do_remove_special_order_item, order_id=order_id, type_id=type_id)


@router.post("/special-orders/{order_id}/compute", response_model=schemas.SpecialOrderComputeResult)
def compute_special_order(order_id: str):
    return _wrap(actions.do_compute_special_order, order_id=order_id)
