"""Pydantic response models mirroring eve_trader/models.py and
production/models.py 1:1 (same field names/types) - the API layer's contract
with the React frontend. `from_attributes=True` lets each model validate
directly from the existing dataclass instances (`Model.model_validate(obj)`),
so actions.py/storage.py/engine.py need zero changes for this migration.
"""
from __future__ import annotations

import json
from datetime import date, datetime
from typing import Annotated, Any, Optional, Union

import pandas as pd
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints


class _Base(BaseModel):
    model_config = ConfigDict(from_attributes=True, extra="ignore")


# ------------------------------------------------- request length limits
# Shared bounds for REQUEST models only. Response models never carry them:
# a stored value longer than a limit would otherwise turn a read into a 500.
# The limits are generous on purpose (no real input comes near them); they
# exist so one request cannot hand the server an arbitrarily large value.
# A constraint declared inside ``Annotated`` travels with the field's type,
# which is what ``partial.partial_model`` copies into the update models.
NameText = Annotated[str, StringConstraints(max_length=100)]
ShortText = Annotated[str, StringConstraints(max_length=200)]
UrlText = Annotated[str, StringConstraints(max_length=500)]
LongText = Annotated[str, StringConstraints(max_length=10_000)]
PasteText = Annotated[str, StringConstraints(max_length=500_000)]
# 50,000: the largest bulk action sends a whole shortlist (thousands of ids)
# and must keep room to grow; 50,000 ids are well under the 1 MiB body limit.
IdList = Annotated[list[int], Field(max_length=50_000)]
ShortTextList = Annotated[list[ShortText], Field(max_length=1_000)]
# A skill level is 0-5 and there are far fewer than 50 ore families/skills.
SkillLevels = Annotated[dict[NameText, Annotated[int, Field(ge=0, le=5)]], Field(max_length=50)]

TEMPLATE_MAX_BYTES = 256 * 1024  # same as pi.layout.template_io.MAX_TEMPLATE_BYTES
JSON_MAX_DEPTH = 12


def check_bounded_json(value: Any, max_bytes: int, max_depth: int = JSON_MAX_DEPTH) -> Any:
    """Reject a JSON-like value that nests deeper than ``max_depth`` or whose
    compact encoding exceeds ``max_bytes``. The depth walk is iterative (a
    hostile ``[[[[...`` must not reach the recursion limit) and runs before
    the encoder sees the value."""
    stack: list[tuple[Any, int]] = [(value, 1)]
    while stack:
        item, depth = stack.pop()
        if isinstance(item, dict):
            children = item.values()
        elif isinstance(item, (list, tuple)):
            children = item
        else:
            continue
        if depth > max_depth:
            raise ValueError(f"nested deeper than {max_depth} levels")
        stack.extend((child, depth + 1) for child in children)
    try:
        size = len(json.dumps(value, separators=(",", ":"), default=str))
    except (TypeError, ValueError, RecursionError):
        raise ValueError("not valid JSON data") from None
    if size > max_bytes:
        raise ValueError(f"larger than {max_bytes} bytes")
    return value


def bounded_json(max_bytes: int, max_depth: int = JSON_MAX_DEPTH) -> AfterValidator:
    """Validator for an ``Any``/``dict[str, Any]`` request field."""
    return AfterValidator(lambda v: check_bounded_json(v, max_bytes, max_depth))


# Free-form PI/template payloads. The action layer keeps its own validation.
BoundedTemplate = Annotated[Any, bounded_json(TEMPLATE_MAX_BYTES)]
BoundedDesign = Annotated[dict[str, Any], bounded_json(64 * 1024)]
BoundedPlan = Annotated[dict[str, Any], Field(max_length=100), bounded_json(64 * 1024)]
BoundedPiSettings = Annotated[dict[str, Any], Field(max_length=100), bounded_json(64 * 1024)]
BoundedViewQuery = Annotated[dict[str, Any], Field(max_length=30), bounded_json(16 * 1024)]


def records(df: pd.DataFrame) -> list[dict]:
    """pandas represents SQL NULL as NaN even in otherwise-optional
    int/float/string columns - Pydantic's Optional[...] rejects NaN outright
    (it's not a valid int, and "finite number" validation rejects it for
    float too), so every DataFrame-backed endpoint must sanitize through this
    instead of calling df.to_dict("records") directly."""
    return df.astype(object).where(pd.notna(df), None).to_dict("records")


# --------------------------------------------------------------- trading
class Candidate(_Base):
    item: str
    type_id: int
    volume_m3: float
    category: str
    market_group_path: str
    meta_level: Optional[int] = None


class ShortlistItem(_Base):
    item: str
    item_id: int
    category: str
    volume_m3: float
    active: bool = True
    meta_level: Optional[int] = None


class ShortlistRow(_Base):
    item: str
    category: str
    landed_cost: Optional[float]
    net_sell: Optional[float]
    sell_volume: Optional[float]
    own_orders_remaining: float
    profit_per_unit: Optional[float]
    margin: Optional[float]
    profit_per_m3: Optional[float]
    decision: str
    active: bool
    item_id: int
    volume_m3: float
    jita_sell: Optional[float]
    import_cost: Optional[float]
    meta_level: Optional[int] = None
    # Real average daily *market-wide* traded quantity (GitHub issue #100) -
    # see shortlist.average_market_daily_volume / models.ShortlistRow.
    avg_daily_volume: Optional[float] = None
    # The same turnover in ISK - see shortlist.average_market_daily_isk_volume.
    avg_daily_isk_volume: Optional[float] = None
    # Highest hub buy price that still breaks even (GitHub issue #221).
    breakeven_buy_price: Optional[float] = None
    # Not part of the underlying shortlist_snapshot row - computed by the
    # router from storage.get_shortlist_skip_since() +
    # TradingConfig.skip_grace_period_days. None unless this item is
    # currently on an unbroken "No market data"/"Skip" streak (see
    # actions.do_refresh_and_prune_candidates).
    days_until_deactivation: Optional[int] = None


