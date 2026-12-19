from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional


@dataclass
class StockTarget:
    """One row of the Stock Targets editor."""
    type_id: int
    type_name: str
    backup_stock: float


@dataclass
class InventoryRow:
    """Target vs. current stock for one type.
    `current_stock` is manual entry (storage.manual_stock) plus ESI-derived assets/
    incoming industry jobs at the home location - see engine._current_stock."""
    type_id: int
    type_name: str
    activity: str          # "Reaction" | "Tech I" | "Tech II" | "Input" (no known blueprint)
    backup_stock: float
    current_stock: float
    total_missing: float
    # Units of this item claimed by integrated special orders before the
    # stock target sees any (SPECIAL_ORDERS_INTEGRATION_PLAN.md D3/D12) -
    # already subtracted from current_stock above.
    reserved_for_orders: float = 0.0


@dataclass
class BuildOrBuyDecision:
    type_id: int
    type_name: str
    decision: str           # "Build" | "Buy"
    quantity: float
    unit_buy_price: Optional[float]
    unit_build_cost: Optional[float]
    reason: str             # e.g. "manual override", "no blueprint", "build < buy"


@dataclass
class BuyListEntry:
    type_id: int
    type_name: str
    quantity: float  # already net of on-hand stock - see on_hand_pct
    unit_price: Optional[float]
    total_price: Optional[float]
    # % of this item's *total* demand (quantity + whatever's already on hand)
    # already covered by owned stock across every location (see
    # engine._current_stock) - 0-100. 0 means none of it is on hand yet (or
    # it's a brand-new demand this run); 100 means it's fully covered - for
    # plan_production this means the row wouldn't appear on the Buy List at
    # all, but plan_special_order's own net_against_stock=True mode
    # deliberately still emits a quantity=0/on_hand_pct=100 row for these
    # (confirmed with the user, 2026-09-02: "what's needed" should stay a
    # complete picture even when everything's already on hand).
    on_hand_pct: float = 0.0
    buy_from: Optional[str] = None  # "C-J" | "Jita" | None (no sell order anywhere)
    # Best-hub mode (hub setting ALL_HUBS, #222): the hub a "Jita" buy is
    # priced at. None otherwise (single-hub mode, or bought at C-J).
    hub_region_id: Optional[int] = None
    hub_name: Optional[str] = None
    # Build/rig bucket (job_category: "Capital Components", "Advanced
    # Components", ship sizes, ...) when the item is classifiable that way,
    # else the real SDE item category name (Ship/Module/Material/...). A
    # buildable component's true SDE category is the misleading "Commodity",
    # so build/rig-classifiable rows show that bucket instead - see
    # engine._build_buy_list's own comment.
    category: Optional[str] = None
    # Share of `quantity` that comes from integrated special orders
    # (SPECIAL_ORDERS_INTEGRATION_PLAN.md D8), never above `quantity`.
    special_order_quantity: float = 0.0
    # docs/REACTION_CAPACITY_PLAN.md: why this Buy List row exists when the
    # reaction capacity solver is on. "capacity" = reaction product bought
    # because slots/formulas were not enough; "inputs" = bought with W1 slots
    # free because its reaction inputs were not on hand at the window;
    # "formula" = formula purchase; None = ordinary buy (or the switch is off).
    capacity_reason: Optional[str] = None
    # ISK given up by buying instead of building (capacity rows) or the
    # formula purchase cost (formula rows); None when unknown.
    isk_given_up: Optional[float] = None
    # Share of `quantity` already covered by open buy orders in the hub region
    # (engine._annotate_open_buy_orders); `to_buy` is what is left and is
    # what total_price prices. None = quantity (not annotated).
    on_order: float = 0.0
    to_buy: Optional[float] = None
    # "If built" figures for the row detail drawer (engine._annotate_build_option).
    # buildable: the item has a recipe. unit_build_cost is the raw build cost
    # (engine.unit_cost_detail), not the cheaper of buy and build.
    # build_margin_home: margin if built and sold at C-J (engine.margin_home).
    # buy_reason: why the plan buys it - "no_blueprint", "capacity", "manual",
    # "no_build_cost", "cheaper_to_buy" or "other" (depth limit). All None
    # when the planner did not annotate the row.
    buildable: Optional[bool] = None
    unit_build_cost: Optional[float] = None
    build_margin_home: Optional[float] = None
    buy_reason: Optional[str] = None

    def __post_init__(self):
        if self.to_buy is None:
            self.to_buy = self.quantity


@dataclass
class BuildJobEntry:
    type_id: int
    type_name: str
    blueprint_type_id: int
    activity: str           # "Manufacturing" | "Reaction"
    quantity: float
    job_runs: int
    job_time_seconds: float
    unit_build_cost: Optional[float]  # materials + facility fee, per unit - not the raw facility fee alone (see engine.py's own job_cost local var)
    decryptor: Optional[str] = None  # Tech II only: which decryptor's ME/TE was assumed
    # classify_activity's label for the product ("Tech I", "Tech II",
    # "Reaction", "Faction", ...) - `activity` above is only the EVE job type,
    # this is what the Build List's Tech Level filter groups on.
    tech_level: Optional[str] = None
    job_category: Optional[str] = None  # "where do I start this" grouping - see engine.job_category
    # Facility-fee-only slice of unit_build_cost, per unit (EIV * job_cost_rate,
    # not divided out of unit_build_cost after the fact since t2_memo doesn't
    # retain job_cost_rate separately - see engine._build_build_list). None
    # under the same conditions unit_build_cost is None.
    job_cost: Optional[float] = None
    # Amortized invention cost per unit (Tech II/III only), a slice of
    # unit_build_cost. Always counted - the invented copy is consumed by the
    # job, even when an owned one is used - except when a bought BPC already
    # carries its price. None when there is no priced invention step.
    invention_cost_per_unit: Optional[float] = None
    # GitHub issue #38: margin if built and sold at the C-J (home) sell quote
    # right now (engine.margin_home) - deliberately not margin_jita,
    # Production sells only at C-J (see CLAUDE.md). None if there's no C-J
    # sell quote to check against, same convention as unit_build_cost.
    margin: Optional[float] = None
    # "alchemy" when the buy-vs-build engine picked this item's "Unrefined X"
    # alchemy formula over its normal Reaction recipe (engine._unit_cost /
    # _expand_all), None for every ordinary row. On an alchemy row type_id/
    # type_name/blueprint_type_id are the "Unrefined X" intermediate and its
    # formula - that's the job actually queued in EVE; the target item comes
    # out of reprocessing it afterwards.
    recipe_source: Optional[str] = None
    # Share of `quantity` (product units) that comes from integrated special
    # orders (SPECIAL_ORDERS_INTEGRATION_PLAN.md D8), never above `quantity`.
    special_order_quantity: float = 0.0
    # docs/REACTION_CAPACITY_PLAN.md: W1 jobs and runs/job from the capacity
    # solver (None when the switch is off or this is not a reaction row).
    reaction_jobs: Optional[int] = None
    reaction_runs_per_job: Optional[float] = None
    formulas_owned: Optional[int] = None
    formulas_needed: Optional[int] = None
    # Capacity mode: formulas the next window's jobs need, and how many the
    # Buy List buys for this recipe (D11 buys the next window's now).
    formulas_needed_next_window: Optional[int] = None
    formulas_to_buy: Optional[int] = None
    # C-J sell quote and profit per unit after cfg.market_fees (the same fee
    # rule as margin). None without a C-J sell quote or a unit cost.
    home_sell_price: Optional[float] = None
    profit_per_unit: Optional[float] = None
    # Material multiplier the plan already applied to this job's direct
    # materials (blueprint ME, including a manual ME/TE override, times the
    # structure and rig). Logistics reads this instead of recomputing it:
    # a recompute cannot see the override and falls back to ME 10. None on
    # a hand-built job, which then uses that recompute.
    material_mult: Optional[float] = None