class MarginTrend(_Base):
    recent_avg_margin: float
    baseline_avg_margin: float
    trend_pct: float


class NewCandidateResult(_Base):
    item: str
    category: str
    type_id: int
    volume_m3: float
    paired_days: int
    profitable_days: int
    hit_rate: float
    latest_margin: float
    best_margin: float
    avg_profit_m3: float
    avg_sell_movement: float
    score: float
    recommendation: str
    add: bool
    meta_level: Optional[int] = None


class WalletTransaction(_Base):
    transaction_id: int
    date: str
    type_id: int
    item: str
    is_buy: bool
    quantity: int
    unit_price: float
    total: float
    location_id: int
    location_name: Optional[str] = None


class WalletBalance(_Base):
    role_key: str
    balance: float


class UnlistedStockRow(_Base):
    type_id: int
    item: str
    asset_quantity: float
    sell_order_remaining: float
    unlisted_quantity: float
    # GitHub issue #56: these were added to the underlying dataclass
    # (models.UnlistedStockRow) and actions.py by issue #45, but never
    # added here - FastAPI's response_model silently stripped both fields
    # from the JSON response, so the #45 feature never actually reached the
    # frontend. Keep in sync with models.UnlistedStockRow.
    sell_volume: Optional[float] = None
    margin: Optional[float] = None
    doctrine_shortfall: Optional[float] = None
    doctrine_names: list[str] = []
    production_needed: Optional[float] = None


class UndercutRow(_Base):
    type_id: int
    item: str
    my_price: float
    competitor_price: float
    difference: float


# ------------------------------------------------------------ production
class StockTarget(_Base):
    type_id: int
    type_name: str
    backup_stock: float
    home_market_stock: Optional[float] = None       # configured (the last fixed value for a dynamic row)
    jita_market_stock: Optional[float] = None
    # Dynamic stock targets (docs/DYNAMIC_STOCK_TARGETS_PLAN.md section 10); new fields must be
    # listed here or the response model drops them (P-34).
    target_mode: str = "fixed"
    dynamic_min: Optional[float] = None
    dynamic_max: Optional[float] = None
    effective_home_market_stock: Optional[float] = None
    dynamic_day: Optional[str] = None
    reason: Optional[str] = None
    velocity_source: Optional[str] = None
    velocity_used: Optional[float] = None
    velocity_own: Optional[float] = None
    velocity_market: Optional[float] = None
    margin: Optional[float] = None
    margin_source: Optional[str] = None
    factor: Optional[float] = None
    gate_margin: Optional[float] = None
    gate_blocked: Optional[bool] = None
    max_day_share: Optional[float] = None


class InventoryRow(_Base):
    type_id: int
    type_name: str
    activity: str
    backup_stock: float
    current_stock: float
    total_missing: float
    reserved_for_orders: float = 0.0


class BuyListEntry(_Base):
    type_id: int
    type_name: str
    quantity: float
    unit_price: Optional[float]
    total_price: Optional[float]
    on_hand_pct: float = 0.0
    buy_from: Optional[str] = None
    hub_region_id: Optional[int] = None
    hub_name: Optional[str] = None
    category: Optional[str] = None
    special_order_quantity: float = 0.0
    # Reaction capacity solver (docs/REACTION_CAPACITY_PLAN.md): why the row
    # exists ("capacity" / "inputs" / "formula") and the ISK given up.
    capacity_reason: Optional[str] = None
    isk_given_up: Optional[float] = None
    # Open buy orders in the hub region (engine._annotate_open_buy_orders).
    on_order: float = 0.0
    to_buy: Optional[float] = None
    # "If built" figures for the row detail drawer (engine._annotate_build_option).
    buildable: Optional[bool] = None
    unit_build_cost: Optional[float] = None
    build_margin_home: Optional[float] = None
    buy_reason: Optional[str] = None


class BuildJobEntry(_Base):
    type_id: int
    type_name: str
    blueprint_type_id: int
    activity: str
    quantity: float
    job_runs: int
    job_time_seconds: float
    unit_build_cost: Optional[float]
    decryptor: Optional[str] = None
    tech_level: Optional[str] = None
    job_category: Optional[str] = None
    job_cost: Optional[float] = None
    # Amortized invention cost per unit (Tech II/III only), already part of
    # unit_build_cost; None when the item has no priced invention step.
    invention_cost_per_unit: Optional[float] = None
    margin: Optional[float] = None
    recipe_source: Optional[str] = None
    special_order_quantity: float = 0.0
    # Reaction capacity solver: W1 jobs x runs per job and formulas.
    reaction_jobs: Optional[int] = None
    reaction_runs_per_job: Optional[float] = None
    formulas_owned: Optional[int] = None
    formulas_needed: Optional[int] = None
    formulas_needed_next_window: Optional[int] = None
    formulas_to_buy: Optional[int] = None
    # C-J sell quote and profit per unit after market fees.
    home_sell_price: Optional[float] = None
    profit_per_unit: Optional[float] = None
    # Material multiplier the plan applied to this job's direct materials.
    material_mult: Optional[float] = None


class PullFromStop(_Base):
    location_id: int
    quantity: float


class LogisticsRow(_Base):
    category: str
    location_id: int
    type_id: int
    type_name: str
    needed: float
    available: float
    missing: float
    pull_from: list[PullFromStop] = []
    volume_m3: float = 0.0


class DistributionRow(_Base):
    type_id: int
    type_name: str
    from_location_id: int
    to_category: str
    to_location_id: int
    quantity: float
    volume_m3: float = 0.0


class LogisticsResponse(_Base):
    """`computed` is false while no cached plan exists for the scope (a normal
    state after a restart: the plans live in memory); `rows` is then empty."""
    computed: bool
    rows: list[LogisticsRow]


class DistributionResponse(_Base):
    computed: bool
    rows: list[DistributionRow]


class MarketRestockRow(_Base):
    type_id: int
    type_name: str
    from_location_id: int
    from_location_name: Optional[str] = None
    quantity: float
    volume_m3: float
    home_target: float
    home_listed: float
    home_unlisted: float
    home_short: float