@dataclass
class InventionNeedRow:
    """One row of the Invention tab's 'what to invent' list: how many
    invention runs to queue for a Tech II item's T1 blueprint so the
    resulting BPCs cover the manufacturing runs the Bauliste needs - see
    engine.plan_production's invention_list."""
    type_id: int             # Tech II product's own (manufacturing) blueprint's product type
    type_name: str
    t1_blueprint_type_id: int
    t1_blueprint_name: str
    decryptor: str
    probability: float
    output_runs: float       # BPC runs produced per successful invention
    runs_needed: int         # max(0, bpc_target_runs - t2_bpc_owned - t2_bpc_in_progress) - the one combined demand (shortfall + buffer) still to cover with new BPCs
    bpcs_needed: int         # ceil(runs_needed / output_runs)
    recommended_invention_runs: int  # ceil(bpcs_needed / probability) - expected attempts to actually queue now
    # Buffered T2 BPC-run target: ceil(bpc_inventory * ceil(stockpile_quantity / product_qty))
    # on the standing-target path (plan_production), or the order's own manufacturing
    # runs on the special-order path (bpc_buffer_multiplier=1.0 and stockpile_quantity
    # == missing). Never below today's shortfall runs; a fully-stocked item still keeps
    # this BPC-on-hand buffer. See engine._invention_need_row.
    bpc_target_runs: int = 0
    # Independent T1 forward buffer: ceil(bpc_inventory * base T1 invention runs),
    # where base T1 runs are sized from the unbuffered manufacturing target, never
    # from recommended_invention_runs (that would compound 4x T2 * 4x T1 = 16x)
    # and never netted against owned T2 BPCs. invention_logistics /
    # t1_bpc_invention_needs sum this per t1_blueprint_type_id as T1 "needed".
    t1_bpc_target_runs: int = 0
    # GitHub issue #114: total remaining *runs* across every owned copy of
    # the *invented* T2 blueprint (the invention recipe's own product_
    # type_id, not `type_id` above - that's the manufactured item), owned
    # anywhere (not just the invention station - this is "do I even still
    # need to invent more at all", independent of where a copy happens to be
    # sitting). Despite the field's own name, this is a run count, not a
    # copy count (storage.available_blueprint_copies - confirmed real bug,
    # 2026-08-30: one manufacturing run consumes one run from a T2 BPC, same
    # as invention consuming one run from a T1 BPC, so a copy's own run
    # count is what actually represents remaining manufacturing capacity,
    # not how many separate copies happen to exist).
    t2_bpc_owned: int = 0
    # Expected T2 BPC runs from invention jobs still running (active/paused/
    # ready, activity 8) for this T2 blueprint: SUM(job runs x ESI's per-job
    # probability) x output_runs of the decryptor this row recommends (ESI
    # does not report the decryptor a job used). Counts like owned runs.
    t2_bpc_in_progress: int = 0
    # (t2_bpc_owned + t2_bpc_in_progress) as a % (>=0, deliberately *not* capped at 100 - confirmed
    # with the user, 2026-08-31: owning more than the target is a real,
    # useful signal, not something to flatten away) of bpc_target_runs, the
    # same buffered target runs_needed nets against (since 2026-10-04; it
    # used to be the unbuffered target, so a full 4x buffer read 400%) -
    # both sides share the same unit (manufacturing runs of the T2/T3
    # blueprint), no conversion through output_runs. A zero configured
    # target with owned BPC runs is 100% (covered, nothing to cover), not a
    # hardcoded 0% next to a non-zero T2 BPCs Owned column. Not the
    # manufactured end product's own current_stock/backup_stock (that
    # answers "is the shelf full of finished items", a different question
    # from "how well-stocked am I on invented BPC runs"), and not
    # bpcs_needed either (the current *shortfall*, which collapses to 0 the
    # moment the end product happens to be fully stocked, and otherwise is
    # usually a tiny integer) - both of those, and an earlier attempt that
    # divided the fixed target through output_runs into "number of discrete
    # invented BPCs" (often just 1, since a single invented BPC frequently
    # covers the whole backup_stock target on its own), landed on nothing
    # but 0%/100% in practice (confirmed real bug, 2026-08-30).
    stockpile_pct: float = 0.0
    # T2 BPC target runs added for integrated special orders, unbuffered
    # (SPECIAL_ORDERS_INTEGRATION_PLAN.md D6/D10) - already inside
    # bpc_target_runs above.
    special_order_runs: int = 0
    # Tech III only: True for a row that invents from relics already in
    # stock in a grade other than the most profitable one
    # (engine._use_stocked_relics). Its t1_bpc_target_runs never exceeds
    # that stock, so it never adds a relic to the Buy List.
    from_stock: bool = False


@dataclass
class T1BpcInventionNeedRow:
    """One row per T1 blueprint currently needed for invention (GitHub issue
    #114) - the T1-blueprint-only slice of invention_logistics' combined
    datacore/decryptor/T1-BPC LogisticsRow list, which mixing all three
    together made it hard to see "how many BPC runs am I short on the thing
    that actually matters" at a glance. Also adds a BPO-presence check
    invention_logistics has no reason to compute (it only cares about
    copies, the actual invention input) - if bpo_present is True, a missing
    copy can be reprinted on site instead of imported/bought."""
    type_id: int
    name: str
    needed: int       # total T1 BPC runs to keep on stock (t1_bpc_target_runs, summed across every stock target that invents from this T1 blueprint - the independent 1x-base forward buffer, not recommended_invention_runs)
    available: int    # BPC copies currently at cfg.invention_location_id
    missing: int       # max(0, needed - available)
    bpo_present: bool  # an original BPO of this type sits at cfg.invention_location_id too
    # available as a % of needed - same "how well-stocked am I" question the
    # T2 table's own stockpile_pct (above) answers for T2 BPC runs, mirrored
    # here for the T1 side (GitHub issue, reported live 2026-08-31: no
    # equivalent existed on this table at all). Deliberately uncapped above
    # 100% for the same reason as stockpile_pct above - owning more than
    # `needed` is a real signal, not something to flatten to a same-looking
    # 100%.
    stockpile_pct: float = 0.0