class MarketStatusRow(_Base):
    type_id: int
    type_name: str
    backup_target: float
    backup_current: float
    home_target: Optional[float]
    home_listed: float
    jita_target: Optional[float]
    jita_listed: float


class InventionResult(_Base):
    t1_blueprint_type_id: int
    t1_blueprint_name: str
    product_type_id: int
    product_name: str
    decryptor: str
    probability: float
    output_runs: float
    datacore_cost: float
    decryptor_cost: float
    relic_cost: float
    job_fee: float = 0.0
    total_attempt_cost: float
    expected_cost_per_success: Optional[float]
    expected_cost_per_run: Optional[float]
    me: int
    te: int
    # T3-05 (2026-09-26): None when reducible_material_cost couldn't price
    # every material - see production/invention.py's own comment.
    material_savings_per_run: Optional[float]
    net_cost_per_run: Optional[float]
    preferred_for_runs: bool = False


class AssetPlanBlocker(_Base):
    type_id: int
    type_name: str
    needed: float
    covered: float
    # Location mode only: units of the shortfall lying free at other
    # locations (move them instead of buying/building).
    elsewhere: float = 0.0
    # Capacity-mode reactions: shortfall units that running reaction jobs
    # deliver before the window starts.
    from_jobs: float = 0.0


class AssetPlanJob(_Base):
    type_id: int
    type_name: str
    blueprint_type_id: int
    activity: str
    quantity: float
    job_runs: int
    runs_ready_now: int
    job_time_seconds: float
    unit_build_cost: Optional[float]
    decryptor: Optional[str] = None
    tech_level: Optional[str] = None
    job_category: Optional[str] = None
    invention_cost_per_unit: Optional[float] = None  # see BuildJobEntry
    margin: Optional[float] = None
    stock_coverage: Optional[float] = None
    unlock_time_seconds: float = 0.0
    recommended_slots: Optional[int] = None
    runs_per_slot: Optional[int] = None
    slots_at_runs_per_slot: Optional[int] = None
    runs_ready_at_window: Optional[int] = None
    awaiting_delivery: list[AssetPlanBlocker] = []
    days_to_complete_at_recommended_slots: Optional[float] = None
    recipe_source: Optional[str] = None
    blockers: list[AssetPlanBlocker] = []
    special_order_runs: int = 0
    special_order_ready_runs: int = 0
    special_order_ids: list[str] = []
    special_order_notes: list[str] = []
    doctrine_runs: int = 0
    doctrine_ready_runs: int = 0
    # Reaction capacity solver: owned / needed formula originals.
    formulas_owned: Optional[int] = None
    formulas_needed: Optional[int] = None
    formulas_needed_next_window: Optional[int] = None
    formulas_to_buy: Optional[int] = None
    # C-J sell quote and profit per unit after market fees.
    home_sell_price: Optional[float] = None
    profit_per_unit: Optional[float] = None
    material_mult: Optional[float] = None


class InventionNeedRow(_Base):
    type_id: int
    type_name: str
    t1_blueprint_type_id: int
    t1_blueprint_name: str
    decryptor: str
    probability: float
    output_runs: float
    runs_needed: int
    bpcs_needed: int
    recommended_invention_runs: int
    t2_bpc_owned: int
    t2_bpc_in_progress: int = 0
    stockpile_pct: float
    bpc_target_runs: int = 0
    t1_bpc_target_runs: int = 0
    special_order_runs: int = 0
    from_stock: bool = False


class T1BpcInventionNeedRow(_Base):
    type_id: int
    name: str
    needed: int
    available: int
    missing: int
    bpo_present: bool
    stockpile_pct: float


class T1BpcInventionNeedsResponse(_Base):
    computed: bool
    rows: list[T1BpcInventionNeedRow]


class IndustryJobRow(_Base):
    job_id: int
    type_name: str
    activity: str
    runs: int
    quantity: Optional[float]
    status: str
    start_date: Optional[str]
    end_date: Optional[str]
    remaining_seconds: Optional[float]
    installer_name: str
    output_value: Optional[float] = None
    source: str = "esi"
    manual_id: Optional[int] = None


class CharacterSlotRow(_Base):
    character_name: str
    job_type: str
    total_slots: int
    used_slots: int
    free_slots: int
    excluded_from_planning: bool = False


class OwnedBlueprintRow(_Base):
    type_id: int
    type_name: str
    is_original: bool
    quantity: int
    material_efficiency: int
    time_efficiency: int
    runs: Optional[int]
    source: str = "esi"
    manual_id: Optional[int] = None
    location_id: Optional[int] = None


class ManualBlueprintCopyCostRow(_Base):
    type_id: int
    type_name: str
    purchase_cost: float
    runs: int
    cost_per_run: float


class ManualBlueprintMeTeOverrideRow(_Base):
    type_id: int
    type_name: str
    material_efficiency: int
    time_efficiency: int


class ProductionUnlistedStockRow(_Base):
    """Distinct name from the Trading tool's UnlistedStockRow (same file,
    both schemas live here) - see production/models.py's UnlistedStockRow."""
    type_id: int
    type_name: str
    stock_quantity: float
    # GitHub issue #56 - see the Trading UnlistedStockRow's own comment above.
    sell_volume: Optional[float] = None
    margin: Optional[float] = None
    doctrine_shortfall: Optional[float] = None
    doctrine_names: list[str] = []
    production_needed: Optional[float] = None


class AlchemyComparison(_Base):
    product_type_id: int
    product_type_name: str
    normal_isk_per_hour: Optional[float] = None
    alchemy_isk_per_hour: Optional[float] = None
    alchemy_unrefined_type_id: int
    alchemy_unrefined_type_name: str
    scrapmetal_yield_pct: float


class BuildCandidate(_Base):
    type_id: int
    type_name: str
    activity: str
    build_cost: float
    margin: float
    daily_movement: float
    potential_daily_profit: float
    meta_level: Optional[int] = None
    invention_cost_per_unit: Optional[float] = None
    alchemy_comparison: Optional[AlchemyComparison] = None