@dataclass
class AssetPlanBlocker:
    """A direct material of an AssetPlanJob whose physically-on-hand stock
    did not fully cover this job's current-round claim when its turn came
    in engine._allocate_ready_runs - i.e. why some of job_runs are not in
    runs_ready_now. needed is this job's claim; covered is what was still
    free for it then, not the market-wide pool: a unit given to a job
    further behind shows up as uncovered here even if it physically
    exists."""
    type_id: int
    type_name: str
    needed: float
    covered: float
    # Location mode (ProductionConfig.asset_plan_ready_at_build_location):
    # how much of needed - covered lies free at other locations.
    elsewhere: float = 0.0
    # Capacity-mode reactions: units of needed - covered that reaction jobs
    # ending before the window deliver (engine._allocate_ready_runs
    # extra_pool). A material they fully cover is not a blocker; it is
    # listed in AssetPlanJob.awaiting_delivery instead.
    from_jobs: float = 0.0


@dataclass
class AssetPlanJob:
    """One row of the asset-aware Bauliste (engine.plan_asset_optimized): like
    BuildJobEntry, but job_runs is netted against real owned stock at *every*
    level of the recursive bill of materials (not just the top-level stock
    target), and runs_ready_now says how many of those runs can start right
    now vs. are blocked waiting on a scarcer material."""
    type_id: int
    type_name: str
    blueprint_type_id: int
    activity: str            # "Manufacturing" | "Reaction"
    quantity: float
    job_runs: int             # runs actually needed after netting stock against pooled demand
    runs_ready_now: int       # of job_runs, how many the *scarcest* direct material covers right now
    job_time_seconds: float
    unit_build_cost: Optional[float]  # materials + facility fee, per unit - not the raw facility fee alone (see engine.py's own job_cost local var)
    decryptor: Optional[str] = None
    tech_level: Optional[str] = None  # see BuildJobEntry.tech_level
    job_category: Optional[str] = None  # "where do I start this" grouping - see engine.job_category
    invention_cost_per_unit: Optional[float] = None  # see BuildJobEntry
    # GitHub issue #38: margin if built and sold at the C-J (home) sell quote
    # right now (engine.margin_home) - see BuildJobEntry's own field comment
    # for why margin_home, not margin_jita.
    margin: Optional[float] = None
    # How much of this item's own current demand is already covered - for a
    # stock target, owned stock plus units already listed on the market
    # (1 - missing / target); 0 (nothing covered) to 1 (fully covered) - see
    # engine.plan_asset_optimized's stock_coverage_by_id docstring for the
    # two different denominators this can come from (a configured stock
    # target's backup/home/Jita goal, or - for a pure intermediate component
    # with no target of its own - the pooled demand of the round it was
    # queued in). None only if neither applies (shouldn't happen for an item
    # that made it into the jobs list at all). This is distinct from
    # runs_ready_now/job_runs ("Blocked"), which is about whether *this
    # item's own* materials are available to build it - stock_coverage is
    # about how much of *this item itself* is already sitting in inventory.
    # Deliberately *not* factored into the jobs list's own sort order (still
    # job_runs desc) - see engine.plan_asset_optimized's docstring for why -
    # but it is the last tie-break for which jobs start first when there
    # are fewer free slots than jobs (engine._allocate_slots_min_makespan).
    stock_coverage: Optional[float] = None
    # How much currently-blocked job time (seconds) elsewhere in the plan
    # would newly become workable if this job's own product became
    # available - user request 2026-09-22 ("priorisieren, dass in der
    # naechsten Stage moeglichst viele Jobs moeglich werden ... jobtime
    # gewichtet"), computed by engine._unlock_time_by_type. Credits a parent
    # job's *blocked* time (job_time_seconds scaled to just the
    # (job_runs - runs_ready_now) portion, not its full build time) to
    # whichever of that parent's own blockers is the *sole remaining one in
    # its own category* (Reactions/Advanced Components/Capital Components -
    # a raw-buy material or anything else without a job_category is dropped
    # before that check and never credited) - so a Reaction feeding a
    # Component counts (cross-category, the motivating example), but a
    # second unresolved same-category blocker on that same parent withholds
    # credit from both until only one is left. 0.0 (not None) for a job
    # that unlocks nothing right now, including every job outside the slot-
    # recommendation categories (only consulted for which jobs start first
    # when there are fewer free slots than jobs - see recommended_slots).
    unlock_time_seconds: float = 0.0
    # How many of your currently-free character job slots (see
    # engine._free_slots_by_category) to use for this job's ready runs.
    # Split so the pool's ready work finishes as early as possible
    # (engine._allocate_slots_min_makespan, user request 2026-10-10): every
    # job gets one slot (if the pool is smaller than the job count, the
    # highest-unlock / longest jobs start first and the rest get 0), then
    # each extra slot goes to whichever job currently takes longest per
    # slot. Never more than runs_ready_now. Every free slot is used;
    # ProductionConfig.asset_plan_slot_days_target caps runs_per_slot below,
    # not the slot count. Only set for job_category in
    # engine._SLOT_RECOMMENDATION_CATEGORIES (Reactions/Advanced
    # Components/Capital Components - user request 2026-08-15) and only when
    # runs_ready_now > 0 (nothing to split otherwise) - None everywhere else.
    recommended_slots: Optional[int] = None
    # Runs to queue on the fullest recommended slot (engine._slot_split):
    # ready runs spread so the split adds up to exactly runs_ready_now,
    # capped so one slot never runs longer than
    # ProductionConfig.asset_plan_slot_days_target (and, for capacity-mode
    # reactions, never more than the solver's runs per job). When a cap
    # bites, every slot runs runs_per_slot and the rest waits for the next
    # round. None whenever recommended_slots is 0 or None.
    runs_per_slot: Optional[int] = None
    # How many of the recommended slots run runs_per_slot; the other
    # recommended_slots - slots_at_runs_per_slot run one run less. Together
    # they never ask for more runs than runs_ready_now (2026-12-05: a plain
    # slots x runs_per_slot did, and the last job lacked inputs).
    slots_at_runs_per_slot: Optional[int] = None
    # Capacity-mode reactions only (user decision 2026-12-18): runs on top of
    # runs_ready_now whose inputs reaction jobs ending before the window
    # deliver (reaction_capacity.WindowState.on_hand_from_jobs). The solver
    # counts that output as on hand at the window start, so the slot split
    # (recommended_slots, runs_per_slot) covers runs_ready_now +
    # runs_ready_at_window. None outside capacity mode.
    runs_ready_at_window: Optional[int] = None
    # The materials those runs wait for (needed, covered = hangar now,
    # from_jobs = from the running jobs).
    awaiting_delivery: list[AssetPlanBlocker] = field(default_factory=list)
    # Calendar days one slot of the recommended split runs
    # (runs_per_slot x time per run / 86400) - never above the days target
    # unless a single run is longer than it. Always
    # computed when recommended_slots is set and > 0 - not gated on
    # asset_plan_slot_days_target being configured; that setting only
    # changes how slots are allocated, not whether this number is shown.
    # None when recommended_slots is 0 or None (job outside the
    # recommendation categories, or the pool had zero free slots for it).
    days_to_complete_at_recommended_slots: Optional[float] = None
    # "alchemy" when the buy-vs-build engine picked this item's "Unrefined X"
    # alchemy formula over its normal Reaction recipe (engine._unit_cost /
    # plan_asset_optimized's own _run_rounds), None for every ordinary row -
    # same convention as BuildJobEntry.recipe_source. On an alchemy row
    # type_id/type_name/blueprint_type_id are the "Unrefined X" intermediate
    # and its formula - that's the job actually queued in EVE; the target
    # item comes out of reprocessing it afterwards.
    recipe_source: Optional[str] = None
    # Direct materials that still short this job (needed > covered). Empty
    # when every run is ready now. Originally display-only (Blocked-column
    # tooltip) and still never feeds this job's *own* sizing/readiness - but
    # since 2026-09-22, engine._unlock_time_by_type reads every *other*
    # job's blockers list to compute this job's own unlock_time_seconds
    # (recommended_slots priority) - see that function's docstring. Keep
    # this list populated/accurate even in a future fast path that doesn't
    # need it for display; the slot-priority feature depends on it too now.
    blockers: list[AssetPlanBlocker] = field(default_factory=list)
    # Share of job_runs / runs_ready_now that comes from integrated special
    # orders (engine.plan_asset_optimized's order pass,
    # SPECIAL_ORDERS_INTEGRATION_PLAN.md D4/D7); the rest is stock-target
    # demand. Order runs get readiness and slots first.
    special_order_runs: int = 0
    special_order_ready_runs: int = 0
    # Orders whose demand reaches this job (oldest first), and their notes
    # in the same order ("" for an order without a note).
    special_order_ids: list[str] = field(default_factory=list)
    special_order_notes: list[str] = field(default_factory=list)
    # Share of job_runs / runs_ready_now from stock targets that are part of
    # an active doctrine fitting (hull or fitted item - engine.plan_asset_
    # optimized's doctrine pass, user request 2026-10-30). Those runs get
    # readiness and slots after special orders, before every other target.
    doctrine_runs: int = 0
    doctrine_ready_runs: int = 0
    # docs/REACTION_CAPACITY_PLAN.md: owned / needed formula originals when
    # the capacity solver sized this reaction job (None when switch off).
    formulas_owned: Optional[int] = None
    formulas_needed: Optional[int] = None
    # Capacity mode: formulas the next window's jobs need, and how many the
    # Buy List buys for this recipe (D11 buys the next window's now).
    formulas_needed_next_window: Optional[int] = None
    formulas_to_buy: Optional[int] = None
    # See BuildJobEntry: C-J sell quote and profit per unit after market fees
    # for the same item `margin` is computed on (engine.home_sell_and_profit).
    home_sell_price: Optional[float] = None
    profit_per_unit: Optional[float] = None
    # See BuildJobEntry.material_mult.
    material_mult: Optional[float] = None