class ShipMarginRow(_Base):
    type_id: int
    type_name: str
    activity: str
    home_price: Optional[float] = None
    jita_price: Optional[float] = None
    build_cost: Optional[float] = None
    margin_home: Optional[float] = None
    margin_jita: Optional[float] = None
    meta_level: Optional[int] = None
    invention_cost_per_unit: Optional[float] = None


class MaterialTreeNode(_Base):
    """Recursive - see engine.build_material_tree. Pydantic resolves the
    self-reference in `children` via model_rebuild() below."""
    type_id: int
    type_name: str
    quantity: float
    activity: str
    decryptor: Optional[str] = None
    children: list["MaterialTreeNode"] = []


MaterialTreeNode.model_rebuild()


# --------------------------------------------------------------- ore & minerals
class OreShortlistItem(_Base):
    item_id: int
    item: str
    family: str
    is_ice: bool
    active: bool = True


class OreShortlistRow(_Base):
    item_id: int
    item: str
    family: str
    is_ice: bool
    active: bool
    volume_m3: Optional[float]
    landed_cost: Optional[float]
    yield_pct: Optional[float]
    mineral_value: Optional[float]
    refining_tax: Optional[float]
    net_sell: Optional[float]
    sell_listed_qty: Optional[float]
    profit_per_unit: Optional[float]
    margin: Optional[float]
    profit_per_m3: Optional[float]
    decision: str
    hub_region_id: Optional[int] = None
    hub_name: Optional[str] = None
    breakeven_buy_price: Optional[float] = None


class ReprocessingQuoteRow(_Base):
    name: str
    quantity: int
    type_id: Optional[int]
    category: str
    sell_as_is_value: Optional[float]
    refined_value: Optional[float]
    mineral_value: Optional[float]
    refining_tax: Optional[float]
    decision: str
    error: Optional[str] = None


class ReprocessingQuoteTotals(_Base):
    reprocess_count: int
    total_mineral_value: float
    total_refined_value: float
    total_sell_as_is_value: float
    total_batch_value_optimal: float


class ReprocessingMineralTotal(_Base):
    type_id: int
    name: str
    quantity: int
    unit_sell_price: Optional[float]
    value: Optional[float]


class ReprocessingQuoteResult(_Base):
    rows: list[ReprocessingQuoteRow]
    totals: ReprocessingQuoteTotals
    mineral_totals: list[ReprocessingMineralTotal] = []
    priced_via_fallback: bool = False


class MineralRequirement(_Base):
    type_id: int
    name: Optional[NameText] = None
    required_qty: float


class OrePurchase(_Base):
    type_id: int
    item: str
    family: str
    is_ice: bool
    portions: int
    units: int
    volume_m3: float
    landed_cost_per_unit: float
    total_cost: float
    hub_region_id: Optional[int] = None
    hub_name: Optional[str] = None
    depth_checked: bool = True


class DirectMineralPurchase(_Base):
    type_id: int
    name: str
    quantity: int
    landed_cost_per_unit: float
    total_cost: float
    # GitHub issue #111: added by #106 (issue #102) to the internal
    # refining/models.py dataclass, but never added here - FastAPI's
    # response_model filters out any field this schema doesn't declare, so
    # the backend was computing "Home"/"Jita" correctly the whole time and
    # silently dropping it before it ever reached the frontend, which then
    # fell back to showing "-" for every row.
    source: Optional[str] = None
    hub_region_id: Optional[int] = None
    depth_checked: bool = True


class MineralCoverage(_Base):
    type_id: int
    name: str
    required: float
    from_ore: int
    from_direct: int
    delivered: int
    surplus: float
    short: int = 0
    landed_price_per_unit: Optional[float] = None


class ShoppingByproduct(_Base):
    """A material a shopping list's reprocessing yields that is not on the list
    (both Ore & Minerals and Module Reprocessing)."""
    type_id: int
    name: str
    quantity: int
    unit_value: Optional[float] = None
    total_value: Optional[float] = None
    sources: list[str] = []


class ShoppingListPlan(_Base):
    ore_purchases: list[OrePurchase]
    direct_purchases: list[DirectMineralPurchase]
    coverage: list[MineralCoverage]
    ore_cost: float
    direct_cost: float
    total_cost: float
    lp_cost: float
    all_direct_cost: Optional[float]
    savings_vs_all_direct: Optional[float]
    total_volume_m3: float
    shortfall: bool = False
    approximate: bool = False
    byproducts: list[ShoppingByproduct] = []
    byproduct_value: float = 0.0
    net_cost: float = 0.0
    byproducts_credited: bool = False


class RefinableMineral(_Base):
    type_id: int
    name: str


class RefiningSettings(_Base):
    hub_region_id: int = 10000002
    structure_type: str
    rig_tier: str
    security_status: float
    implant: str
    reprocessing_skill_level: int
    reprocessing_efficiency_skill_level: int
    ore_family_skill_levels: dict[str, int]
    scrapmetal_processing_skill_level: int
    refining_tax_rate: float
    shopping_price_tolerance: float = 0.05
    credit_byproducts: bool = False
    gas_decompression_yield: float = 0.95


# ------------------------------------------------------------ station trading
class StationTradingSettings(_Base):
    station_id: int
    hub_region_id: int = 10000002
    broker_fee_rate: float
    sales_tax_rate: float
    fee_skill_character_id: Optional[int] = None
    min_spread_threshold: float
    min_daily_volume: float
    enforce_shortlist_cap: bool
    max_active_shortlist_items: int


class StationTradingShortlistRow(_Base):
    type_id: int
    name: str
    category: str
    spread_pct: float
    avg_daily_volume: float
    discovered_at: str
    active: bool
    live_buy: Optional[float] = None
    live_sell: Optional[float] = None
    profit_per_unit: Optional[float] = None
    margin: Optional[float] = None
    profit_per_day: Optional[float] = None


class StationTradingUndercutRow(_Base):
    type_id: int
    name: str
    my_price: float
    competitor_price: float
    difference: float


class StationTradingUndercutCheckResult(_Base):
    sell: list[StationTradingUndercutRow]
    buy: list[StationTradingUndercutRow]


class SkillSummary(_Base):
    character_name: str
    levels: Optional[dict[str, int]] = None
    order_slots: Optional[int] = None
    error: Optional[str] = None


# ------------------------------------------------------------------ portfolio
class Doctrine(_Base):
    doctrine_id: str
    name: str
    description: Optional[str] = None
    active: bool
    created_at: Optional[str] = None


class Fitting(_Base):
    fitting_id: str
    doctrine_id: str
    name: str
    hull_type_id: int
    raw_eft: str
    variant_label: Optional[str] = None
    contract_target: int
    stockpile_target: int
    cargo_tolerance_pct: Optional[float] = None
    active: bool
    created_at: Optional[str] = None
    updated_at: Optional[str] = None
    fuel_bay_text: Optional[str] = None
    ship_maintenance_bay_text: Optional[str] = None
    reserve_target: int = 0


class FittingItem(_Base):
    fitting_id: str
    line_no: int
    slot_section: str
    type_id: int
    quantity: float
    is_offline: bool = False


class ParseIssue(_Base):
    line_no: int
    raw_line: str
    issue_kind: str
    message: str


class DeviationRow(_Base):
    contract_id: int
    type_id: int
    kind: str
    severity: str
    expected_qty: float = 0.0
    actual_qty: float = 0.0


class ContractRow(_Base):
    contract_id: int
    source_role: str
    for_corporation: bool
    status: str
    validation_status: str
    issuer_id: Optional[int] = None
    start_location_id: Optional[int] = None
    start_location_name: Optional[str] = None
    title: Optional[str] = None
    price: Optional[float] = None
    date_expired: Optional[str] = None
    matched_fitting_id: Optional[str] = None
    match_score: Optional[float] = None
    synced_at: Optional[str] = None
    source_character_name: Optional[str] = None
    hull_type_id: Optional[int] = None
    hull_name: Optional[str] = None


class ContractHistoryRow(_Base):
    contract_id: int
    source_role: str
    fitting_id: Optional[str] = None
    fitting_name: Optional[str] = None
    hull_type_id: Optional[int] = None
    hull_name: Optional[str] = None
    title: Optional[str] = None
    price: Optional[float] = None
    acceptor_id: Optional[int] = None
    acceptor_name: Optional[str] = None
    date_issued: Optional[str] = None
    date_completed: Optional[str] = None
    source_character_name: Optional[str] = None


class StockpileRow(_Base):
    fitting_id: str
    fitting_name: str
    doctrine_id: str
    doctrine_name: str
    type_id: int
    type_name: str
    slot_section: str
    required_total: float
    available: float
    shortfall: float
    severity: Optional[str] = None
    variant_available: float = 0.0
    variant_names: list[str] = []
    reserve_on_hand: float = 0.0
    reserve_pool: float = 0.0


class AggregatedStockpileRow(_Base):
    type_id: int
    type_name: str
    required_total: float
    available: float
    shortfall: float
    severity: Optional[str] = None
    fitting_count: int
    variant_available: float = 0.0
    variant_names: list[str] = []
    reserve_on_hand: float = 0.0


class ShoppingListRow(_Base):
    type_id: int
    type_name: str
    shortfall: float
    build_cost: Optional[float] = None
    cj_price: Optional[float] = None
    jita_landed_price: Optional[float] = None
    recommended_source: Optional[str] = None
    total_cost: Optional[float] = None
    hub_region_id: Optional[int] = None
    hub_name: Optional[str] = None
    required_total: float = 0.0
    available: float = 0.0
    hub_hangar: float = 0.0
    on_order: float = 0.0
    to_buy: float = 0.0
    buy_type_id: Optional[int] = None
    buy_type_name: Optional[str] = None
    reserve_on_hand: float = 0.0


class FittingStatus(_Base):
    fitting_id: str
    fitting_name: str
    doctrine_id: str
    contract_status: str
    valid_contracts: int
    tolerable_contracts: int
    contract_target: int
    stockpile_status: str
    stockpile_target: int
    worst_stockpile_shortfall_pct: float
    last_synced_at: Optional[str] = None
    assets_available: bool = True
    hull_type_id: int = 0
    hull_name: str = ""
    multibuy_cost: Optional[float] = None
    multibuy_missing: list[str] = []
    assemblable_now: Optional[int] = None
    assemblable_bottleneck: Optional[str] = None
    ready_to_list: Optional[int] = None


class DoctrineStatus(_Base):
    doctrine_id: str
    doctrine_name: str
    overall: str
    contract_rollup: str
    stockpile_rollup: str
    fittings: list[FittingStatus] = []
    home_book_slow: bool = False


class WealthDelta(_Base):
    isk: float
    pct: Optional[float] = None


class PriceJump(_Base):
    type_id: int
    type_name: Optional[str] = None
    previous_price: float
    price: float
    value_change: float


class WealthChange(_Base):
    d1: Optional[WealthDelta] = None
    d7: Optional[WealthDelta] = None
    d30: Optional[WealthDelta] = None
    # Top types whose unit price doubled or halved since yesterday's snapshot.
    price_jumps: list[PriceJump] = []


class PortfolioOverview(_Base):
    trading_realized_profit: float
    trading_average_margin: float
    trading_daily_profit_volatility: Optional[float] = None
    trading_trade_count: int
    production_stock_value: float
    production_stock_targets_configured: bool
    combined_value: float
    # Kept on the snapshot response so old history stays readable. The page
    # shows total_wealth and wealth_change, not combined_value (P1).
    wealth_change: WealthChange = WealthChange()


class PortfolioSnapshotRow(_Base):
    snapshot_date: date
    trading_realized_profit: float
    trading_average_margin: float
    trading_daily_profit_volatility: Optional[float] = None
    trading_trade_count: int
    production_stock_value: float
    production_stock_targets_configured: bool
    combined_value: float
    total_wealth: Optional[float] = None
    wealth_assets_value: Optional[float] = None
    wealth_wallet_balance: Optional[float] = None
    wealth_listed_value: Optional[float] = None
    wealth_contract_value: Optional[float] = None
    wealth_escrow: Optional[float] = None
    wealth_in_production_value: Optional[float] = None