@dataclass
class PullFromStop:
    """One place a logistics row should take `quantity` of its missing
    material from. `quantity` is the amount to move, not the pile sitting
    there. A row's stops, in order, cover its missing amount until stock
    runs out."""
    location_id: int
    quantity: float


@dataclass
class LogisticsRow:
    """One row of the Logistik tab: how much of a material is needed *right
    at the structure* a job_category is assigned to, for the direct (one
    level, non-recursive - see engine.logistics_status) materials of every
    currently-planned job in that category, netted against what's actually
    sitting at that structure right now (ESI assets, that specific
    location_id only)."""
    category: str
    location_id: int
    type_id: int
    type_name: str
    needed: float
    available: float
    missing: float
    # Where to pull the missing units from, in the order they should be
    # moved: the warehouse, then other category stations' surplus (largest
    # first), then a category's former stations. Each stop carries the
    # quantity to take there. Later rows of the same material see what
    # earlier rows already claimed. Empty when nothing is missing or no
    # other place holds any.
    pull_from: list[PullFromStop] = field(default_factory=list)
    # Volume (packaged for ships/capital modules, engine._haul_volume) of
    # `missing` - how many m3 actually need to be freighted in, not just the
    # raw unit count.
    volume_m3: float = 0.0


@dataclass
class DistributionRow:
    """One row of the Logistik tab's Distribution section (GitHub issue #4):
    a recommended move of `quantity` units of `type_id` from the configured
    distribution source (ProductionConfig.distribution_source_location_id,
    falls back to home_location_id) to a category's own assigned station,
    where that category is currently short. See engine.
    distribution_recommendations - when the source can't cover every
    shortfall for the same item, the largest one is covered first."""
    type_id: int
    type_name: str
    from_location_id: int
    to_category: str
    to_location_id: int
    quantity: float
    volume_m3: float = 0.0


@dataclass
class MarketRestockRow:
    """One row of the Logistics tab's Market Restock section: move `quantity`
    of a stock target with a home market target from `from_location_id` to
    the home structure (C-J) so it can be listed there - see engine.
    market_restock. from_location_id is always a Structure per Category
    station or one of their former ones.
    home_target/home_listed/home_unlisted/home_short are the item's own
    figures, repeated on every source row of that item."""
    type_id: int
    type_name: str
    from_location_id: int
    from_location_name: Optional[str]
    quantity: float
    volume_m3: float
    home_target: float
    home_listed: float
    home_unlisted: float  # physically at C-J, not listed - see do_unlisted_stock
    home_short: float     # what C-J still lacks after listed + unlisted stock


@dataclass
class MarketStatusRow:
    """One row of the Marktstatus tab: personal stock vs. backup target, and
    home/Jita *market-listed* stock (your own open sell order volume, not
    owned inventory) vs. their own targets."""
    type_id: int
    type_name: str
    backup_target: float
    backup_current: float
    home_target: Optional[float]
    home_listed: float
    jita_target: Optional[float]
    jita_listed: float


@dataclass
class InventionResult:
    t1_blueprint_type_id: int
    t1_blueprint_name: str
    product_type_id: int
    product_name: str
    decryptor: str
    probability: float
    output_runs: float
    datacore_cost: float
    decryptor_cost: float
    # Cost of t1_blueprint_type_id itself, ONLY when it's a Tech III relic
    # (production/constants.py's ANCIENT_RELIC_CATEGORY_ID) - always 0.0 for
    # a genuine T1 blueprint (Tech II), matching that case's existing,
    # deliberate "ignore BPC copy cost" simplification (see production/
    # invention.py's own module docstring for why the two cases differ -
    # a relic must be bought fresh per attempt, a T1 BPC is usually a
    # near-free reprint of an already-owned BPO). Confirmed real bug fix,
    # reported by a user, 2026-08-30 - this used to be silently 0.0 for
    # relics too, materially overstating Tech III invention profitability.
    relic_cost: float
    total_attempt_cost: float
    expected_cost_per_success: Optional[float]  # total_attempt_cost / probability
    expected_cost_per_run: Optional[float]       # expected_cost_per_success / output_runs
    me: int                                      # resulting BPC material efficiency
    te: int                                      # resulting BPC time efficiency
    # (me/100) * reducible_material_cost_per_run, 0 if not supplied (caller
    # passed 0.0 to deliberately ignore ME savings), None if it couldn't be
    # computed at all (T3-05: reducible_material_cost found a genuinely
    # unpriced material - an honest "unknown", not a silent 0).
    material_savings_per_run: Optional[float]
    net_cost_per_run: Optional[float]             # expected_cost_per_run - material_savings_per_run
    # Invention job fee + (T1 blueprint only) the one-run copy job fee, per
    # attempt (invention.attempt_job_fee), included in total_attempt_cost.
    # 0 when ESI adjusted prices were unavailable.
    job_fee: float = 0.0
    # True when invention.rank put this row first over a cheaper one because
    # its BPC has more runs (within RUNS_PREFERENCE_FRACTION).
    preferred_for_runs: bool = False