class CharacterMissingWalletScope(_Base):
    character_id: int
    character_name: str


class WealthSync(_Base):
    assets: Optional[str] = None
    blueprints: Optional[str] = None
    listed: Optional[str] = None
    contracts: Optional[str] = None
    wallet: Optional[str] = None
    escrow: Optional[str] = None
    in_production: Optional[str] = None


class TotalWealth(_Base):
    # None (not 0.0) until any owner shares anything with "portfolio" -
    # see portfolio.total_wealth's own docstring. Listed, contract and
    # escrow are 0 when that kind is not shared, and escrow is None when
    # open buys exist but the archived escrow column is still empty.
    total_wealth: Optional[float] = None
    wealth_assets_value: Optional[float] = None
    wealth_blueprints_value: Optional[float] = None
    wealth_wallet_balance: Optional[float] = None
    wealth_listed_value: Optional[float] = None
    wealth_contract_value: Optional[float] = None
    wealth_escrow: Optional[float] = None
    wealth_in_production_value: Optional[float] = None
    wealth_priced_items: int
    wealth_unpriced_items: int
    characters_missing_wallet_scope: list[CharacterMissingWalletScope] = []
    sync: WealthSync = WealthSync()
    # ISK/m3 added to Jita quotes when pricing items (portfolio._priced).
    freight_per_m3: Optional[float] = None


class WealthShareRow(_Base):
    label: str
    value: float
    share: Optional[float] = None


class WealthTopRow(_Base):
    type_id: int
    type_name: str
    quantity: float
    value: float
    share: Optional[float] = None
    owner_name: str
    location_name: str
    component: str


class UnpricedWealthItem(_Base):
    type_id: int
    type_name: Optional[str] = None
    quantity: float
    # Positions (owner x location x pile) summed into this type's row.
    positions: int = 1
    owner_name: str
    location_name: str
    component: str


class CapitalEstimate(_Base):
    # opening, unknown_origin, price_missing, assumed_me, assumed_decryptor,
    # no_layer (nothing in the ledger covers it) or unpriced.
    reason: str
    quantity: float
    market_value: float


class CapitalBucket(_Base):
    key: str
    label: str
    quantity: Optional[float] = None
    cost_basis: Optional[float] = None
    market_value: Optional[float] = None
    unrealized: Optional[float] = None
    # Share of market_value whose cost is tracked.
    coverage: Optional[float] = None
    estimated: bool = False
    reasons: list[CapitalEstimate] = []
    comparison_value: Optional[float] = None


class CapitalTotal(_Base):
    cost_basis: Optional[float] = None
    market_value: Optional[float] = None
    unrealized: Optional[float] = None
    estimated: bool = False
    coverage: Optional[float] = None
    # Bucket keys left out of the total because they lack a cost or a
    # market value (running jobs, escrow not stored yet).
    excluded: list[str] = []


class PortfolioCapital(_Base):
    source: str
    # True when there is no ledger run or the shared owners changed since
    # it: buckets are empty and the total is None until a recompute.
    needs_rebuild: bool = False
    hint: Optional[str] = None
    buckets: list[CapitalBucket] = []
    total: CapitalTotal = CapitalTotal()
    # Start of the ledger; goods held before it are the opening stock.
    cutover_t0: Optional[datetime] = None


class WealthBreakdown(_Base):
    total: Optional[float] = None
    by_owner: list[WealthShareRow] = []
    by_location: list[WealthShareRow] = []
    by_category: list[WealthShareRow] = []
    top: list[WealthTopRow] = []
    unpriced: list[UnpricedWealthItem] = []
    # Every unpriced type; `unpriced` is capped at the first 100 of them.
    unpriced_types: int = 0


class ManualItemPriceRow(_Base):
    type_id: int
    type_name: str
    price: float
    updated_at: str


# ----------------------------------------------------------------------- admin
class AdminTenant(_Base):
    tenant_id: str
    name: str
    created_at: Optional[str] = None


class AdminUser(_Base):
    character_id: int
    character_name: Optional[str] = None
    tenant_id: str
    tenant_name: str
    tool_keys: list[str] = []
    corporation_id: Optional[int] = None
    corporation_name: Optional[str] = None
    alliance_id: Optional[int] = None
    alliance_name: Optional[str] = None
    affiliation_checked_at: Optional[str] = None
    access_suspended: bool = False


class ErrorLogRow(_Base):
    id: int
    tenant_id: Optional[str] = None
    source: str
    message: str
    detail: Optional[str] = None
    path: Optional[str] = None
    created_at: Optional[str] = None


class ErrorLogGroup(_Base):
    source: str
    message: str
    count: int
    tenant_count: int
    first_seen: Optional[str] = None
    last_seen: Optional[str] = None
    detail: Optional[str] = None
    path: Optional[str] = None


# ------------------------------------------------------------ plan payloads
class OrderProgressRow(BaseModel):
    order_id: str
    note: Optional[str] = None
    type_id: int
    type_name: str
    ordered: float
    covered: float
    remaining: float


class AssetPlanOrderProgressRow(OrderProgressRow):
    hangar_covered: float
    job_covered: float
    ready_runs: int
    missing: float
    ready_to_deliver: bool


class ProductionPlan(BaseModel):
    inventory: list[InventoryRow]
    buy_list: list[BuyListEntry]
    build_list: list[BuildJobEntry]
    invention_list: list[InventionNeedRow]
    # T2-02 (business-logic audit, 2026-09-25/26): False means ESI's
    # adjusted-price fetch failed this run, so every BuildJobEntry.job_cost
    # above silently reads 0 rather than its real value - see
    # production/engine.py's _PlanContext for the root cause.
    adjusted_prices_available: bool = True
    # False when a configured solar system has no loaded ESI cost-index
    # catalog (job cost then uses the flat ACTIVITY_MODS rate). Defaults
    # True so an older cached plan without the field shows no warning.
    cost_indices_available: bool = True
    # False when home and hub quotes were both empty despite having types
    # to price. Defaults True for the same older-cache reason.
    prices_available: bool = True
    # Hours since the oldest ESI adjusted-price / cost-index refresh that
    # was still served after a failed refresh; None when fresh.
    price_data_stale_hours: Optional[float] = None
    # C-J prices are Goonmetrics quotes: ESI's book took too long this run.
    home_book_slow: bool = False
    # Material type ids of this plan's recipes that ESI has no adjusted price
    # for: their share of Job Cost reads 0 (informational, numbers unchanged).
    adjusted_prices_missing: list[int] = Field(default_factory=list)
    # Per integrated special-order line item: units claimed from stock and
    # what is left to plan (SPECIAL_ORDERS_INTEGRATION_PLAN.md D3/D16).
    order_progress: list[OrderProgressRow] = []
    # Reaction capacity block (reaction_capacity.plan_payload), only when the
    # switch is on. Free-form dict: its shape is defined by plan_payload and
    # mirrored in frontend/src/api/types.ts (ReactionCapacityBlock).
    reaction_capacity: Optional[dict] = None
    # True once integrated special-order demand changed after this plan was
    # computed (SPECIAL_ORDERS_INTEGRATION_PLAN.md D9) - still shown, with a
    # recompute hint.
    stale: bool = False


class AssetPlan(BaseModel):
    jobs: list[AssetPlanJob]
    # Per integrated special-order line item: hangar / running-job split of
    # the D3 claim, runs ready now and what is still missing (D16).
    order_progress: list[AssetPlanOrderProgressRow] = []
    # Reaction capacity block, see ProductionPlan.reaction_capacity.
    reaction_capacity: Optional[dict] = None
    # Whether readiness counted only stock at each category's build location
    # (ProductionConfig.asset_plan_ready_at_build_location) when computed.
    ready_at_build_location: bool = False
    # See ProductionPlan for the four reliability fields.
    adjusted_prices_available: bool = True
    cost_indices_available: bool = True
    prices_available: bool = True
    price_data_stale_hours: Optional[float] = None
    # C-J prices are Goonmetrics quotes: ESI's book took too long this run.
    home_book_slow: bool = False
    # Material type ids of this plan's recipes that ESI has no adjusted price
    # for: their share of Job Cost reads 0 (informational, numbers unchanged).
    adjusted_prices_missing: list[int] = Field(default_factory=list)
    # True once integrated special-order demand changed after this plan was
    # computed (SPECIAL_ORDERS_INTEGRATION_PLAN.md D9) - still shown, with a
    # recompute hint.
    stale: bool = False


# --------------------------------------------------------- special orders
class SpecialOrder(_Base):
    order_id: str
    note: Optional[str] = None
    net_against_stock: bool
    status: str
    created_at: Optional[str] = None
    item_count: int
    include_in_production: bool = False


class SpecialOrderLineItem(_Base):
    type_id: int
    type_name: str
    quantity: float


class StockOverlapWarningRow(_Base):
    type_id: int
    type_name: str
    current_stock: float


class SpecialOrderComputeResult(BaseModel):
    line_items: list[SpecialOrderLineItem]
    buy_list: list[BuyListEntry]
    build_list: list[BuildJobEntry]
    invention_list: list[InventionNeedRow]
    stock_overlap_warning: list[StockOverlapWarningRow]
    # T2-02 (business-logic audit, 2026-09-25/26): see ProductionPlan's own
    # comment on the same field.
    adjusted_prices_available: bool = True
    cost_indices_available: bool = True
    prices_available: bool = True
    price_data_stale_hours: Optional[float] = None
    # C-J prices are Goonmetrics quotes: ESI's book took too long this run.
    home_book_slow: bool = False
    # Material type ids of this plan's recipes that ESI has no adjusted price
    # for: their share of Job Cost reads 0 (informational, numbers unchanged).
    adjusted_prices_missing: list[int] = Field(default_factory=list)


# ---------------------------------------------------------------- sorting
class ToolDemandRow(_Base):
    tool: str
    wanted_qty: float


class SortingSourceQty(_Base):
    source_label: str
    qty: float


class SortingRow(_Base):
    type_id: int
    type_name: str
    intake_qty: float
    by_source: list[SortingSourceQty]
    wanted_by_tool: list[ToolDemandRow]
    unclaimed: bool


class SortingList(BaseModel):
    rows: list[SortingRow]
    # Why the "reprocess" pot is missing (live C-J pricing failed), else None.
    reprocess_error: Optional[str] = None


class SortingPasteUnresolvedLine(BaseModel):
    line: str
    suggestion: Optional[str] = None


class SortingPasteErrorLine(BaseModel):
    line: str
    error: str


class SortingPasteResult(SortingList):
    unresolved: list[SortingPasteUnresolvedLine]
    errors: list[SortingPasteErrorLine]


class SortingIntakeSource(_Base):
    id: int
    source_kind: str
    owner_name: Optional[str] = None
    hangar_flag: str
    label: Optional[str] = None


class SortingIntakeSourceList(BaseModel):
    sources: list[SortingIntakeSource]


class SortingAvailableCharacters(BaseModel):
    characters: list[str]


class SortingAvailableCorps(BaseModel):
    corps: list[str]


# --------------------------------------------------- module reprocessing
class ModuleShortlistItem(_Base):
    item_id: int
    item: str
    active: bool = True


class ModuleShortlistRow(_Base):
    item_id: int
    item: str
    active: bool
    volume_m3: Optional[float]
    landed_cost: Optional[float]
    yield_pct: Optional[float]
    mineral_value: Optional[float]
    refining_tax: Optional[float]
    net_sell: Optional[float]
    sell_listed_qty: Optional[float]
    profit_per_unit: Optional[float]
    margin: Optional[float]
    profit_per_m3: Optional[float]
    decision: str
    breakeven_buy_price: Optional[float] = None