@dataclass
class IndustryJobRow:
    """One active industry job (character or corp), shown individually even
    if several jobs build the same item."""
    job_id: int
    type_name: str
    activity: str            # "Manufacturing" | "Reaction" | "Invention" | "TE/ME Research" | "Copying"
    runs: int
    quantity: Optional[float]  # runs * product qty/run, None if unknown (e.g. research jobs have no product)
    status: str
    start_date: Optional[str]
    end_date: Optional[str]
    remaining_seconds: Optional[float]
    installer_name: str
    # quantity x unit price, priced the same way engine.stock_value prices
    # owned stock (C-J sell quote, falling back to Jita sell quote) - None if
    # quantity itself is None (no product - research/copying jobs) or if
    # neither market has a sell quote right now.
    output_value: Optional[float] = None
    source: str = "esi"        # "esi" | "manual" (docs/MANUAL_TRACKING_PLAN.md phase 6)
    manual_id: Optional[int] = None   # this row's manual_industry_jobs.id, only set when source == "manual"


@dataclass
class CharacterSlotRow:
    character_name: str
    job_type: str             # "Manufacturing" | "Reactions" | "Science"
    total_slots: int
    used_slots: int
    free_slots: int
    # GitHub issue #39: excluded from _free_slots_by_category's pool (and
    # therefore plan_asset_optimized's slot-splitting) when True - still
    # returned here (not filtered out) so Slots.tsx can display and toggle
    # the exclusion per character.
    excluded_from_planning: bool = False


@dataclass
class OwnedBlueprintRow:
    """One owned blueprint (character or corp), aggregated across every
    location - see production/actions.py do_list_owned_blueprints. An ESI
    row (source="esi") still aggregates across locations (location_id=None)
    exactly as before phase 5; a manual row (source="manual", docs/
    MANUAL_TRACKING_PLAN.md phase 5) is its own row, one per manual_id, with
    its own real location_id - manual entries are never merged together or
    with ESI rows, since each is independently editable/deletable."""
    type_id: int
    type_name: str
    is_original: bool         # True = BPO (runs == -1 in ESI's model), False = BPC
    quantity: int              # count of copies at this (type_id, is_original, me, te, runs) grouping
    material_efficiency: int
    time_efficiency: int
    runs: Optional[int]        # None for a BPO (infinite), remaining run count for a BPC
    source: str = "esi"        # "esi" | "manual"
    manual_id: Optional[int] = None   # this row's manual_owned_blueprints.id, only set when source == "manual"
    location_id: Optional[int] = None  # only set when source == "manual" - an ESI row stays location-aggregated


@dataclass
class ManualBlueprintCopyCostRow:
    """One manually-registered blueprint-copy purchase cost (GitHub issue
    #40) - the Blueprints page's second table. `type_id` is the *product*
    built from the copy, not the blueprint's own type_id (see
    docs/phase1_schema.sql's manual_blueprint_copy_costs schema comment)."""
    type_id: int
    type_name: str
    purchase_cost: float
    runs: int
    cost_per_run: float  # purchase_cost / runs, computed for display convenience


@dataclass
class ManualBlueprintMeTeOverrideRow:
    """One manually-registered blueprint ME/TE override (confirmed with the
    user 2026-09-16) - the Blueprints page's third table. `type_id` is the
    *product* built from the blueprint, not the blueprint's own type_id (see
    docs/phase1_schema.sql's manual_blueprint_me_te_overrides schema
    comment)."""
    type_id: int
    type_name: str
    material_efficiency: int
    time_efficiency: int