# Module Reprocessing's Mineral Shopping List - MineralRequirement,
# DirectMineralPurchase and RefinableMineral above are reused as-is (identical
# shapes); these three differ from Ore & Minerals' own OrePurchase/
# MineralCoverage/ShoppingListPlan (ore AND module sources, `category`,
# `from_reprocessing`, `reprocess_cost`).
class ReprocessPurchase(_Base):
    type_id: int
    item: str
    category: str               # "ore" or "module"
    family: Optional[str] = None
    is_ice: bool = False
    portions: int
    units: int
    volume_m3: float
    landed_cost_per_unit: float
    total_cost: float
    hub_region_id: Optional[int] = None
    hub_name: Optional[str] = None
    depth_checked: bool = True


class ReprocessMineralCoverage(_Base):
    type_id: int
    name: str
    required: float
    from_reprocessing: int
    from_direct: int
    delivered: int
    surplus: float
    short: int = 0
    landed_price_per_unit: Optional[float] = None


class ModuleShoppingListPlan(_Base):
    reprocess_purchases: list[ReprocessPurchase]
    direct_purchases: list[DirectMineralPurchase]
    coverage: list[ReprocessMineralCoverage]
    reprocess_cost: float
    direct_cost: float
    total_cost: float
    lp_cost: float
    all_direct_cost: Optional[float]
    savings_vs_all_direct: Optional[float]
    total_volume_m3: float
    shortfall: bool = False
    approximate: bool = False
    byproducts: list[ShoppingByproduct] = []
    byproduct_value: float = 0.0
    net_cost: float = 0.0
    byproducts_credited: bool = False


class ModuleReprocessingSettings(_Base):
    scrapmetal_processing_skill_level: int
    refining_tax_rate: float
    freight_cost_per_m3: float
    min_profit_threshold: float
    min_margin_threshold: float
    ignore_thresholds: bool
    purchase_region_id: int
    input_hub_region_id: int = 10000002
    enforce_shortlist_cap: bool
    max_active_shortlist_items: int
    shopping_price_tolerance: float = 0.05
    credit_byproducts: bool = False


# ------------------------------------------- Import tab (import_planner.py)
class ImportPlanRequest(_Base):
    """At least one limit; both together are allowed."""
    budget_isk: Optional[float] = None
    volume_m3: Optional[float] = None


class ImportPlanLine(_Base):
    type_id: int
    item: str
    category: str
    hub_region_id: Optional[int] = None
    hub_name: str
    units: int
    portions: int
    cost: float
    avg_unit_cost: float
    max_unit_cost: float
    max_hub_price: float
    units_within_cap: int
    listed_units: Optional[float] = None
    volume_m3: float
    net_value: float
    profit: float
    margin: Optional[float] = None
    profit_per_m3: Optional[float] = None
    breakeven_buy_price: Optional[float] = None
    price_cap: Optional[float] = None


class ImportPlanMineral(_Base):
    type_id: int
    name: str
    quantity: int
    unit_value: Optional[float] = None
    value: Optional[float] = None
    home_listed: Optional[float] = None
    exceeds_listed: bool = False


class ImportPlan(_Base):
    lines: list[ImportPlanLine]
    minerals: list[ImportPlanMineral]
    budget_isk: Optional[float] = None
    volume_limit_m3: Optional[float] = None
    total_cost: float
    total_volume_m3: float
    total_mineral_value: Optional[float] = None
    total_net_value: float
    total_profit: float
    margin: Optional[float] = None
    limited_by: str
    candidates: int
    profitable_candidates: int
    home_listed_known: bool = True


# ------------------------------------------------- money endpoints (S2-09, step 1)
# Response models for the Portfolio / hub-freight / realized-profit summary
# endpoints. They only describe what the actions already return: `extra="allow"`
# keeps every field a model does not name (flags, warnings, fees_missing_*),
# numbers are `Number` (int stays int, float stays float: a plain `float` field
# would turn 5 into 5.0 and change the bytes), and the routes use
# `response_model_exclude_unset` so no default is ever added to a response.
Number = Union[int, float]


class _Open(BaseModel):
    model_config = ConfigDict(extra="allow")


class PortfolioRealizedCardRow(_Open):
    tool: str
    profit: Optional[Number] = None
    revenue: Optional[Number] = None
    margin: Optional[Number] = None
    coverage: Optional[Number] = None
    estimated: Optional[bool] = None
    empty: Optional[bool] = None
    sales_count: Optional[int] = None
    fees_missing_sales: Optional[int] = None
    fees_missing_revenue: Optional[Number] = None
    link: Optional[str] = None


class PortfolioRealizedCards(_Open):
    rows: list[PortfolioRealizedCardRow]
    unreported_sales: Optional[Number] = None
    unreported_revenue: Optional[Number] = None
    unreported_profit: Optional[Number] = None
    total: Optional[Number] = None
    fees_missing_sales: Optional[int] = None
    fees_missing_revenue: Optional[Number] = None
    period: Optional[str] = None
    freight: Optional[dict[str, Any]] = None


class PortfolioRealizedHistoryRow(_Open):
    date: str
    total: Number
    cumulative: Number


class PortfolioRealizedHistory(_Open):
    bucket: str
    channels: list[str]
    period: str
    rows: list[PortfolioRealizedHistoryRow]


class PortfolioAttentionItem(_Open):
    key: str
    text: str
    link: str


class PortfolioAttention(_Open):
    items: list[PortfolioAttentionItem]


class HubFreightEntry(_Open):
    region_id: int
    hub: str
    freight_cost_per_m3: Optional[Number] = None


class RealizedChannelSummary(_Open):
    """Summary of the Trading / Station Trading / Doctrine realized-profit
    channels. Only what every variant (including the empty one) carries is
    named; flags and the fees_missing_* figures pass through unchanged."""
    period: Optional[dict[str, Any]] = None
    status: Optional[dict[str, Any]] = None
    realized_profit: Optional[Number] = None
    revenue: Optional[Number] = None
    margin: Optional[Number] = None
    coverage: Optional[Number] = None
    estimated: Optional[bool] = None
    flags: Optional[dict[str, Any]] = None