@dataclass
class UnlistedStockRow:
    """A stock target with physical stock at cfg.home_location_id (C-J) but
    NO open sell order there at all - see production/actions.py do_unlisted_stock.
    sell_volume/margin: the structure's own (everyone's) current sell-order
    volume at C-J and margin_home (see engine.margin_home) - None when either
    couldn't be fetched (e.g. no docking access, no home sell quote yet)."""
    type_id: int
    type_name: str
    stock_quantity: float
    sell_volume: Optional[float] = None
    margin: Optional[float] = None
    # Units the doctrine stockpile is currently short of, and the doctrines
    # short of it (doctrine.engine.doctrine_needs_by_type) - a warning badge
    # so stock a doctrine needs is not listed. None / [] when not needed.
    doctrine_shortfall: Optional[float] = None
    doctrine_names: list[str] = field(default_factory=list)
    # Units Production still has to buy (last Build List's buy list,
    # production.engine.production_needs_by_type) - a second warning badge.
    production_needed: Optional[float] = None


@dataclass
class AlchemyComparison:
    """Live ISK/hour comparison between a Reaction product's normal recipe
    and its alchemy ("Unrefined X") alternative, if one exists - see
    engine.find_alchemy_alternative/compare_alchemy_profitability. Purely
    informational (ProductionConfig.alchemy_reactions_enabled gates whether
    this is computed/shown at all) - this row is a sell-price ISK/hour
    figure and is not what picks a recipe. The real pick lives in
    engine._alchemy_unit_cost, which values the byproduct at what it would
    cost to source rather than what it would sell for, so the two
    deliberately answer different questions and need not agree (see
    BuildJobEntry.recipe_source for what was actually chosen)."""
    product_type_id: int
    product_type_name: str
    normal_isk_per_hour: Optional[float]     # None if normal recipe's inputs have no price data
    alchemy_isk_per_hour: Optional[float]     # None if alchemy path unavailable/no price data
    alchemy_unrefined_type_id: int
    alchemy_unrefined_type_name: str
    scrapmetal_yield_pct: float                # the yield_pct actually used (REFINING_CONFIG-derived), for display/audit


@dataclass
class BuildCandidate:
    """A manufacturable item, not currently a configured stock target, where
    building clearly beats buying right now - see engine.discover_build_candidates.
    Ranked by potential_daily_profit, not margin - see that function's
    docstring for why margin alone isn't a useful ranking."""
    type_id: int
    type_name: str
    activity: str
    build_cost: float
    margin: float
    daily_movement: float
    potential_daily_profit: float
    meta_level: Optional[int]
    alchemy_comparison: Optional[AlchemyComparison] = None
    invention_cost_per_unit: Optional[float] = None


@dataclass
class ShipMarginRow:
    """Production's Margin page - engine.discover_ship_margins (list of every
    ship) and engine.item_margin_detail (search, any item) both produce this
    same shape. Unlike BuildCandidate, not gated by min_margin/existing-
    stock-target status - a pure information view, see discover_ship_margins'
    own docstring."""
    type_id: int
    type_name: str
    activity: str
    home_price: Optional[float]
    jita_price: Optional[float]
    build_cost: Optional[float]
    margin_home: Optional[float]
    margin_jita: Optional[float]
    meta_level: Optional[int] = None
    invention_cost_per_unit: Optional[float] = None


@dataclass
class SpecialOrder:
    """One row of the Special Orders list (Production tool) - a one-off
    build order, tracked separately from the permanent stock_targets list.
    See engine.plan_special_order for the computed Buy/Build/Invention
    breakdown, kept separate from this header row (not persisted -
    recomputed on demand, same "last computed plan" convention as the
    regular Bauliste, see api/routers/production.py).
    `include_in_production`: when True and status is open, the order also
    feeds the regular Build/Buy and Asset-Optimized lists (see
    docs/SPECIAL_ORDERS_INTEGRATION_PLAN.md). While integrated,
    net_against_stock is forced on."""
    order_id: str
    note: Optional[str]
    net_against_stock: bool
    status: str  # "open" | "done"
    created_at: Optional[str]
    item_count: int
    include_in_production: bool = False


@dataclass
class SpecialOrderLineItem:
    """One ordered item within a SpecialOrder - what was actually asked
    for, as opposed to BuyListEntry/BuildJobEntry (what it takes to
    fulfil it)."""
    type_id: int
    type_name: str
    quantity: float


@dataclass
class StockOverlapWarningRow:
    """One item flagged by plan_special_order's net_against_stock=True
    overlap check: reachable from both this order's own material tree and
    the configured stock_targets' own tree, and currently has stock on
    hand right now - see plan_special_order's own docstring for exactly
    what this does/doesn't prove."""
    type_id: int
    type_name: str
    current_stock: float
