"""Reaction-layer capacity solver (docs/REACTION_CAPACITY_PLAN.md phase 1c/3).

Pure mixed-integer program over **two** reaction windows (D13): W1 is the
next window (executed), W2 is a continuous preview. Intermediates reacted
in W1 can feed composites in W2. Subject to slots, owned formulas, job size
``fit``, and inputs that must be on hand at each window's start. Style
matches ``pi/chain_plan.py`` and ``refining/optimizer.py``
(``scipy.optimize.linprog`` + HiGHS integrality).

Only ``jobs1`` and ``new_formulas`` are integer; ``jobs2`` stays continuous
(plan: W2 is a preview). Shadow prices come from LP duals; chaining
compares continuous LP objectives on the same basis. Window helpers read
already-synced industry-job / character-slot tables; they never call ESI.

Phase 3 adds ``build_layer`` / ``build_window`` (from a plan context) and
``plan_payload`` so the planners can wire the solution behind
``reaction_capacity_enabled``.
"""
from __future__ import annotations

import copy
import math
import threading
import warnings
from dataclasses import dataclass, field, fields, is_dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Optional, Sequence

import numpy as np
from scipy.optimize import OptimizeResult, OptimizeWarning, linprog

from .. import storage
from . import jobs as jobs_mod
from .config import ProductionConfig
from .constants import ACTIVITY_REACTION, ACTIVITY_SLOT_CATEGORY, SLOT_CATEGORY_LABELS

_EPS = 1e-6
_TOL = 1e-7
_SHORT_PENALTY = 1e12
_SLOT_SLACK_PENALTY = 1e15
_MIP_TIME_LIMIT_SECONDS = 10.0
# The gap is measured on the whole objective. 0.5 % left about 1.1 B ISK and
# two idle slots on production (docs/REACTION_SLOT_PROFIT_PLAN.md 2.3).
# Penalties inflate the objective too, so a solve with unmet demand or slot
# slack is repeated with those fixed and priced at 0 (``solve``).
_MIP_REL_GAP = 1e-4
_MIP_ABS_GAP = 100_000.0
# Largest upper bound put on an integer column (``_job_bounds``).
_MAX_INTEGER_BOUND = 1e6
# Money unit of the scaled buffer solve (``_scaled_milp``): 1 M ISK.
_SCALED_ISK = 1e6
# HiGHS accepts an integer job count up to 1e-6 off a whole number, so runs can
# sit that share of a job above fit x jobs (seen on production: 12.000000783
# jobs, 2664.00017 runs at fit 222). Excess up to this many jobs is solver
# noise and must not round up into an extra run and job.
_JOB_NOISE_TOL = 1e-5
# Carry value per unit as a share of the buy price. Below 1 so buying a
# unit only to hold it never ties with leaving it out of the plan.
_CARRY_VALUE_SHARE = 0.99
# Overbuild buffer (D9): a buffer unit still open at the end of W2 costs this
# share of the unit value on top of the W1 short, so a unit W1 leaves open but
# W2 fills is worth ``k x value`` and one W1 fills ``(1 + k) x value``: W1
# filling always wins, W2 filling (W1 intermediates -> W2 composites) still
# beats idle slots. 0.5 because W2 is a preview that is re-planned next cycle
# (its jobs are not executed yet and its demand may change), so a unit there
# is worth less than one made now, but it must be worth enough to pay for raw
# inputs and fees, which are a small share of a reaction product's value.
_BUFFER_W2_VALUE_SHARE = 0.5


# ------------------------------------------------------------------ inputs
@dataclass(frozen=True)
class ReactionRecipe:
    """One reaction recipe (normal or alchemy) the solver may run."""
    key: str
    product_type_id: int
    blueprint_type_id: int
    seconds_per_run: float
    fee_per_run: float
    inputs: Mapping[int, float]
    outputs: Mapping[int, float]
    fit: int
    owned_formulas: int
    formula_price: Optional[float]
    # Product type queued in EVE (Unrefined X for alchemy; else product_type_id).
    job_product_type_id: Optional[int] = None

    @property
    def queued_product_type_id(self) -> int:
        return (
            self.product_type_id if self.job_product_type_id is None
            else self.job_product_type_id
        )


@dataclass(frozen=True)
class ReactionLayer:
    """Every reaction recipe the plan reaches, plus their identity set."""
    recipes: Sequence[ReactionRecipe]

    @property
    def product_ids(self) -> frozenset[int]:
        return frozenset(r.product_type_id for r in self.recipes)

    @property
    def reaction_material_ids(self) -> frozenset[int]:
        return self.product_ids


@dataclass(frozen=True)
class ReactionWindow:
    """Capacities, stocks and demand for the two-window solve (D13/D14)."""
    slots: int                          # slots1 (W1 free slots)
    on_hand: Mapping[int, float]
    demand: Mapping[int, float]         # demand1
    prices: Mapping[int, float]         # missing key = cannot buy
    incoming1: Mapping[int, float] = field(default_factory=dict)
    incoming2: Mapping[int, float] = field(default_factory=dict)
    slots2: Optional[int] = None        # None = same as slots
    demand_factor: float = 1.0          # D14: demand2 = base2 * factor
    # One cycle's use for W2 (own sales, docs/REACTION_CAPACITY_PLAN.md D16);
    # None = W1 demand, the pre-D16 model.
    cycle_demand: Optional[Mapping[int, float]] = None
    manual_buy: frozenset[int] = frozenset()
    manual_build: frozenset[int] = frozenset()
    # product_type_id -> "buy" | "wait"; missing = buy (D10)
    chain_choice: Mapping[int, str] = field(default_factory=dict)
    formula_payback_cycles: float = 1.0
    # Stock carry value (docs/REACTION_SLOT_PROFIT_PLAN.md): units of a raw
    # input the next cycle would need again. Owned stock left at the end of
    # W2 is credited at its buy price up to this quantity, so using it costs
    # the replacement price; stock above it is worth 0. Empty = stock is
    # free to use (the model before the carry value).
    carry_need: Mapping[int, float] = field(default_factory=dict)
    # Overbuild buffer (D9, revised 2026-11-02): the part of ``demand`` that is
    # a stock cushion, not a need. Filled only by own jobs; a unit left open
    # costs the product's buy price, so free slots go to the buffer worth most
    # per slot. Never bought: ``solve`` caps reaction-product purchases at
    # what the demand without buffer needs (``buffer_buy_cap``, set
    # internally). Raw inputs for buffer jobs may be bought.
    buffer: Mapping[int, float] = field(default_factory=dict)
    buffer_buy_cap: Optional[Mapping[int, float]] = None
    # W2 purchases of reaction products in the buffer solve, capped like
    # ``buffer_buy_cap`` at the first stage's W2 purchases (set by ``solve``),
    # so filling the buffer by the end of W2 never buys a reaction product.
    buffer_buy2_cap: Optional[Mapping[int, float]] = None
    # Alchemy only on idle slots (user decision 2026-11-07): minimum W1 / W2
    # runs per normal recipe key, from the solve without alchemy, so alchemy
    # can fill free slots but never displace a normal run. Set by ``solve``.
    recipe_floor: Optional[Mapping[str, tuple[float, float]]] = None
    # End-product value per unit of a reaction product (user decision
    # 2026-11-07): reactions exist to enable components and so end products,
    # even at a lower margin. Added to that product's buy price in the
    # objective only (buy1, buy2, an open buffer unit), so slots go where
    # buying instead would hold up the most end-product value per slot.
    # Reported costs stay real ISK (window.prices).
    buy_premium: Mapping[int, float] = field(default_factory=dict)
    # SDE names for warnings, filled by ``build_window``; the solver stays pure.
    type_names: Mapping[int, str] = field(default_factory=dict)

    def type_label(self, type_id: int) -> str:
        """Item name for a warning; the id only when the name is unknown."""
        return self.type_names.get(type_id) or f"type {type_id}"

    @property
    def slots_w2(self) -> int:
        return int(self.slots if self.slots2 is None else self.slots2)

    def demand2(self, product_id: int) -> float:
        """W2 demand of one product (D14/D16)."""
        if self.cycle_demand is None:
            # W1 demand without its buffer: the buffer is a stock level, not
            # a use that repeats every cycle.
            base = float(self.demand.get(product_id, 0.0)) - self.buffer_of(product_id)
        else:
            base = float(self.cycle_demand.get(product_id, 0.0))
        return max(0.0, base) * max(0.0, float(self.demand_factor))

    def buffer_of(self, product_id: int) -> float:
        """Buffer share of ``demand1`` for one product (never above demand1)."""
        buf = float(self.buffer.get(product_id, 0.0))
        if buf <= _EPS:
            return 0.0
        return min(buf, float(self.demand.get(product_id, 0.0)))

    def hard_demand(self) -> dict[int, float]:
        """``demand1`` without the buffer: what must be covered (or bought)."""
        out: dict[int, float] = {}
        for p, qty in self.demand.items():
            hard = float(qty) - self.buffer_of(p)
            if hard > _EPS:
                out[p] = hard
        return out


# ------------------------------------------------------------------ output
@dataclass(frozen=True)
class RecipeAllocation:
    recipe_key: str
    product_type_id: int
    jobs: int
    runs: float
    runs_per_job: float
    units: Mapping[int, float]
    formulas_to_buy: int
    # Formulas the W2 preview's jobs need (ceil of its continuous job count),
    # the same count _postprocess buys for (D11). 0 in the W2 preview itself.
    formulas_needed_next_window: int = 0


@dataclass(frozen=True)
class ChainingComparison:
    """D10: buy-now vs wait (defer W1 demand to W2) for one product."""
    product_type_id: int
    buy_now_cost: float
    wait_cost: float
    isk_saved_by_waiting: float
    units_delayed: float
    preferred: str                      # stored choice, else "buy"
    short_input_ids: tuple[int, ...]


@dataclass(frozen=True)
class NextWindowPreview:
    """W2 continuous preview (not rounded, not executed)."""
    recipes: tuple[RecipeAllocation, ...]
    buy: Mapping[int, float]
    jobs_used: float


@dataclass(frozen=True)
class ReactionPlan:
    recipes: tuple[RecipeAllocation, ...]
    buy: Mapping[int, float]
    total_cost: float                   # w1_cost + w2_preview_cost
    slot_shadow_price: float
    formula_shadow_prices: Mapping[str, float]
    warnings: tuple[str, ...]
    chaining: tuple[ChainingComparison, ...] = ()
    unmet_demand: Mapping[int, float] = field(default_factory=dict)
    jobs_used: int = 0
    slots: int = 0
    next_window: Optional[NextWindowPreview] = None
    deferred: Mapping[int, float] = field(default_factory=dict)
    w1_cost: float = 0.0                # fees + buy1 (incl. W2 feeds) + formulas
    w2_preview_cost: float = 0.0        # W2 fees + buy2
    formulas_to_buy_count: int = 0
    formulas_to_buy_isk: float = 0.0    # purchase price × count (not amortised)
    # Overbuild buffer per product (D9 revised): target units and the units
    # W1 leaves unfilled (no slot or formula was worth spending on them).
    buffer_target: Mapping[int, float] = field(default_factory=dict)
    buffer_open: Mapping[int, float] = field(default_factory=dict)
    # Buffer units still open after the W2 preview (W1 intermediates reacted
    # into buffered composites in W2). Never above ``buffer_open``.
    buffer_open_after_w2: Mapping[int, float] = field(default_factory=dict)
    # False when the solver reported a failure for this plan (a "Solver: ..."
    # warning). A time limit or an LP solution rounded to whole jobs is a
    # degraded result, not a failure, and leaves this True.
    solve_ok: bool = True


@dataclass(frozen=True)
class WindowState:
    """Derived free slots and on-hand / incoming split for W1 and W2."""
    total_slots: int
    busy_slots: int
    free_slots: int
    busy_slots_w2: int
    free_slots_w2: int
    on_hand_from_jobs: Mapping[int, float]
    incoming1_from_jobs: Mapping[int, float]
    incoming2_from_jobs: Mapping[int, float]

    @property
    def incoming_from_jobs(self) -> Mapping[int, float]:
        """Alias for W1 incoming (jobs ending after W1, before or after W2)."""
        out: dict[int, float] = dict(self.incoming1_from_jobs)
        for tid, qty in self.incoming2_from_jobs.items():
            out[tid] = out.get(tid, 0.0) + qty
        return out


# ------------------------------------------------------------------ window
def _parse_window_dt(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def effective_window_datetime(
    anchor: Optional[str],
    interval_days: float,
    *,
    now: Optional[datetime] = None,
) -> Optional[datetime]:
    """First ``anchor + k × interval`` (k >= 0) that is not in the past.

    The stored ``reaction_window_next`` is a one-off anchor; once it has
    passed, callers must use this effective next window so busy-slot and
    incoming splits stay correct. ``interval_days <= 0`` returns the anchor
    unchanged (no roll). ``now`` is injectable for tests (UTC).
    """
    dt = _parse_window_dt(anchor)
    if dt is None:
        return None
    if now is None:
        now = datetime.now(timezone.utc)
    elif now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    if dt >= now:
        return dt
    if interval_days <= 0:
        return dt
    step = timedelta(days=float(interval_days))
    step_s = step.total_seconds()
    if step_s <= 0:
        return dt
    elapsed_s = (now - dt).total_seconds()
    k = int(math.ceil(elapsed_s / step_s - _TOL))
    k = max(0, k)
    candidate = dt + k * step
    if candidate < now:
        candidate = dt + (k + 1) * step
    return candidate


def effective_window_iso(
    anchor: Optional[str],
    interval_days: float,
    *,
    now: Optional[datetime] = None,
) -> Optional[str]:
    """ISO form of :func:`effective_window_datetime`, or None."""
    dt = effective_window_datetime(anchor, interval_days, now=now)
    if dt is None:
        return None
    return dt.isoformat()


def reaction_slot_totals(
    cfg: ProductionConfig,
    *,
    character_rows: Optional[list] = None,
) -> tuple[int, int]:
    """(total_reaction_slots, free_right_now) for characters not excluded."""
    rows = character_rows if character_rows is not None else jobs_mod.character_slot_overview()
    label = SLOT_CATEGORY_LABELS["reaction"]
    total = 0
    free = 0
    for row in rows:
        if row.excluded_from_planning or row.job_type != label:
            continue
        total += int(row.total_slots)
        free += int(row.free_slots)
    if cfg.reaction_slot_override is not None:
        total = int(cfg.reaction_slot_override)
        free = total
    return total, free


def _excluded_installer_names(character_rows: list) -> frozenset[str]:
    label = SLOT_CATEGORY_LABELS["reaction"]
    return frozenset(
        row.character_name for row in character_rows
        if row.excluded_from_planning and row.job_type == label
    )


def window_state(
    cfg: ProductionConfig,
    *,
    character_rows: Optional[list] = None,
    industry_jobs: Optional[list[tuple]] = None,
) -> WindowState:
    """Busy reaction slots and job-output split at W1 / W2 starts.

    Jobs whose installer is excluded from planning never count as busy
    (finding 1.4.5). Without a window date every slot is free (D12).
    A job whose output lands in one of Production's excluded systems still
    takes its slot, but its output is not counted as stock or incoming.
    """
    rows = character_rows if character_rows is not None else jobs_mod.character_slot_overview()
    total, _free_now = reaction_slot_totals(cfg, character_rows=rows)
    window_dt = effective_window_datetime(
        cfg.reaction_window_next, float(cfg.reaction_window_interval_days),
    )
    if window_dt is None:
        return WindowState(
            total_slots=total, busy_slots=0, free_slots=total,
            busy_slots_w2=0, free_slots_w2=total,
            on_hand_from_jobs={}, incoming1_from_jobs={}, incoming2_from_jobs={},
        )

    w2_dt = window_dt + timedelta(days=float(cfg.reaction_window_interval_days))
    excluded = _excluded_installer_names(rows)
    from .engine import production_excluded_location_ids
    excluded_locations = {int(i) for i in (production_excluded_location_ids(cfg) or ())}

    if industry_jobs is None:
        from ..esi_data.access import shared_owner_ids
        char_ids = shared_owner_ids("industry_jobs", "production", "character")
        corp_ids = shared_owner_ids("industry_jobs", "production", "corporation")
        industry_jobs = storage.list_industry_jobs(
            owner_character_ids=char_ids, owner_corporation_ids=corp_ids,
        )

    busy1 = 0
    busy2 = 0
    on_hand: dict[int, float] = {}
    incoming1: dict[int, float] = {}
    incoming2: dict[int, float] = {}
    for (_job_id, activity_id, blueprint_type_id, product_type_id, _name, runs,
         output_location, status, end_date, _start, installer) in industry_jobs:
        if status not in ("active", "paused", "ready"):
            continue
        if ACTIVITY_SLOT_CATEGORY.get(activity_id) != "reaction":
            continue
        if installer and installer in excluded:
            continue
        end_dt = _parse_window_dt(end_date)
        qty = 0.0
        in_excluded_system = (
            output_location is not None and int(output_location) in excluded_locations)
        if product_type_id is not None and runs and not in_excluded_system:
            per_run = storage.get_product_quantity(
                blueprint_type_id, activity_id, product_type_id)
            if per_run is not None:
                qty = float(per_run) * float(runs)
        if end_dt is not None and end_dt <= window_dt:
            if product_type_id is not None and qty:
                on_hand[product_type_id] = on_hand.get(product_type_id, 0.0) + qty
            continue
        # Still running at W1.
        busy1 += 1
        if end_dt is not None and end_dt <= w2_dt:
            if product_type_id is not None and qty:
                incoming1[product_type_id] = incoming1.get(product_type_id, 0.0) + qty
            continue
        # Still running at W2 as well.
        busy2 += 1
        if product_type_id is not None and qty:
            incoming2[product_type_id] = incoming2.get(product_type_id, 0.0) + qty

    return WindowState(
        total_slots=total,
        busy_slots=busy1, free_slots=max(0, total - busy1),
        busy_slots_w2=busy2, free_slots_w2=max(0, total - busy2),
        on_hand_from_jobs=on_hand,
        incoming1_from_jobs=incoming1,
        incoming2_from_jobs=incoming2,
    )


def fit_runs(seconds_per_run: float, cycle_days: float) -> int:
    """Runs that fit in one job of at most ``cycle_days`` days."""
    if seconds_per_run <= 0 or cycle_days <= 0:
        return 0
    return int(math.floor(cycle_days * 86400.0 / seconds_per_run + _TOL))


# ------------------------------------------------------------------ solver
def _is_alchemy(recipe: ReactionRecipe) -> bool:
    return recipe.key.startswith("alchemy:")


def solve(layer: ReactionLayer, window: ReactionWindow) -> ReactionPlan:
    """Minimise two-window reaction-layer cost. See plan section 3.

    Alchemy recipes only fill slots the plan would otherwise leave idle
    (user decision 2026-11-07: alchemy raises margins but takes far more
    job time per unit, and pushed more important products out). The layer
    is solved without them first; only if W1 then has a free slot is it
    solved again with them, every normal recipe's W1 and W2 runs held at
    least at the first solve's (``recipe_floor``), so alchemy can only add."""
    if window.recipe_floor is not None or not any(_is_alchemy(r) for r in layer.recipes):
        return _solve_stages(layer, window)
    normal_layer = replace(layer, recipes=[r for r in layer.recipes if not _is_alchemy(r)])
    base = _solve_stages(normal_layer, window)
    idle = int(window.slots) - int(base.jobs_used)
    if idle < 1 or not base.solve_ok:
        return base
    floor: dict[str, tuple[float, float]] = {}
    for alloc in base.recipes:
        floor[alloc.recipe_key] = (float(alloc.runs), 0.0)
    if base.next_window is not None:
        for alloc in base.next_window.recipes:
            runs1 = floor.get(alloc.recipe_key, (0.0, 0.0))[0]
            floor[alloc.recipe_key] = (runs1, float(alloc.runs))
    # A hair below the first solve's runs, so float noise never makes the
    # floor infeasible.
    floor = {k: (max(0.0, r1 * (1 - 1e-9) - _TOL), max(0.0, r2 * (1 - 1e-9) - _TOL))
             for k, (r1, r2) in floor.items()}
    full = _solve_stages(layer, replace(window, recipe_floor=floor))
    if not full.solve_ok or full.jobs_used > int(window.slots):
        return replace(base, warnings=tuple(dict.fromkeys(
            [*base.warnings, "Alchemy solve for idle slots failed; plan without alchemy kept"])))
    return full


def _solve_stages(layer: ReactionLayer, window: ReactionWindow) -> ReactionPlan:
    """``solve`` for one recipe set (alchemy handling is in ``solve``).

    With an overbuild buffer (D9 revised 2026-11-02) this solves twice:
    first the demand without buffer, which fixes what has to be bought; then
    demand plus buffer, with reaction-product purchases capped at the first
    solve's, so slots left over go to the buffer and the buffer itself is
    never bought (raw inputs for buffer jobs may be)."""
    buffer = {
        p: window.buffer_of(p) for p in window.buffer if window.buffer_of(p) > _EPS
    }
    if not buffer or not layer.recipes:
        return _solve_core(layer, replace(
            window, buffer={}, buffer_buy_cap=None, buffer_buy2_cap=None))

    hard = window.hard_demand()
    hard_window = replace(
        window, demand=hard, buffer={}, buffer_buy_cap=None, buffer_buy2_cap=None)
    base = _solve_core(layer, hard_window)
    # Demand stage 1 could not cover stays uncovered; the buffer goes on top.
    stage2_demand = {
        p: max(0.0, q - float(base.unmet_demand.get(p, 0.0))) for p, q in hard.items()
    }
    for p, buf in buffer.items():
        stage2_demand[p] = stage2_demand.get(p, 0.0) + buf
    cap = {
        p: float(base.buy.get(p, 0.0)) for p in layer.product_ids
    }
    # W2 as well: a buffer unit filled by the end of W2 must not buy a
    # reaction product either (only raw inputs).
    base_buy2 = base.next_window.buy if base.next_window is not None else {}
    cap2 = {
        p: float(base_buy2.get(p, 0.0)) for p in layer.product_ids
    }
    soft_window = replace(
        window, demand=stage2_demand, buffer=buffer, buffer_buy_cap=cap,
        buffer_buy2_cap=cap2)
    soft = _solve_core(layer, soft_window)
    worse = any(
        qty > float(base.unmet_demand.get(p, 0.0)) * (1 + 1e-6) + 1.0
        for p, qty in soft.unmet_demand.items()
    )
    if worse or not soft.solve_ok:
        # The buffer solve left need uncovered that the first solve covered,
        # or reported a solver failure of its own (its unmet demand can look
        # fine while the plan is not usable): keep the plan without buffer.
        return replace(
            base,
            warnings=tuple(dict.fromkeys(
                [*base.warnings, "Buffer solve failed; buffer left open"])),
            buffer_target=buffer,
            buffer_open=dict(buffer),
            buffer_open_after_w2=dict(buffer),
        )
    unmet = dict(base.unmet_demand)
    for p, qty in soft.unmet_demand.items():
        unmet[p] = max(unmet.get(p, 0.0), qty)
    return replace(
        soft,
        unmet_demand=unmet,
        warnings=tuple(dict.fromkeys([*base.warnings, *soft.warnings])),
        solve_ok=base.solve_ok and soft.solve_ok,
        buffer_target=buffer,
    )


def _solve_core(layer: ReactionLayer, window: ReactionWindow) -> ReactionPlan:
    """One solve of the two-window model (soft buffer handled in the MIP)."""
    if not layer.recipes:
        return ReactionPlan(
            recipes=(), buy={}, total_cost=0.0, slot_shadow_price=0.0,
            formula_shadow_prices={}, warnings=(), slots=window.slots,
        )

    # D10: stored "wait" allows defer up to demand1; default / "buy" = 0.
    allow_defer = {
        p for p, choice in window.chain_choice.items() if choice == "wait"
    }
    # A buffer solve fills every slot, so the slack model can run into the time
    # limit with an over-capacity incumbent that is thrown away anyway, where
    # the capped model solves in seconds. Without a buffer the slack model is
    # fast and stays: within the MIP gap a capped solve can settle on another
    # near-tied plan, e.g. buy for W1 although the product waits for W2.
    hard_first = bool(window.buffer) and not any(
        r.fit > 0 and r.product_type_id in window.manual_build for r in layer.recipes
    )
    # Buffer solve: need shorts fixed at 0 first (``no_hard_shorts``); only
    # if that is infeasible does the penalised model run.
    primary = _solve_mip(
        layer, window, allow_defer=allow_defer, hard_w1_slots=hard_first,
        no_hard_shorts=bool(window.buffer))
    if window.buffer and not primary.success and not primary.mip_time_limit:
        primary = _solve_mip(
            layer, window, allow_defer=allow_defer, hard_w1_slots=hard_first)
    if hard_first and not primary.success and not primary.mip_time_limit:
        # Infeasible under the cap (the purchase caps can do that): solve with
        # slack so the handling below can react to it.
        primary = _solve_mip(layer, window, allow_defer=allow_defer)
    extra_warnings: list[str] = []
    solve_ok = True
    if primary.mip_time_limit:
        extra_warnings.append(
            f"MIP time limit reached ({_MIP_TIME_LIMIT_SECONDS:g}s); "
            f"result may not be proven optimal (mip_abs_gap={_MIP_ABS_GAP:g} ISK)"
        )
    elif primary.message and "Optimal" not in primary.message and primary.success:
        extra_warnings.append(f"Solver: {primary.message}")
        solve_ok = False

    # Hard W1 slots: slack without Manual Build (only reachable through the
    # fallback above, or a Manual Build recipe that got no job) is a solver
    # failure - re-solve with slack1 fixed at 0 rather than accept an
    # over-capacity plan.
    if primary.slot_slack1 > _EPS and not _manual_build_uses_slots(layer, window, primary):
        extra_warnings.append(
            "W1 slot slack used without Manual Build; re-solving with hard slot cap"
        )
        primary = _solve_mip(
            layer, window, allow_defer=allow_defer, hard_w1_slots=True,
        )
        if primary.mip_time_limit:
            extra_warnings.append(
                f"Hard-slot MIP time limit reached ({_MIP_TIME_LIMIT_SECONDS:g}s); "
                f"result may not be proven optimal (mip_abs_gap={_MIP_ABS_GAP:g} ISK)"
            )

    # An open buffer unit is a priced choice, not a penalty: no repeat for it.
    hard_short1 = any(
        qty > _EPS for p, qty in primary.short1.items() if p not in window.buffer)
    if primary.success and (
        hard_short1 or primary.short2
        or primary.slot_slack1 > _EPS or primary.slot_slack2 > _EPS
    ):
        repeat = _solve_mip(
            layer, window, allow_defer=allow_defer, fixed_penalties=primary,
        )
        if repeat.success:
            # Add the fixed penalties back so later comparisons (LP
            # rounding) stay on the penalised basis.
            repeat.objective += _penalty_cost(primary, window)
            primary = repeat

    # One continuous LP for shadow prices and chaining buy-now baseline.
    base_lp = _solve_mip(layer, window, allow_defer=allow_defer, continuous=True)
    if (primary.mip_time_limit or not primary.success) and base_lp.success:
        # A time-limited incumbent can be far from optimal (a synthetic
        # production-sized layer kept one 5x above the LP bound). Round the
        # LP to whole jobs and keep whichever plan is cheaper.
        rounded = _lp_rounding(layer, window, base_lp, allow_defer=allow_defer)
        if rounded is not None and (
            not primary.success or rounded.objective < primary.objective
        ):
            extra_warnings.append(
                "MIP stopped early; using the LP solution rounded to whole jobs"
            )
            primary = rounded
    plan = _finalize(layer, window, primary, base_lp=base_lp)
    chaining = _chaining_comparisons(layer, window, plan, base_lp=base_lp)
    warnings = tuple(dict.fromkeys([*extra_warnings, *plan.warnings]))
    return ReactionPlan(
        recipes=plan.recipes,
        buy=plan.buy,
        total_cost=plan.total_cost,
        slot_shadow_price=plan.slot_shadow_price,
        formula_shadow_prices=plan.formula_shadow_prices,
        warnings=warnings,
        chaining=chaining,
        unmet_demand=plan.unmet_demand,
        jobs_used=plan.jobs_used,
        slots=plan.slots,
        next_window=plan.next_window,
        deferred=plan.deferred,
        w1_cost=plan.w1_cost,
        w2_preview_cost=plan.w2_preview_cost,
        formulas_to_buy_count=plan.formulas_to_buy_count,
        formulas_to_buy_isk=plan.formulas_to_buy_isk,
        buffer_target=plan.buffer_target,
        buffer_open=plan.buffer_open,
        buffer_open_after_w2=plan.buffer_open_after_w2,
        solve_ok=solve_ok and plan.solve_ok,
    )


def _short1_cost(window: ReactionWindow, product_id: int) -> float:
    """Objective price of one W1 short unit: an open buffer unit costs the
    product's buy price (the value it would have had), anything else the
    penalty."""
    if product_id in window.buffer:
        return (float(window.prices.get(product_id, 0.0))
                + float(window.buy_premium.get(product_id, 0.0)))
    return _SHORT_PENALTY


def _buffer_short2_cost(window: ReactionWindow, product_id: int) -> float:
    """Objective price of one buffer unit still open at the end of W2, on top
    of its W1 short (``_BUFFER_W2_VALUE_SHARE``)."""
    return _BUFFER_W2_VALUE_SHARE * _short1_cost(window, product_id)


def _penalty_cost(raw: "_RawSolve", window: ReactionWindow) -> float:
    """ISK value of the solve's shorts and slot slack in its objective.

    ``bshort2`` (buffer open after W2) is not part of it: the penalty repeat
    leaves it free and priced, so it stays in the repeat's own objective."""
    return (
        sum(_short1_cost(window, p) * q for p, q in raw.short1.items())
        + _SHORT_PENALTY * sum(raw.short2.values())
        + _SLOT_SLACK_PENALTY * (raw.slot_slack1 + raw.slot_slack2)
    )


def _lp_rounding(
    layer: ReactionLayer,
    window: ReactionWindow,
    lp: "_RawSolve",
    *,
    allow_defer: set[int] | frozenset[int],
) -> Optional["_RawSolve"]:
    """W1 jobs from the LP rounded down, free slots to the largest
    remainders (within owned + buyable formulas), then the rest re-solved
    as an LP with those jobs fixed. ``None`` if that LP fails."""
    by_key = {r.key: r for r in layer.recipes}
    jobs: dict[str, int] = {}
    remainders: list[tuple[float, str]] = []
    for key, value in lp.jobs1_raw.items():
        whole = int(math.floor(value + _TOL))
        jobs[key] = whole
        frac = value - whole
        if frac > _TOL:
            remainders.append((frac, key))
    free = int(window.slots) - sum(jobs.values())
    for _frac, key in sorted(remainders, reverse=True):
        if free <= 0:
            break
        recipe = by_key[key]
        can_buy = recipe.formula_price is not None and recipe.formula_price > 0
        if not can_buy and jobs[key] + 1 > recipe.owned_formulas:
            continue
        jobs[key] += 1
        free -= 1
    raw = _solve_mip(
        layer, window, allow_defer=allow_defer, fix_jobs=(jobs, lp.jobs2),
    )
    return raw if raw.success else None


def _manual_build_uses_slots(
    layer: ReactionLayer, window: ReactionWindow, raw: "_RawSolve",
) -> bool:
    return any(
        r.product_type_id in window.manual_build and raw.jobs1.get(r.key, 0) > 0
        for r in layer.recipes
    )


@dataclass(frozen=True)
class _DroppedRuns:
    """W1 runs ``_round_w1`` could not give a job."""
    recipe: ReactionRecipe
    runs: int
    limit: str                          # "slots" | "formulas"


@dataclass
class _RawSolve:
    runs1: dict[str, float]
    runs2: dict[str, float]
    jobs1: dict[str, int]
    jobs2: dict[str, float]             # continuous preview
    new_formulas: dict[str, int]
    buy1: dict[int, float]
    buy2: dict[int, float]
    short1: dict[int, float]
    short2: dict[int, float]
    defer: dict[int, float]
    slot_slack1: float
    slot_slack2: float
    objective: float
    success: bool
    message: str
    # Constraint index bookkeeping for dual extraction (filled when needed).
    slot1_row: int = -1
    formula_rows: dict[str, tuple[int, int]] = field(default_factory=dict)
    ineq_marginals: Optional[np.ndarray] = None
    mip_time_limit: bool = False
    jobs1_raw: dict[str, float] = field(default_factory=dict)  # unrounded
    # Owned stock kept past W2 that earns the carry credit (keep[m]).
    keep: dict[int, float] = field(default_factory=dict)
    # Buffer units still open at the end of W2 (bshort2[p], D9).
    bshort2: dict[int, float] = field(default_factory=dict)


def _material_ids(layer: ReactionLayer, window: ReactionWindow) -> list[int]:
    ids: set[int] = (
        set(window.demand) | set(window.cycle_demand or {})
        | set(window.on_hand) | set(window.prices)
        | set(window.incoming1) | set(window.incoming2)
    )
    for recipe in layer.recipes:
        ids.update(recipe.inputs)
        ids.update(recipe.outputs)
        ids.add(recipe.product_type_id)
    return sorted(ids)


def _useful_run_caps(
    layer: ReactionLayer,
    window: ReactionWindow,
    keep_cap: Mapping[int, float],
    buy1_cap: Mapping[int, Optional[float]],
) -> dict[str, tuple[float, float]]:
    """Most (W1, W2) runs of each recipe that can still be of use.

    Output beyond demand of both windows, the carry credit and what the
    consuming recipes can use at most only costs inputs and fees, so some
    optimal plan stays within these caps: they cut nothing off. W1 runs are
    also limited by inputs on hand plus what may be bought. Slots are not
    used here (Manual Build may exceed them). ``inf`` = no cap (a recipe
    loop). ``recipe_floor`` runs are forced, so a cap never goes below them.
    """
    consumers: dict[int, list[tuple[ReactionRecipe, float]]] = {}
    for recipe in layer.recipes:
        for m, qty in recipe.inputs.items():
            if qty > 0:
                consumers.setdefault(m, []).append((recipe, float(qty)))
    floors = window.recipe_floor or {}
    totals: dict[str, float] = {}

    def _total(recipe: ReactionRecipe) -> float:
        """Useful runs over both windows together."""
        if recipe.fit <= 0 or recipe.product_type_id in window.manual_buy:
            return 0.0
        if recipe.key in totals:
            return totals[recipe.key]
        totals[recipe.key] = math.inf     # seen again below = a loop
        useful = 0.0
        for m, out in recipe.outputs.items():
            if out <= 0:
                continue
            need = (
                float(window.demand.get(m, 0.0)) + window.demand2(m)
                + float(keep_cap.get(m, 0.0))
                - float(window.on_hand.get(m, 0.0))
                - float(window.incoming1.get(m, 0.0))
                + sum(qty * _total(user) for user, qty in consumers.get(m, ()))
            )
            useful = max(useful, need / float(out))
        totals[recipe.key] = max(useful, sum(floors.get(recipe.key, (0.0, 0.0))))
        return totals[recipe.key]

    caps: dict[str, tuple[float, float]] = {}
    for recipe in layer.recipes:
        total = _total(recipe)
        first = total
        for m, qty in recipe.inputs.items():
            buyable = buy1_cap.get(m)
            if qty > 0 and buyable is not None:
                first = min(
                    first, (float(window.on_hand.get(m, 0.0)) + buyable) / float(qty))
        caps[recipe.key] = (first, total)
    return caps


def _job_bounds(
    recipe: ReactionRecipe, cap1: float, cap2: float,
) -> tuple[Optional[float], Optional[float]]:
    """Upper bounds for one recipe's integer columns (W1 jobs, new formulas)
    from its ``_useful_run_caps``; ``None`` = unbounded.

    Integer columns without an upper bound made HiGHS slow: its root node
    spent seconds generating cuts on them. The bounds are small whole numbers
    by construction; anything above ``_MAX_INTEGER_BOUND`` is left out, since
    a huge finite one (1e10) once hung HiGHS on aarch64 past its time limit."""
    if recipe.fit <= 0:
        return 0.0, 0.0
    jobs1 = cap1 / recipe.fit
    jobs = max(jobs1, cap2 / recipe.fit)
    return (
        float(math.ceil(jobs1)) if jobs1 <= _MAX_INTEGER_BOUND else None,
        float(max(0, math.ceil(jobs) - recipe.owned_formulas))
        if jobs <= _MAX_INTEGER_BOUND else None,
    )


def _job_units(layer: ReactionLayer) -> dict[int, float]:
    """Per material the most units one full job makes or uses."""
    units: dict[int, float] = {}
    for recipe in layer.recipes:
        for per_run in (recipe.inputs, recipe.outputs):
            for m, qty in per_run.items():
                units[m] = max(units.get(m, 1.0), float(qty) * max(recipe.fit, 1))
    return units


def _milp(
    model: Mapping[str, Any], integrality: np.ndarray, abs_gap: float,
) -> OptimizeResult:
    with warnings.catch_warnings():
        # scipy does not list mip_abs_gap; it passes it to HiGHS verbatim.
        warnings.filterwarnings(
            "ignore", message="Unrecognized options", category=OptimizeWarning)
        return linprog(**model, integrality=integrality, options={
            "time_limit": _MIP_TIME_LIMIT_SECONDS,
            "mip_rel_gap": _MIP_REL_GAP,
            "mip_abs_gap": abs_gap,
        })


def _scaled_milp(
    model: Mapping[str, Any], integrality: np.ndarray, unit: np.ndarray,
) -> OptimizeResult:
    """Integer solve with every column measured in ``unit`` (whole jobs
    instead of single units, so coefficients are near 1) and money in M ISK.
    HiGHS' cuts close far more of the gap on that form.

    Its tolerances then mean a share of a job, so the plan itself comes from
    the original model: the found job and formula counts are fixed and the
    rest is solved again as an LP."""
    def _power_of_two(values: np.ndarray) -> np.ndarray:
        # Exact in floating point: dividing by it cannot turn a row that is
        # just met into one that is just missed.
        return np.exp2(np.round(np.log2(np.where(values > 0, values, 1.0))))

    unit = np.where(integrality == 1, 1.0, _power_of_two(unit))
    a_ub = model["A_ub"] * unit
    row_scale = _power_of_two(np.abs(a_ub).max(axis=1))
    scaled = dict(
        model,
        c=model["c"] * unit / _SCALED_ISK,
        A_ub=a_ub / row_scale[:, None],
        b_ub=model["b_ub"] / row_scale,
        bounds=[
            (None if low is None else low / u, None if high is None else high / u)
            for (low, high), u in zip(model["bounds"], unit)
        ],
    )
    found = _milp(scaled, integrality, _MIP_ABS_GAP / _SCALED_ISK)
    if found.x is None:
        return found
    bounds = list(model["bounds"])
    for idx in np.flatnonzero(integrality):
        whole = float(round(found.x[idx]))
        bounds[idx] = (whole, whole)
    exact = linprog(**dict(model, bounds=bounds))
    found.x = exact.x if exact.success else found.x * unit
    found.fun = float(model["c"] @ found.x)
    return found


def _solve_mip(
    layer: ReactionLayer,
    window: ReactionWindow,
    *,
    allow_defer: set[int] | frozenset[int] = frozenset(),
    force_defer: Optional[Mapping[int, float]] = None,
    slots1_override: Optional[int] = None,
    fix_jobs: Optional[tuple[Mapping[str, int | float], Mapping[str, int | float]]] = None,
    continuous: bool = False,
    hard_w1_slots: bool = False,
    no_hard_shorts: bool = False,
    fixed_penalties: Optional["_RawSolve"] = None,
    fixed_shorts: Optional["_RawSolve"] = None,
) -> _RawSolve:
    """Build and solve the two-window MIP (or its LP relaxation).

    Integer variables: ``jobs1`` and ``new_formulas`` only; ``jobs2`` is
    continuous (W2 preview). ``force_defer`` sets exact defer values
    (chaining probe). ``hard_w1_slots`` fixes the W1 slot slack at 0;
    ``no_hard_shorts`` fixes every short except a W1 buffer short at 0.
    ``fixed_penalties`` fixes short and slot slack at that solve's values and
    prices them at 0, so the MIP gap measures ISK only.
    ``fixed_shorts`` fixes only short1/short2/bshort2 at that solve's values
    (priced at 0) and leaves slot slack free: the chaining probe compares both
    sides with the same open buffer (_chaining_comparisons).

    Buffer (D9): ``short1[p]`` up to the buffer is a W1-open unit (priced
    ``_short1_cost``); ``bshort2[p] <= short1[p]`` is the part still open at
    the end of W2 (priced ``_buffer_short2_cost`` on top). It replaces
    ``short1`` in the W2 coverage row, so W2 jobs may fill what W1 left open
    but never drain buffer W1 filled. ``fixed_penalties`` leaves ``bshort2``
    free and priced: an open buffer unit is a choice, not a penalty.
    """
    recipes = list(layer.recipes)
    n_r = len(recipes)
    materials = _material_ids(layer, window)
    products = sorted(
        set(window.demand) | set(window.cycle_demand or {}) | set(layer.product_ids))
    n_m = len(materials)
    n_p = len(products)
    mat_index = {m: i for i, m in enumerate(materials)}
    prod_index = {p: i for i, p in enumerate(products)}

    # Layout:
    # runs1[n_r] | runs2[n_r] | jobs1[n_r] | jobs2[n_r] | new_f[n_r]
    # | buy1[n_m] | buy2[n_m] | short1[n_p] | short2[n_p] | defer[n_p]
    # | slack1 | slack2 | keep[n_m] | bshort2[n_p]
    i_runs1 = 0
    i_runs2 = n_r
    i_jobs1 = 2 * n_r
    i_jobs2 = 3 * n_r
    i_new = 4 * n_r
    i_buy1 = 5 * n_r
    i_buy2 = i_buy1 + n_m
    i_short1 = i_buy2 + n_m
    i_short2 = i_short1 + n_p
    i_defer = i_short2 + n_p
    i_slack1 = i_defer + n_p
    i_slack2 = i_slack1 + 1
    i_keep = i_slack2 + 1
    i_bshort2 = i_keep + n_m
    n_vars = i_bshort2 + n_p

    slots1 = int(slots1_override) if slots1_override is not None else int(window.slots)
    slots2 = int(window.slots_w2)
    payback = max(window.formula_payback_cycles, _EPS)

    c = np.zeros(n_vars, dtype=float)
    for i, recipe in enumerate(recipes):
        c[i_runs1 + i] = float(recipe.fee_per_run)
        c[i_runs2 + i] = float(recipe.fee_per_run)
        c[i_jobs1 + i] = 1e-3
        c[i_jobs2 + i] = 1e-3
        if recipe.formula_price is not None and recipe.formula_price > 0:
            c[i_new + i] = float(recipe.formula_price) / payback
    for m in materials:
        price = window.prices.get(m)
        if price is not None:
            premium = float(window.buy_premium.get(m, 0.0))
            c[i_buy1 + mat_index[m]] = float(price) + premium
            c[i_buy2 + mat_index[m]] = float(price) + premium
    for p in products:
        c[i_short1 + prod_index[p]] = _SHORT_PENALTY
        c[i_short2 + prod_index[p]] = _SHORT_PENALTY
    c[i_slack1] = _SLOT_SLACK_PENALTY
    c[i_slack2] = _SLOT_SLACK_PENALTY
    # Carry value: owned stock still there after W2, up to what the next
    # cycle needs, is worth its buy price (a credit, so negative cost).
    owned = {
        m: float(window.on_hand.get(m, 0.0)) + float(window.incoming1.get(m, 0.0))
        + float(window.incoming2.get(m, 0.0))
        for m in materials
    }
    keep_cap: dict[int, float] = {}
    for m in materials:
        price = window.prices.get(m)
        cap = min(float(window.carry_need.get(m, 0.0)), owned[m])
        if price is not None and price > 0 and cap > _EPS:
            keep_cap[m] = cap
            c[i_keep + mat_index[m]] = -float(price) * _CARRY_VALUE_SHARE

    bounds: list[tuple[Optional[float], Optional[float]]] = [(0.0, None)] * n_vars
    for i, recipe in enumerate(recipes):
        if recipe.fit <= 0:
            bounds[i_runs1 + i] = (0.0, 0.0)
            bounds[i_runs2 + i] = (0.0, 0.0)
            bounds[i_jobs1 + i] = (0.0, 0.0)
            bounds[i_jobs2 + i] = (0.0, 0.0)
            bounds[i_new + i] = (0.0, 0.0)
            continue
        if recipe.product_type_id in window.manual_buy:
            bounds[i_runs1 + i] = (0.0, 0.0)
            bounds[i_runs2 + i] = (0.0, 0.0)
            bounds[i_jobs1 + i] = (0.0, 0.0)
            bounds[i_jobs2 + i] = (0.0, 0.0)
            bounds[i_new + i] = (0.0, 0.0)
        if recipe.formula_price is None or recipe.formula_price <= 0:
            bounds[i_new + i] = (0.0, 0.0)
    for m in materials:
        bounds[i_keep + mat_index[m]] = (0.0, keep_cap.get(m, 0.0))
        if m not in window.prices:
            bounds[i_buy1 + mat_index[m]] = (0.0, 0.0)
            bounds[i_buy2 + mat_index[m]] = (0.0, 0.0)
        if m in window.manual_build:
            bounds[i_buy1 + mat_index[m]] = (0.0, 0.0)
            bounds[i_buy2 + mat_index[m]] = (0.0, 0.0)
    for p in products:
        # Only need is deferred; an open buffer unit is a priced short instead.
        dem = max(0.0, float(window.demand.get(p, 0.0)) - window.buffer_of(p))
        if force_defer is not None and p in force_defer:
            d = float(force_defer[p])
            bounds[i_defer + prod_index[p]] = (d, d)
        elif p in allow_defer:
            bounds[i_defer + prod_index[p]] = (0.0, dem)
        else:
            bounds[i_defer + prod_index[p]] = (0.0, 0.0)

    if fix_jobs is not None:
        jobs1_fix, jobs2_fix = fix_jobs
        for i, recipe in enumerate(recipes):
            j1 = float(jobs1_fix.get(recipe.key, 0))
            j2 = float(jobs2_fix.get(recipe.key, 0))
            bounds[i_jobs1 + i] = (j1, j1)
            bounds[i_jobs2 + i] = (j2, j2)
    if window.recipe_floor:
        for i, recipe in enumerate(recipes):
            floor1, floor2 = window.recipe_floor.get(recipe.key, (0.0, 0.0))
            for idx, floor in ((i_runs1 + i, floor1), (i_runs2 + i, floor2)):
                low, high = bounds[idx]
                if floor <= _TOL or (high is not None and high <= 0.0):
                    continue
                bounds[idx] = (max(float(low or 0.0), float(floor)), high)
    # Overbuild buffer (D9 revised): a W1 short up to the buffer costs the
    # product's buy price instead of the penalty; more than that cannot be
    # short. Reaction-product purchases are capped (``solve`` stage 2).
    # A buffer unit still open after W2 costs a share of it on top
    # (``bshort2``, 0 for products without buffer).
    for p in products:
        bounds[i_bshort2 + prod_index[p]] = (0.0, 0.0)
        if p in window.buffer:
            c[i_short1 + prod_index[p]] = _short1_cost(window, p)
            bounds[i_short1 + prod_index[p]] = (0.0, window.buffer_of(p))
            c[i_bshort2 + prod_index[p]] = _buffer_short2_cost(window, p)
            bounds[i_bshort2 + prod_index[p]] = (0.0, window.buffer_of(p))
    for offset, buy_cap in ((i_buy1, window.buffer_buy_cap),
                            (i_buy2, window.buffer_buy2_cap)):
        if buy_cap is None:
            continue
        for m in layer.product_ids:
            if m not in mat_index:
                continue
            lo, hi = bounds[offset + mat_index[m]]
            cap = max(0.0, float(buy_cap.get(m, 0.0)))
            bounds[offset + mat_index[m]] = (lo, cap if hi is None else min(hi, cap))
    if hard_w1_slots:
        bounds[i_slack1] = (0.0, 0.0)
    if no_hard_shorts:
        # Buffer solve: the need is coverable (stage 1 covered it within the
        # same purchase caps), so need shorts are fixed at 0. With them free
        # at the penalty, HiGHS' heuristics kept incumbents that left need
        # open to fill buffer and ran into the time limit.
        for p in products:
            if p not in window.buffer:
                bounds[i_short1 + prod_index[p]] = (0.0, 0.0)
            bounds[i_short2 + prod_index[p]] = (0.0, 0.0)
    if fixed_shorts is not None:
        for p in products:
            for offset, found in ((i_short1, fixed_shorts.short1),
                                  (i_short2, fixed_shorts.short2),
                                  (i_bshort2, fixed_shorts.bshort2)):
                qty = float(found.get(p, 0.0))
                bounds[offset + prod_index[p]] = (qty, qty)
                c[offset + prod_index[p]] = 0.0
    if fixed_penalties is not None:
        for p in products:
            for offset, found in ((i_short1, fixed_penalties.short1),
                                  (i_short2, fixed_penalties.short2)):
                qty = float(found.get(p, 0.0))
                bounds[offset + prod_index[p]] = (qty, qty)
                c[offset + prod_index[p]] = 0.0
        for idx, qty in ((i_slack1, fixed_penalties.slot_slack1),
                         (i_slack2, fixed_penalties.slot_slack2)):
            bounds[idx] = (float(qty), float(qty))
            c[idx] = 0.0

    integer = not continuous and fix_jobs is None
    if integer:
        buy1_cap = {m: bounds[i_buy1 + mat_index[m]][1] for m in materials}
        run_caps = _useful_run_caps(layer, window, keep_cap, buy1_cap)
        for i, recipe in enumerate(recipes):
            max_jobs, max_new = _job_bounds(recipe, *run_caps[recipe.key])
            if not window.buffer:
                # This solve has several equally cheap plans, and the one it
                # returns decides what is bought in W1 (and so the buffer
                # solve's purchase caps). Tight bounds moved it to plans that
                # build in W1 what only W2 needs; a loose one on the formulas
                # keeps the usual plan and is fast enough here.
                max_jobs = None
                if max_new is not None:
                    max_new = max(max_new, float(max(slots1, slots2)))
            for idx, high in ((i_jobs1 + i, max_jobs), (i_new + i, max_new)):
                if bounds[idx][1] is None:
                    bounds[idx] = (0.0, high)

    a_rows: list[np.ndarray] = []
    b_rows: list[float] = []

    def _new_row() -> np.ndarray:
        return np.zeros(n_vars, dtype=float)

    # --- Inputs W1: sum in*runs1 - buy1 <= on_hand
    for m in materials:
        row = _new_row()
        for i, recipe in enumerate(recipes):
            qty = float(recipe.inputs.get(m, 0.0))
            if qty:
                row[i_runs1 + i] = qty
        row[i_buy1 + mat_index[m]] = -1.0
        a_rows.append(row)
        b_rows.append(float(window.on_hand.get(m, 0.0)))

    # --- Coverage W1: S2[p] + short1 >= 0
    # on_hand + buy1 + inc1 + sum(out-in)*runs1 - (demand1 - defer) + short1 >= 0
    # -buy1 - sum(out-in)*runs1 - defer - short1 <= on_hand + inc1 - demand1
    for p in products:
        row = _new_row()
        for i, recipe in enumerate(recipes):
            net = float(recipe.outputs.get(p, 0.0)) - float(recipe.inputs.get(p, 0.0))
            if net:
                row[i_runs1 + i] = -net
        row[i_buy1 + mat_index[p]] = -1.0
        row[i_defer + prod_index[p]] = -1.0
        row[i_short1 + prod_index[p]] = -1.0
        a_rows.append(row)
        b_rows.append(
            float(window.on_hand.get(p, 0.0))
            + float(window.incoming1.get(p, 0.0))
            - float(window.demand.get(p, 0.0))
        )

    # --- Inputs W2: sum in*runs2 <= S2 + buy2
    # sum in*runs2 - on_hand - buy1 - inc1 - sum(out-in)*runs1 + (demand1 - defer) - buy2 <= 0
    # For non-products demand1=defer=0.
    for m in materials:
        row = _new_row()
        for i, recipe in enumerate(recipes):
            in_qty = float(recipe.inputs.get(m, 0.0))
            net = float(recipe.outputs.get(m, 0.0)) - float(recipe.inputs.get(m, 0.0))
            if in_qty:
                row[i_runs2 + i] = in_qty
            if net:
                row[i_runs1 + i] = -net
        row[i_buy1 + mat_index[m]] = -1.0
        row[i_buy2 + mat_index[m]] = -1.0
        if m in prod_index:
            # +(demand1 - defer) on the LHS of <= 0 form:
            # ... + demand1 - defer ... <= on_hand + inc1
            # so -defer on LHS, move demand1 to RHS:
            row[i_defer + prod_index[m]] = -1.0
            # S2 includes W1 short: without it an uncoverable W1 demand
            # made the whole model infeasible instead of short.
            row[i_short1 + prod_index[m]] = -1.0
            rhs = (
                float(window.on_hand.get(m, 0.0))
                + float(window.incoming1.get(m, 0.0))
                - float(window.demand.get(m, 0.0))
            )
        else:
            rhs = (
                float(window.on_hand.get(m, 0.0))
                + float(window.incoming1.get(m, 0.0))
            )
        a_rows.append(row)
        b_rows.append(rhs)

    # --- Coverage W2 (defer cancels after substituting S2):
    # buy1 + buy2 + sum net*runs1 + sum net*runs2 + short2
    #   >= demand2 + demand1 - on_hand - inc1 - inc2
    # As <= :
    # -buy1 -buy2 -sum net*runs1 -sum net*runs2 -short2
    #   <= on_hand + inc1 + inc2 - demand1 - demand2
    for p in products:
        row = _new_row()
        for i, recipe in enumerate(recipes):
            net = float(recipe.outputs.get(p, 0.0)) - float(recipe.inputs.get(p, 0.0))
            if net:
                row[i_runs1 + i] = -net
                row[i_runs2 + i] = -net
        row[i_buy1 + mat_index[p]] = -1.0
        row[i_buy2 + mat_index[p]] = -1.0
        row[i_short2 + prod_index[p]] = -1.0
        if p in window.buffer:
            # A buffer unit still open after W2 need not exist then
            # (bshort2 <= short1, row below: W2 may fill a W1-open unit).
            row[i_bshort2 + prod_index[p]] = -1.0
        demand1 = float(window.demand.get(p, 0.0))
        demand2 = window.demand2(p)
        a_rows.append(row)
        b_rows.append(
            float(window.on_hand.get(p, 0.0))
            + float(window.incoming1.get(p, 0.0))
            + float(window.incoming2.get(p, 0.0))
            - demand1 - demand2
        )

    # Buffer: W2 only fills what W1 left open, never drains a W1-filled
    # unit, so W2 demand is covered exactly as without bshort2.
    # bshort2 - short1 <= 0
    for p in products:
        if p not in window.buffer:
            continue
        row = _new_row()
        row[i_bshort2 + prod_index[p]] = 1.0
        row[i_short1 + prod_index[p]] = -1.0
        a_rows.append(row)
        b_rows.append(0.0)

    # Carry value: keep <= stock left after W2 (shorts never count):
    # keep - buy1 - buy2 - sum net*(runs1+runs2)
    #   <= on_hand + inc1 + inc2 - demand1 - demand2
    for m in keep_cap:
        row = _new_row()
        row[i_keep + mat_index[m]] = 1.0
        for i, recipe in enumerate(recipes):
            net = float(recipe.outputs.get(m, 0.0)) - float(recipe.inputs.get(m, 0.0))
            if net:
                row[i_runs1 + i] = -net
                row[i_runs2 + i] = -net
        row[i_buy1 + mat_index[m]] = -1.0
        row[i_buy2 + mat_index[m]] = -1.0
        demand1 = float(window.demand.get(m, 0.0))
        a_rows.append(row)
        b_rows.append(owned[m] - demand1 - window.demand2(m))

    # Job size both windows
    for i, recipe in enumerate(recipes):
        fit = float(max(recipe.fit, 0))
        row = _new_row()
        row[i_runs1 + i] = 1.0
        row[i_jobs1 + i] = -fit
        a_rows.append(row)
        b_rows.append(0.0)
        row = _new_row()
        row[i_runs2 + i] = 1.0
        row[i_jobs2 + i] = -fit
        a_rows.append(row)
        b_rows.append(0.0)

    # Slots W1 / W2
    slot1_row = len(a_rows)
    row = _new_row()
    for i in range(n_r):
        row[i_jobs1 + i] = 1.0
    row[i_slack1] = -1.0
    a_rows.append(row)
    b_rows.append(float(slots1))

    row = _new_row()
    for i in range(n_r):
        row[i_jobs2 + i] = 1.0
    row[i_slack2] = -1.0
    a_rows.append(row)
    b_rows.append(float(slots2))

    # Formulas: jobs[r,w] - new_f[r] <= owned  (both windows)
    formula_rows: dict[str, tuple[int, int]] = {}
    for i, recipe in enumerate(recipes):
        r1 = len(a_rows)
        row = _new_row()
        row[i_jobs1 + i] = 1.0
        row[i_new + i] = -1.0
        a_rows.append(row)
        b_rows.append(float(recipe.owned_formulas))
        r2 = len(a_rows)
        row = _new_row()
        row[i_jobs2 + i] = 1.0
        row[i_new + i] = -1.0
        a_rows.append(row)
        b_rows.append(float(recipe.owned_formulas))
        formula_rows[recipe.key] = (r1, r2)

    a_ub = np.array(a_rows, dtype=float)
    b_ub = np.array(b_rows, dtype=float)

    model = dict(c=c, A_ub=a_ub, b_ub=b_ub, bounds=bounds, method="highs")
    if not integer:
        result = linprog(**model)
    else:
        # W2 jobs stay continuous (preview); only W1 jobs and formula buys
        # are integer — halves the MIP vs making both windows integer.
        integrality = np.zeros(n_vars, dtype=int)
        integrality[i_jobs1:i_jobs1 + n_r] = 1
        integrality[i_new:i_new + n_r] = 1
        if window.buffer:
            unit = np.ones(n_vars, dtype=float)
            job_units = _job_units(layer)
            for i, recipe in enumerate(recipes):
                unit[i_runs1 + i] = unit[i_runs2 + i] = max(recipe.fit, 1)
            for m, idx in mat_index.items():
                for offset in (i_buy1, i_buy2, i_keep):
                    unit[offset + idx] = job_units.get(m, 1.0)
            for p, idx in prod_index.items():
                for offset in (i_short1, i_short2, i_defer, i_bshort2):
                    unit[offset + idx] = job_units.get(p, 1.0)
            result = _scaled_milp(model, integrality, unit)
        else:
            result = _milp(model, integrality, _MIP_ABS_GAP)
    msg = result.message.strip() if result.message else ""
    time_limit = (
        "time limit" in msg.lower()
        or "Time limit" in msg
        or "Status 13" in msg
    )

    empty = _RawSolve(
        runs1={r.key: 0.0 for r in recipes}, runs2={r.key: 0.0 for r in recipes},
        jobs1={r.key: 0 for r in recipes}, jobs2={r.key: 0.0 for r in recipes},
        new_formulas={r.key: 0 for r in recipes},
        buy1={}, buy2={}, short1={}, short2={}, defer={},
        slot_slack1=0.0, slot_slack2=0.0,
        objective=0.0, success=False,
        message=msg or "solve failed",
        slot1_row=slot1_row, formula_rows=formula_rows,
        mip_time_limit=time_limit,
    )
    if result.x is None:
        return empty

    x = result.x

    def _pos_map_mat(offset: int) -> dict[int, float]:
        return {
            m: max(0.0, float(x[offset + mat_index[m]]))
            for m in materials
            if float(x[offset + mat_index[m]]) > _EPS
        }

    def _pos_map_prod(offset: int) -> dict[int, float]:
        return {
            p: max(0.0, float(x[offset + prod_index[p]]))
            for p in products
            if float(x[offset + prod_index[p]]) > _EPS
        }

    marg = None
    ineq = getattr(result, "ineqlin", None)
    if ineq is not None and getattr(ineq, "marginals", None) is not None:
        marg = np.asarray(ineq.marginals, dtype=float)

    # Accept a feasible incumbent after a time limit as usable (with warning).
    usable = bool(result.success) or (time_limit and result.x is not None)

    return _RawSolve(
        runs1={recipes[i].key: max(0.0, float(x[i_runs1 + i])) for i in range(n_r)},
        runs2={recipes[i].key: max(0.0, float(x[i_runs2 + i])) for i in range(n_r)},
        jobs1={recipes[i].key: max(0, int(round(float(x[i_jobs1 + i])))) for i in range(n_r)},
        jobs1_raw={recipes[i].key: max(0.0, float(x[i_jobs1 + i])) for i in range(n_r)},
        jobs2={recipes[i].key: max(0.0, float(x[i_jobs2 + i])) for i in range(n_r)},
        new_formulas={
            recipes[i].key: max(0, int(round(float(x[i_new + i])))) for i in range(n_r)
        },
        buy1=_pos_map_mat(i_buy1),
        buy2=_pos_map_mat(i_buy2),
        short1=_pos_map_prod(i_short1),
        short2=_pos_map_prod(i_short2),
        defer=_pos_map_prod(i_defer),
        keep=_pos_map_mat(i_keep),
        bshort2=_pos_map_prod(i_bshort2),
        slot_slack1=max(0.0, float(x[i_slack1])),
        slot_slack2=max(0.0, float(x[i_slack2])),
        objective=float(result.fun) if result.x is not None else 0.0,
        success=usable,
        message=msg,
        slot1_row=slot1_row,
        formula_rows=formula_rows,
        ineq_marginals=marg,
        mip_time_limit=time_limit,
    )


def _round_w1(
    layer: ReactionLayer,
    window: ReactionWindow,
    raw: _RawSolve,
) -> tuple[dict[str, int], dict[str, int], dict[int, float], list[_DroppedRuns]]:
    """Ceil W1 runs; tighten jobs to ceil(runs/fit). Drop excess if no slot.

    Runs above fit x jobs by solver noise (``_JOB_NOISE_TOL``) are cut back
    first: rounded up, they would take a slot for one extra run and starve a
    recipe the solver gave a real job."""
    by_key = {r.key: r for r in layer.recipes}
    runs_i: dict[str, int] = {}
    for key, value in raw.runs1.items():
        fit = by_key[key].fit
        cap = max(fit, 0) * raw.jobs1.get(key, 0)
        if fit > 0 and cap < value <= cap + _JOB_NOISE_TOL * fit:
            value = float(cap)
        runs_i[key] = int(math.ceil(value - _TOL)) if value > _EPS else 0
    buy = dict(raw.buy1)
    jobs_i: dict[str, int] = {r.key: 0 for r in layer.recipes}
    ideal: dict[str, int] = {}
    for key, runs in runs_i.items():
        recipe = by_key[key]
        if runs <= 0 or recipe.fit <= 0:
            runs_i[key] = 0
            ideal[key] = 0
            continue
        ideal[key] = int(math.ceil(runs / recipe.fit - _TOL))

    order = sorted(
        by_key.keys(),
        key=lambda k: (-raw.jobs1.get(k, 0), -ideal.get(k, 0), k),
    )
    dropped_runs: list[_DroppedRuns] = []
    slots_left = int(window.slots)
    for key in order:
        recipe = by_key[key]
        need = ideal.get(key, 0)
        if need <= 0:
            continue
        formula_cap = int(recipe.owned_formulas) + int(raw.new_formulas.get(key, 0))
        take = min(need, slots_left, formula_cap)
        jobs_i[key] = take
        cap_runs = take * recipe.fit
        runs = runs_i.get(key, 0)
        if runs > cap_runs:
            dropped = runs - cap_runs
            runs_i[key] = cap_runs
            out_qty = float(recipe.outputs.get(recipe.product_type_id, 0.0)) * dropped
            if out_qty > _EPS and recipe.product_type_id not in window.manual_build:
                buy[recipe.product_type_id] = buy.get(recipe.product_type_id, 0.0) + out_qty
            dropped_runs.append(_DroppedRuns(
                recipe=recipe, runs=dropped,
                limit="formulas" if formula_cap < slots_left else "slots",
            ))
        slots_left -= take
    # Manual Build: never buy that product, even if the MIP left a buy1.
    for m in window.manual_build:
        buy.pop(m, None)
    return runs_i, jobs_i, buy, dropped_runs


def _units_text(qty: float) -> str:
    return f"{qty:,.0f}" if qty >= 1 else f"{qty:.3g}"


def _recipe_label(window: ReactionWindow, recipe: ReactionRecipe) -> str:
    label = window.type_label(recipe.product_type_id)
    return f"{label} (alchemy)" if _recipe_kind(recipe.key) == "alchemy" else label


def _dropped_runs_warning(
    layer: ReactionLayer,
    window: ReactionWindow,
    hard_window: ReactionWindow,
    raw: _RawSolve,
    drop: _DroppedRuns,
    runs1: Mapping[str, int],
    recomputed: Mapping[int, float],
    buy_later: Mapping[int, float],
) -> str:
    """Warning for one dropped recipe, stating where its units really went:
    bought for W1, moved to the W2 purchases, or not bought at all."""
    recipe = drop.recipe
    product = recipe.product_type_id
    limit = "free W1 slots" if drop.limit == "slots" else "owned formulas"
    head = f"{_recipe_label(window, recipe)}: {drop.runs:,} run(s) dropped, not enough {limit}"
    if product in window.manual_build:
        return f"{head} (Manual Build: not bought)"
    out_qty = float(recipe.outputs.get(product, 0.0)) * drop.runs
    with_runs = dict(runs1)
    with_runs[recipe.key] = with_runs.get(recipe.key, 0) + drop.runs
    without_drop = _recompute_buy1(layer, hard_window, with_runs, raw.defer).get(product, 0.0)
    now = min(out_qty, max(0.0, float(recomputed.get(product, 0.0)) - without_drop))
    later = min(out_qty - now, float(buy_later.get(product, 0.0)))
    parts = []
    if now > _EPS:
        parts.append(f"{_units_text(now)} units bought for W1")
    if later > _EPS:
        parts.append(f"{_units_text(later)} units moved to the W2 purchases")
    return f"{head}; " + (" and ".join(parts) if parts else "no purchase needed")


def _recompute_buy1(
    layer: ReactionLayer,
    window: ReactionWindow,
    runs1: Mapping[str, float],
    defer: Mapping[int, float],
) -> dict[int, float]:
    by_key = {r.key: r for r in layer.recipes}
    produced: dict[int, float] = {}
    consumed: dict[int, float] = {}
    for key, n_runs in runs1.items():
        if n_runs <= 0:
            continue
        recipe = by_key[key]
        for m, qty in recipe.inputs.items():
            consumed[m] = consumed.get(m, 0.0) + float(qty) * n_runs
        for m, qty in recipe.outputs.items():
            produced[m] = produced.get(m, 0.0) + float(qty) * n_runs

    result: dict[int, float] = {}
    materials = set(consumed) | set(window.demand) | set(layer.product_ids)
    for m in materials:
        if m in window.manual_build or m not in window.prices:
            continue
        on_hand = float(window.on_hand.get(m, 0.0))
        need_input = max(0.0, consumed.get(m, 0.0) - on_hand)
        if m in layer.product_ids or m in window.demand:
            dem = float(window.demand.get(m, 0.0)) - float(defer.get(m, 0.0))
            cover_gap = max(
                0.0,
                dem + consumed.get(m, 0.0)
                - produced.get(m, 0.0)
                - on_hand
                - float(window.incoming1.get(m, 0.0)),
            )
            need = max(need_input, cover_gap)
        else:
            need = need_input
        if need > _EPS:
            result[m] = need
    return result


def _shadow_prices(
    layer: ReactionLayer,
    window: ReactionWindow,
    raw: _RawSolve,
    base_lp: _RawSolve,
) -> tuple[float, dict[str, float]]:
    """Shadow prices from the continuous LP relaxation (plan section 3).

    ``base_lp`` is the free continuous solve (also the chaining buy-now
    baseline). A second LP at ``slots1 + 1`` gives the slot value as an
    objective drop. Formula value is the sum of both window formula-row
    duals (one owned formula relaxes both rows), or the amortised purchase
    price when the MIP buys that formula.
    """
    allow = {p for p, c in window.chain_choice.items() if c == "wait"}
    more_lp = _solve_mip(
        layer, window, allow_defer=allow, continuous=True,
        slots1_override=int(window.slots) + 1,
    )
    slot_shadow = max(0.0, float(base_lp.objective) - float(more_lp.objective))

    payback = max(window.formula_payback_cycles, _EPS)
    by_key = {r.key: r for r in layer.recipes}
    formula_shadows: dict[str, float] = {}
    marg = base_lp.ineq_marginals
    for key, (r1, r2) in base_lp.formula_rows.items():
        recipe = by_key[key]
        bought = raw.new_formulas.get(key, 0) > 0
        purchase = (
            float(recipe.formula_price) / payback
            if recipe.formula_price is not None and recipe.formula_price > 0
            else None
        )
        dual = 0.0
        if marg is not None:
            d1 = max(0.0, -float(marg[r1])) if 0 <= r1 < len(marg) else 0.0
            d2 = max(0.0, -float(marg[r2])) if 0 <= r2 < len(marg) else 0.0
            dual = d1 + d2
        if bought and purchase is not None:
            formula_shadows[key] = purchase
            continue
        if dual > _EPS:
            if purchase is not None and dual + _EPS < purchase:
                formula_shadows[key] = purchase
            else:
                formula_shadows[key] = dual
    return slot_shadow, formula_shadows


def _split_buy1(
    rounded_buy: Mapping[int, float],
    recomputed: Mapping[int, float],
) -> tuple[dict[int, float], dict[int, float]]:
    """(buy now, buy later) from the MIP's W1 purchases.

    Buying for W2 in W1 or in W2 costs the same, so the MIP may put a purchase
    that only W2 needs into ``buy1``. Only what W1 itself needs after rounding
    (``recomputed``) is bought now; the rest moves to the W2 preview, so the
    Buy List never asks for something two weeks before it is needed."""
    now = {m: float(q) for m, q in recomputed.items() if q > _EPS}
    later: dict[int, float] = {}
    for m, qty in rounded_buy.items():
        extra = float(qty) - now.get(m, 0.0)
        if extra > _EPS:
            later[m] = extra
    return now, later


def _raw_solve_failed(raw: _RawSolve) -> bool:
    """A solve the solver reported as failed (no usable solution and a message
    that is not just a time limit): the plan then carries a "Solver: ..."
    warning and `solve_ok` is False."""
    return bool(not raw.success and raw.message and not raw.mip_time_limit)


def _postprocess(
    layer: ReactionLayer,
    window: ReactionWindow,
    raw: _RawSolve,
) -> tuple[dict[str, int], dict[str, int], dict[int, float], dict[str, int],
           dict[int, float], float, float, list[str], dict[int, float]]:
    """Round W1, split buy1 into now / later, new_formulas, unmet; return
    pieces for cost."""
    runs1, jobs1, buy_rounded, dropped_runs = _round_w1(layer, window, raw)
    # Buy only what the demand without buffer needs: a buffer unit the
    # rounded runs do not make stays open, it is never bought.
    hard_window = (
        replace(window, demand=window.hard_demand()) if window.buffer else window)
    recomputed = _recompute_buy1(layer, hard_window, runs1, raw.defer)
    if window.buffer_buy_cap is not None:
        recomputed = _cut_buffer_runs_over_cap(
            layer, window, hard_window, raw, runs1, jobs1, recomputed)
    buy1, buy_later = _split_buy1(buy_rounded, recomputed)
    new_f: dict[str, int] = {}
    for recipe in layer.recipes:
        j2 = float(raw.jobs2.get(recipe.key, 0.0))
        need = max(0, jobs1.get(recipe.key, 0) - recipe.owned_formulas)
        # Formulas for W2 jobs are bought now (D11, 2026-10-27).
        need = max(need, max(0, int(math.ceil(j2 - _TOL)) - recipe.owned_formulas))
        need = max(need, int(raw.new_formulas.get(recipe.key, 0)))
        if need > 0 and recipe.formula_price is not None:
            new_f[recipe.key] = need
    jobs_used = sum(jobs1.values())
    slot_slack1 = max(0.0, float(jobs_used - window.slots))
    slot_slack2 = max(0.0, float(sum(raw.jobs2.values()) - window.slots_w2))
    unmet = {p: q for p, q in raw.short1.items() if p not in window.buffer}
    if not raw.success:
        for p, dem in hard_window.demand.items():
            covered = (
                float(window.on_hand.get(p, 0.0))
                + float(window.incoming1.get(p, 0.0))
                + float(buy1.get(p, 0.0))
                + float(raw.defer.get(p, 0.0))
            )
            for recipe in layer.recipes:
                if recipe.product_type_id != p:
                    continue
                covered += float(recipe.outputs.get(p, 0.0)) * float(runs1.get(recipe.key, 0))
            gap = float(dem) - covered
            if gap > _EPS:
                unmet[p] = max(unmet.get(p, 0.0), gap)
    warnings = [
        _dropped_runs_warning(
            layer, window, hard_window, raw, drop, runs1, recomputed, buy_later)
        for drop in dropped_runs
    ]
    if _raw_solve_failed(raw):
        warnings.append(f"Solver: {raw.message}")
    if slot_slack1 > _EPS or raw.slot_slack1 > _EPS:
        if any(
            r.product_type_id in window.manual_build and jobs1.get(r.key, 0) > 0
            for r in layer.recipes
        ):
            warnings.append("Manual Build exceeds reaction slot capacity in W1")
        else:
            # Should be rare after hard-slot re-solve; still surface it.
            warnings.append("Reaction jobs exceed W1 slot capacity")
    for p, qty in unmet.items():
        warnings.append(
            f"Unmet W1 demand for {window.type_label(p)}: {_units_text(qty)} units")
    warnings.extend(_unpriced_short_input_warnings(layer, window, runs1))
    return runs1, jobs1, buy1, new_f, unmet, slot_slack1, slot_slack2, warnings, buy_later


def _w1_consumption(
    layer: ReactionLayer, runs1: Mapping[str, float],
) -> dict[int, float]:
    by_key = {r.key: r for r in layer.recipes}
    consumed: dict[int, float] = {}
    for key, n_runs in runs1.items():
        if n_runs <= 0:
            continue
        for m, qty in by_key[key].inputs.items():
            consumed[m] = consumed.get(m, 0.0) + float(qty) * n_runs
    return consumed


def _unpriced_short_input_warnings(
    layer: ReactionLayer,
    window: ReactionWindow,
    runs1: Mapping[str, float],
) -> list[str]:
    """Rounded W1 runs can need more of an input than is on hand while that
    input has no price, so the shortfall cannot be bought. The runs are kept
    (the user decides); the gap is stated instead of passing silently."""
    out: list[str] = []
    for m, need in sorted(_w1_consumption(layer, runs1).items()):
        if m in window.prices:
            continue
        short = need - float(window.on_hand.get(m, 0.0))
        if short > _EPS:
            out.append(
                f"Input {window.type_label(m)} short by {_units_text(short)} units "
                "and has no price")
    return out


def _cut_buffer_runs_over_cap(
    layer: ReactionLayer,
    window: ReactionWindow,
    hard_window: ReactionWindow,
    raw: _RawSolve,
    runs1: dict[str, int],
    jobs1: dict[str, int],
    recomputed: dict[int, float],
) -> dict[int, float]:
    """Buffer solve: rounding W1 runs up can make the plan buy a reaction
    product above the first stage's purchases (``buffer_buy_cap``), e.g. an
    intermediate that an extra buffer run consumes. The buffer is never
    bought (D9), so runs of buffered products are cut one at a time while
    that lowers the purchases above the cap without raising their own
    product's purchase; what they would have made stays in ``buffer_open``.
    ``runs1`` / ``jobs1`` are updated in place; returns the new W1 buys."""
    cap = window.buffer_buy_cap or {}
    by_key = {r.key: r for r in layer.recipes}

    def excess(buys: Mapping[int, float]) -> float:
        return sum(
            max(0.0, float(buys.get(p, 0.0)) - float(cap.get(p, 0.0)) - _EPS)
            for p in layer.product_ids
        )

    current = excess(recomputed)
    while current > 0.0:
        best: Optional[tuple[float, str, dict[int, float]]] = None
        for key in sorted(runs1):
            recipe = by_key[key]
            if runs1[key] <= 0 or window.buffer_of(recipe.product_type_id) <= _EPS:
                continue
            trial = dict(runs1)
            trial[key] -= 1
            buys = _recompute_buy1(layer, hard_window, trial, raw.defer)
            product = recipe.product_type_id
            if float(buys.get(product, 0.0)) > float(recomputed.get(product, 0.0)) + _EPS:
                continue  # the run also serves the demand without buffer
            value = excess(buys)
            if value < current - _EPS and (best is None or value < best[0] - _EPS):
                best = (value, key, buys)
        if best is None:
            break
        current, key, recomputed = best
        runs1[key] -= 1
        fit = by_key[key].fit
        jobs1[key] = min(
            jobs1.get(key, 0),
            int(math.ceil(runs1[key] / fit - _TOL)) if runs1[key] > 0 and fit > 0 else 0,
        )
    return recomputed


def _w1_cost_of(
    layer: ReactionLayer,
    window: ReactionWindow,
    runs1: Mapping[str, float],
    new_formulas: Mapping[str, int],
    buy1: Mapping[int, float],
) -> float:
    """Rounded W1 plan cost: fees, purchases (incl. W2 feeds), formulas."""
    payback = max(window.formula_payback_cycles, _EPS)
    by_key = {r.key: r for r in layer.recipes}
    total = 0.0
    for key, n in runs1.items():
        total += by_key[key].fee_per_run * n
    for key, n_new in new_formulas.items():
        price = by_key[key].formula_price
        if price is not None and n_new:
            total += float(price) * n_new / payback
    for m, qty in buy1.items():
        if m in window.prices:
            total += float(window.prices[m]) * qty
    return total


def _real_cost(layer: ReactionLayer, window: ReactionWindow, raw: _RawSolve) -> float:
    """Real ISK of a two-window solve: fees and purchases of both windows at
    market price, formulas over their payback, minus the carry credit on
    stock kept for the next cycle. No end-product premium, no short or slot
    penalty (those steer the solver, they are not ISK)."""
    carry = sum(
        float(window.prices.get(m) or 0.0) * _CARRY_VALUE_SHARE * qty
        for m, qty in raw.keep.items()
    )
    return (
        _w1_cost_of(layer, window, raw.runs1, raw.new_formulas, raw.buy1)
        + _w2_preview_cost_of(layer, window, raw.runs2, raw.buy2)
        - carry
    )


def _w2_preview_cost_of(
    layer: ReactionLayer,
    window: ReactionWindow,
    runs2: Mapping[str, float],
    buy2: Mapping[int, float],
) -> float:
    by_key = {r.key: r for r in layer.recipes}
    total = 0.0
    for key, n in runs2.items():
        total += by_key[key].fee_per_run * n
    for m, qty in buy2.items():
        if m in window.prices:
            total += float(window.prices[m]) * qty
    return total


def _finalize(
    layer: ReactionLayer,
    window: ReactionWindow,
    raw: _RawSolve,
    *,
    base_lp: _RawSolve,
) -> ReactionPlan:
    runs1, jobs1, buy1, new_f, unmet, slot_slack1, slot_slack2, warnings, buy_later = _postprocess(
        layer, window, raw,
    )
    buy2 = dict(raw.buy2)
    for m, qty in buy_later.items():
        buy2[m] = buy2.get(m, 0.0) + qty
    w1_cost = _w1_cost_of(layer, window, runs1, new_f, buy1)
    w2_cost = _w2_preview_cost_of(layer, window, raw.runs2, buy2)
    total = w1_cost + w2_cost

    allocations = []
    for recipe in layer.recipes:
        n_jobs = jobs1.get(recipe.key, 0)
        n_runs = float(runs1.get(recipe.key, 0))
        if n_jobs <= 0 and n_runs <= 0 and new_f.get(recipe.key, 0) <= 0:
            continue
        units = {
            m: float(qty) * n_runs for m, qty in recipe.outputs.items() if n_runs
        }
        allocations.append(RecipeAllocation(
            recipe_key=recipe.key,
            product_type_id=recipe.product_type_id,
            jobs=n_jobs,
            runs=n_runs,
            runs_per_job=(n_runs / n_jobs) if n_jobs else 0.0,
            units=units,
            formulas_to_buy=new_f.get(recipe.key, 0),
            formulas_needed_next_window=max(
                0, int(math.ceil(float(raw.jobs2.get(recipe.key, 0.0)) - _TOL))),
        ))

    preview_recipes = []
    for recipe in layer.recipes:
        n_jobs_f = float(raw.jobs2.get(recipe.key, 0.0))
        n_runs = float(raw.runs2.get(recipe.key, 0.0))
        if n_jobs_f <= _EPS and n_runs <= _EPS:
            continue
        units = {
            m: float(qty) * n_runs for m, qty in recipe.outputs.items() if n_runs > _EPS
        }
        n_jobs_disp = int(round(n_jobs_f)) if n_jobs_f > _EPS else 0
        preview_recipes.append(RecipeAllocation(
            recipe_key=recipe.key,
            product_type_id=recipe.product_type_id,
            jobs=n_jobs_disp,
            runs=n_runs,
            runs_per_job=(n_runs / n_jobs_f) if n_jobs_f > _EPS else 0.0,
            units=units,
            formulas_to_buy=0,
        ))
    next_window = NextWindowPreview(
        recipes=tuple(preview_recipes),
        buy=buy2,
        jobs_used=float(sum(raw.jobs2.values())),
    )

    slot_shadow, formula_shadows = _shadow_prices(layer, window, raw, base_lp)
    buffer_open = _buffer_open(layer, window, runs1, buy1, raw.runs2, buy2)
    buffer_open_after_w2 = _buffer_open_after_w2(
        layer, window, runs1, raw.runs2, buy1, buy2, buffer_open)

    by_key = {r.key: r for r in layer.recipes}
    formulas_count = sum(int(n) for n in new_f.values() if n)
    formulas_isk = 0.0
    for key, n_new in new_f.items():
        price = by_key[key].formula_price
        if price is not None and n_new:
            formulas_isk += float(price) * int(n_new)

    return ReactionPlan(
        recipes=tuple(allocations),
        buy=buy1,
        total_cost=total,
        slot_shadow_price=slot_shadow,
        formula_shadow_prices=formula_shadows,
        warnings=tuple(dict.fromkeys(warnings)),
        unmet_demand=unmet,
        jobs_used=sum(jobs1.values()),
        slots=window.slots,
        next_window=next_window,
        deferred=dict(raw.defer),
        w1_cost=w1_cost,
        w2_preview_cost=w2_cost,
        formulas_to_buy_count=formulas_count,
        formulas_to_buy_isk=formulas_isk,
        buffer_target={p: window.buffer_of(p) for p in window.buffer},
        buffer_open=buffer_open,
        buffer_open_after_w2=buffer_open_after_w2,
        solve_ok=not _raw_solve_failed(raw),
    )


def _net_output(
    layer: ReactionLayer, *runs_maps: Mapping[str, float],
) -> dict[int, float]:
    """Output minus input per material over the given runs."""
    by_key = {r.key: r for r in layer.recipes}
    net: dict[int, float] = {}
    for runs in runs_maps:
        for key, n_runs in runs.items():
            if n_runs <= 0:
                continue
            recipe = by_key[key]
            for m, qty in recipe.outputs.items():
                net[m] = net.get(m, 0.0) + float(qty) * n_runs
            for m, qty in recipe.inputs.items():
                net[m] = net.get(m, 0.0) - float(qty) * n_runs
    return net


def _buffer_open_after_w2(
    layer: ReactionLayer,
    window: ReactionWindow,
    runs1: Mapping[str, float],
    runs2: Mapping[str, float],
    buy1: Mapping[int, float],
    buy2: Mapping[int, float],
    open_w1: Mapping[int, float],
) -> dict[int, float]:
    """Buffer units still open after the W2 preview: stock at the end of W2
    (on hand, all incoming, purchases of both windows, net output of the
    rounded W1 runs and the W2 preview runs) above the demand without buffer
    of both windows, compared with the buffer target. W2 only fills what W1
    left open (``bshort2 <= short1``), so this never exceeds ``open_w1``."""
    if not window.buffer:
        return {}
    net = _net_output(layer, runs1, runs2)
    hard = window.hard_demand()
    out: dict[int, float] = {}
    for p in window.buffer:
        target = window.buffer_of(p)
        if target <= _EPS:
            continue
        left = (
            float(window.on_hand.get(p, 0.0)) + float(window.incoming1.get(p, 0.0))
            + float(window.incoming2.get(p, 0.0))
            + float(buy1.get(p, 0.0)) + float(buy2.get(p, 0.0))
            + net.get(p, 0.0) - hard.get(p, 0.0) - window.demand2(p)
        )
        open_qty = min(target - max(0.0, left), float(open_w1.get(p, 0.0)))
        if open_qty > _EPS:
            out[p] = open_qty
    return out


def _buffer_open(
    layer: ReactionLayer,
    window: ReactionWindow,
    runs1: Mapping[str, float],
    buy1: Mapping[int, float],
    runs2: Mapping[str, float],
    buy2: Mapping[int, float],
) -> dict[int, float]:
    """Buffer units W1 leaves unfilled: stock after W1 (on hand, incoming
    before W2, purchases, net W1 output) above the demand without buffer,
    compared with the buffer target. Stock the W2 preview runs consume (and
    W2 purchases do not cover) is an input, not buffer: W2 jobs cannot use a
    filled buffer unit (``_solve_mip``'s W2 input row)."""
    if not window.buffer:
        return {}
    net = _net_output(layer, runs1)
    w2_inputs = _w1_consumption(layer, runs2)
    hard = window.hard_demand()
    out: dict[int, float] = {}
    for p in window.buffer:
        target = window.buffer_of(p)
        if target <= _EPS:
            continue
        left = (
            float(window.on_hand.get(p, 0.0)) + float(window.incoming1.get(p, 0.0))
            + float(buy1.get(p, 0.0)) + net.get(p, 0.0) - hard.get(p, 0.0)
            - max(0.0, w2_inputs.get(p, 0.0) - float(buy2.get(p, 0.0)))
        )
        open_qty = target - max(0.0, left)
        if open_qty > _EPS:
            out[p] = min(target, open_qty)
    return out


def _chaining_comparisons(
    layer: ReactionLayer,
    window: ReactionWindow,
    plan: ReactionPlan,
    *,
    base_lp: _RawSolve,
) -> tuple[ChainingComparison, ...]:
    """D10: compare buy-now vs wait on the same continuous LP basis.

    Wait forces the product's full need into W2. Both sides are measured in
    real ISK (``_real_cost``: fees, formulas, purchases at market price,
    minus the carry credit), never the objective: the objective also prices
    open buffer units and reaction-product buys at buy price plus the
    end-product premium. Until 2026-12-06 the saving was the objective
    difference; deferring the need let on-hand stock cover the open buffer,
    so the premium-weighted buffer short vanished and Ferrogel showed 88 B
    "saved" while waiting really cost about 3 B more. The wait probe keeps
    the buy-now solve's shorts fixed (same open buffer on both sides).
    ``isk_saved_by_waiting = buy_now - wait`` and may be negative (waiting
    costs more).
    """
    by_key = {r.key: r for r in layer.recipes}
    bought_reaction = {
        m for m, qty in plan.buy.items()
        if qty > _EPS and m in layer.reaction_material_ids
    }

    def _reaction_inputs(product_id: int) -> set[int]:
        ids: set[int] = set()
        for recipe in layer.recipes:
            if recipe.product_type_id != product_id:
                continue
            for m in recipe.inputs:
                if m in layer.reaction_material_ids:
                    ids.add(m)
        return ids

    affected: dict[int, set[int]] = {}
    for alloc in plan.recipes:
        recipe = by_key[alloc.recipe_key]
        r_inputs = _reaction_inputs(recipe.product_type_id)
        if not r_inputs:
            continue
        short_inputs = {
            m for m in recipe.inputs
            if m in bought_reaction or (
                m in layer.reaction_material_ids
                and float(window.on_hand.get(m, 0.0)) + _EPS
                < float(recipe.inputs[m]) * alloc.runs
                and alloc.runs > 0
            )
        }
        if short_inputs:
            affected.setdefault(recipe.product_type_id, set()).update(short_inputs)

    for product_id, qty in plan.buy.items():
        if qty <= _EPS or product_id not in layer.product_ids:
            continue
        r_inputs = _reaction_inputs(product_id)
        if not r_inputs:
            continue
        affected.setdefault(product_id, set()).update(r_inputs)

    # The buffer is never bought, so it never makes buying vs waiting a
    # question: compare on the demand without buffer.
    hard = window.hard_demand()
    for product_id, demand in hard.items():
        if demand <= _EPS or product_id in affected:
            continue
        r_inputs = _reaction_inputs(product_id)
        if not r_inputs:
            continue
        product_recipes = [r for r in layer.recipes if r.product_type_id == product_id]
        recipe = min(product_recipes, key=lambda r: r.fee_per_run)
        out = float(recipe.outputs.get(product_id, 0.0)) or 1.0
        runs_needed = max(
            0.0,
            demand - float(window.on_hand.get(product_id, 0.0))
            - float(window.incoming1.get(product_id, 0.0)),
        ) / out
        short_inputs = {
            m for m, qty in recipe.inputs.items()
            if m in layer.reaction_material_ids
            and float(window.on_hand.get(m, 0.0)) + _EPS < float(qty) * runs_needed
        }
        if short_inputs:
            affected[product_id] = short_inputs

    # A stored "wait" keeps deferring demand even when no input is short,
    # so it always gets a row: otherwise it acts but cannot be seen or
    # switched back (found live 2026-11-07, Fullerides).
    for product_id, choice in window.chain_choice.items():
        if choice == "wait" and product_id in layer.product_ids:
            affected.setdefault(product_id, set())
    # A product with only buffer demand has nothing to defer (W1 buffer runs
    # of it reach the first loop when its inputs are short on hand).
    affected = {
        p: ids for p, ids in affected.items()
        if hard.get(p, 0.0) > _EPS or window.chain_choice.get(p) == "wait"
    }

    buy_now_cost = _real_cost(layer, window, base_lp) if base_lp.success else plan.total_cost
    comparisons: list[ChainingComparison] = []
    for product_id, short_ids in sorted(affected.items()):
        wait_raw = _solve_mip(
            layer, window,
            allow_defer={product_id},
            force_defer={product_id: float(hard.get(product_id, 0.0))},
            continuous=True,
            fixed_shorts=base_lp if base_lp.success else None,
        )
        wait_cost = _real_cost(layer, window, wait_raw) if wait_raw.success else buy_now_cost
        saved = buy_now_cost - wait_cost
        units = float(hard.get(product_id, 0.0))
        preferred = window.chain_choice.get(product_id, "buy")
        if preferred not in ("buy", "wait"):
            preferred = "buy"
        comparisons.append(ChainingComparison(
            product_type_id=product_id,
            buy_now_cost=buy_now_cost,
            wait_cost=wait_cost,
            isk_saved_by_waiting=saved,
            units_delayed=units,
            preferred=preferred,
            short_input_ids=tuple(sorted(short_ids)),
        ))
    return tuple(comparisons)


# ---------------------------------------------------------- planner wiring
def _recipe_inputs_per_run(
    blueprint_id: int,
    activity_id: int,
    material_mult: float,
) -> dict[int, float]:
    """ME-reduced inputs per run as a continuous ``base × mult``.

    EVE rounds ``ceil(base × mult × runs)`` once per job, not per run.
    Rounding here per run overstates purchases; real job quantities are
    rounded where jobs are built (``_material_qty``).
    """
    out: dict[int, float] = {}
    for material_id, base_qty in storage.get_blueprint_materials(blueprint_id, activity_id):
        qty = float(base_qty) * float(material_mult)
        if qty > 0:
            out[int(material_id)] = qty
    return out


def _formula_price(
    blueprint_id: int,
    cfg: ProductionConfig,
    home: Mapping[int, Any],
    jita: Mapping[int, Any],
) -> Optional[float]:
    from . import pricing
    from .engine import _haul_volume
    return pricing.buy_price(blueprint_id, home, jita, _haul_volume(blueprint_id, cfg), cfg)


def build_layer(
    cfg: ProductionConfig,
    demand: Mapping[int, float],
    *,
    home: Mapping[int, Any],
    jita: Mapping[int, Any],
    cost_indices: Mapping[str, Any],
    adjusted_prices: Mapping[int, float],
    cost_memo: Mapping[int, Optional[float]],
    owner_character_ids: Optional[list[int]] = None,
    owner_corporation_ids: Optional[list[int]] = None,
    exclude_location_ids: Optional[list[int]] = None,
    exclude_hangar: Optional[storage.ExcludedHangar] = None,
) -> ReactionLayer:
    """Build the reaction recipe set the solver may run for ``demand``.

    Normal recipe for every demanded Reaction product; alchemy recipe too
    when ``alchemy_reactions_enabled`` and an Unrefined alternative exists
    (same ``find_alchemy_alternative`` + scrapmetal yield as ``_alchemy_yield``).
    Seconds/ME from ``_activity_mods``, fee from EIV x ``_job_cost_rate``,
    ``fit`` from ``reaction_cycle_days``, owned formulas from
    ``storage.count_owned_formula_originals``, formula price from
    ``pricing.buy_price``.
    """
    from .engine import (
        _activity_mods, _alchemy_yield, classify_activity, find_alchemy_alternative,
    )

    product_ids = sorted({int(p) for p, qty in demand.items() if qty > _EPS})
    # Close under reaction inputs so composite intermediates get recipes too
    # even when only the composite is in demand (W1 may still react them for W2).
    frontier = list(product_ids)
    seen: set[int] = set(product_ids)
    while frontier:
        tid = frontier.pop()
        activity, bp = classify_activity(tid)
        if activity != "Reaction" or bp is None:
            continue
        blueprint_id, activity_id, _ = bp
        material_mult, _, _ = _activity_mods(
            "Reaction", tid, cfg, cost_indices, blueprint_id)
        for mid in _recipe_inputs_per_run(blueprint_id, activity_id, material_mult):
            m_act, m_bp = classify_activity(mid)
            if m_act == "Reaction" and m_bp is not None and mid not in seen:
                seen.add(mid)
                frontier.append(mid)
                product_ids.append(mid)

    # Alchemy alternatives may introduce Unrefined blueprints not in product_ids.
    alchemy_targets: list[int] = []
    if cfg.alchemy_reactions_enabled:
        for tid in list(product_ids):
            if cost_indices.get(f"alchemy:{tid}") or find_alchemy_alternative(tid):
                alchemy_targets.append(tid)

    blueprint_ids: set[int] = set()
    pending_normal: list[tuple[int, int, int, float]] = []  # tid, bp_id, act_id, product_qty
    for tid in product_ids:
        activity, bp = classify_activity(tid)
        if activity != "Reaction" or bp is None:
            continue
        blueprint_id, activity_id, product_qty = bp
        blueprint_ids.add(int(blueprint_id))
        pending_normal.append((tid, int(blueprint_id), int(activity_id), float(product_qty)))

    pending_alchemy: list[tuple[int, tuple, int, dict[int, int]]] = []
    for tid in alchemy_targets:
        resolved = _alchemy_yield(tid, cost_indices)
        if resolved is None:
            # cost_indices may not yet hold alchemy:<tid> (e.g. type only
            # reached as an intermediate). Resolve and cache for this call.
            alt = find_alchemy_alternative(tid)
            if alt is None:
                continue
            # Mutating caller's cost_indices is intentional: same shape
            # _PlanContext uses, and _alchemy_yield reads it.
            if hasattr(cost_indices, "__setitem__"):
                cost_indices[f"alchemy:{tid}"] = alt  # type: ignore[index]
            resolved = _alchemy_yield(tid, cost_indices)
            if resolved is None:
                continue
        alchemy_recipe, unrefined_type_id, reprocessed = resolved
        blueprint_id = int(alchemy_recipe[0])
        blueprint_ids.add(blueprint_id)
        pending_alchemy.append((tid, alchemy_recipe, int(unrefined_type_id), reprocessed))

    owned = storage.count_owned_formula_originals(
        sorted(blueprint_ids) if blueprint_ids else None,
        owner_character_ids=owner_character_ids,
        owner_corporation_ids=owner_corporation_ids,
        exclude_location_ids=exclude_location_ids,
        exclude_hangar=exclude_hangar,
    )

    recipes: list[ReactionRecipe] = []
    for tid, blueprint_id, activity_id, product_qty in pending_normal:
        material_mult, time_mult, job_cost_rate = _activity_mods(
            "Reaction", tid, cfg, cost_indices, blueprint_id)
        base_time = storage.get_blueprint_time(blueprint_id, activity_id) or 0
        seconds = float(base_time) * float(time_mult)
        materials = storage.get_blueprint_materials(blueprint_id, activity_id)
        eiv = sum(
            float(base_qty) * float(adjusted_prices.get(int(mid), 0.0))
            for mid, base_qty in materials
        )
        fee = eiv * float(job_cost_rate)
        inputs = _recipe_inputs_per_run(blueprint_id, activity_id, material_mult)
        outputs = {tid: float(product_qty)}
        recipes.append(ReactionRecipe(
            key=f"normal:{tid}",
            product_type_id=tid,
            blueprint_type_id=blueprint_id,
            seconds_per_run=seconds,
            fee_per_run=fee,
            inputs=inputs,
            outputs=outputs,
            fit=fit_runs(seconds, cfg.reaction_cycle_days),
            owned_formulas=int(owned.get(blueprint_id, 0)),
            formula_price=_formula_price(blueprint_id, cfg, home, jita),
            job_product_type_id=tid,
        ))

    for tid, alchemy_recipe, unrefined_type_id, reprocessed in pending_alchemy:
        blueprint_id, activity_id, _reprocess_qty = (
            int(alchemy_recipe[0]), int(alchemy_recipe[1]), float(alchemy_recipe[2]))
        material_mult, time_mult, job_cost_rate = _activity_mods(
            "Reaction", unrefined_type_id, cfg, cost_indices, blueprint_id)
        base_time = storage.get_blueprint_time(blueprint_id, activity_id) or 0
        seconds = float(base_time) * float(time_mult)
        materials = storage.get_blueprint_materials(blueprint_id, activity_id)
        eiv = sum(
            float(base_qty) * float(adjusted_prices.get(int(mid), 0.0))
            for mid, base_qty in materials
        )
        fee = eiv * float(job_cost_rate)
        inputs = _recipe_inputs_per_run(blueprint_id, activity_id, material_mult)
        outputs = {int(m): float(q) for m, q in reprocessed.items() if q > 0}
        recipes.append(ReactionRecipe(
            key=f"alchemy:{tid}",
            product_type_id=tid,
            blueprint_type_id=blueprint_id,
            seconds_per_run=seconds,
            fee_per_run=fee,
            inputs=inputs,
            outputs=outputs,
            fit=fit_runs(seconds, cfg.reaction_cycle_days),
            owned_formulas=int(owned.get(blueprint_id, 0)),
            formula_price=_formula_price(blueprint_id, cfg, home, jita),
            job_product_type_id=unrefined_type_id,
        ))

    return ReactionLayer(recipes=tuple(recipes))


def carry_need_from_layer(
    layer: ReactionLayer,
    demand: Mapping[int, float],
    factor: float = 1.0,
) -> dict[int, float]:
    """Units of every raw input one more cycle would use (carry value cap).

    The next cycle's product demand (``demand x factor``, as W2) expanded
    through the normal recipes down to raw inputs, pooled per material.
    Alchemy is left out: the normal recipe is the reference for what a
    cycle consumes. Reaction products of the layer (Hexite) get no entry:
    crediting them would make the solver react extra units only to refill
    the stock, which the slot rule values at 0 (production run on Server 1,
    2026-10-30: 78 -> 168 jobs, W1 cost 6.3 -> 15.7 B)."""
    normal = {
        r.product_type_id: r for r in layer.recipes if not r.key.startswith("alchemy:")
    }
    need: dict[int, float] = {}
    queue: list[tuple[int, float, int]] = [
        (int(p), float(q) * max(0.0, float(factor)), 0)
        for p, q in demand.items() if q > _EPS
    ]
    while queue:
        tid, qty, depth = queue.pop()
        if qty <= _EPS:
            continue
        need[tid] = need.get(tid, 0.0) + qty
        recipe = normal.get(tid)
        out = float(recipe.outputs.get(tid, 0.0)) if recipe is not None else 0.0
        if recipe is None or out <= 0 or depth >= 10:
            continue
        runs = qty / out
        for mid, per_run in recipe.inputs.items():
            queue.append((int(mid), float(per_run) * runs, depth + 1))
    return {m: q for m, q in need.items() if m not in layer.product_ids}


def build_window(
    cfg: ProductionConfig,
    demand: Mapping[int, float],
    layer: ReactionLayer,
    *,
    home: Mapping[int, Any],
    jita: Mapping[int, Any],
    cost_memo: Mapping[int, Optional[float]],
    manual_overrides: Mapping[int, str],
    manual_stock: Mapping[int, float],
    chain_choice: Optional[Mapping[int, str]] = None,
    character_rows: Optional[list] = None,
    industry_jobs: Optional[list[tuple]] = None,
    cycle_demand: Optional[Mapping[int, float]] = None,
    buffer: Optional[Mapping[int, float]] = None,
    value_per_unit: Optional[Mapping[int, float]] = None,
) -> tuple[ReactionWindow, WindowState]:
    """Capacities, stocks, prices and demand for ``solve`` (plan section 3/4).

    ``buffer`` is the overbuild-buffer share of ``demand`` (D9 revised).
    ``value_per_unit`` is the end-product value per unit of a reaction
    product (``ReactionWindow.buy_premium``).

    ``on_hand`` = ``_stock_on_hand`` + jobs ending before the window;
    ``incoming1``/``incoming2`` from ``window_state``. Incoming that
    ``window_state`` does not see (manufacturing jobs of fuel blocks, manual
    incoming) goes to ``incoming1``: it covers demand but never feeds this
    window's inputs. Without a window date, everything ``_current_stock``
    counts beyond the hangar is ``incoming1``.
    Prices: ``pricing.buy_price``; buildable non-layer inputs (fuel blocks)
    fall back to ``cost_memo``. ``carry_need`` is set when
    ``reaction_stock_carry_value`` is on.
    """
    from . import pricing
    from .engine import (
        _current_stock, _haul_volume, _manual_incoming_qty, _stock_on_hand, classify_activity,
    )

    state = window_state(
        cfg, character_rows=character_rows, industry_jobs=industry_jobs)

    material_ids: set[int] = (
        set(int(p) for p in demand) | set(int(p) for p in (cycle_demand or {}))
        | set(layer.product_ids))
    for recipe in layer.recipes:
        material_ids.update(int(m) for m in recipe.inputs)
        material_ids.update(int(m) for m in recipe.outputs)

    on_hand: dict[int, float] = {}
    incoming1: dict[int, float] = dict(state.incoming1_from_jobs)
    incoming2: dict[int, float] = dict(state.incoming2_from_jobs)
    window_dt = effective_window_datetime(
        cfg.reaction_window_next, float(cfg.reaction_window_interval_days),
    )

    for mid in material_ids:
        activity, bp = classify_activity(mid)
        hangar = float(_stock_on_hand(mid, dict(manual_stock), cfg))
        from_jobs = float(state.on_hand_from_jobs.get(mid, 0.0))
        on_hand[mid] = hangar + from_jobs
        if window_dt is None or activity != "Reaction":
            # No window date: all slots free, and window_state split nothing.
            # With a date, window_state splits reaction jobs only; incoming of
            # other types (fuel block jobs, manual incoming) is still counted.
            # Either way it covers demand but cannot feed W1 inputs (D12).
            total = float(_current_stock(mid, dict(manual_stock), cfg, bp))
            extra = max(0.0, total - hangar)
        else:
            extra = float(_manual_incoming_qty(mid))
        if extra > _EPS:
            incoming1[mid] = incoming1.get(mid, 0.0) + extra

    prices: dict[int, float] = {}
    for mid in material_ids:
        volume = _haul_volume(mid, cfg)
        price = pricing.buy_price(mid, home, jita, volume, cfg)
        if price is not None and price > 0:
            prices[mid] = float(price)
            continue
        # Fuel blocks etc.: planner's best buy-or-build unit cost.
        if mid not in layer.product_ids:
            memo = cost_memo.get(mid)
            if memo is not None and memo > 0:
                prices[mid] = float(memo)

    manual_buy = frozenset(
        int(t) for t, choice in manual_overrides.items() if choice == "Buy")
    manual_build = frozenset(
        int(t) for t, choice in manual_overrides.items() if choice == "Build")

    window = ReactionWindow(
        slots=int(state.free_slots),
        slots2=int(state.free_slots_w2),
        on_hand=on_hand,
        incoming1=incoming1,
        incoming2=incoming2,
        demand={int(k): float(v) for k, v in demand.items() if v > _EPS},
        prices=prices,
        type_names=_type_names(sorted(
            set(layer.product_ids) | {int(k) for k in demand}
            | {int(k) for k in (cycle_demand or {})}
        )),
        manual_buy=manual_buy,
        manual_build=manual_build,
        chain_choice=dict(chain_choice or {}),
        formula_payback_cycles=float(cfg.reaction_formula_payback_cycles),
        demand_factor=float(cfg.reaction_next_window_demand_factor),
        cycle_demand=(
            None if cycle_demand is None
            else {int(k): float(v) for k, v in cycle_demand.items() if v > _EPS}
        ),
        carry_need=(
            carry_need_from_layer(
                layer, demand if cycle_demand is None else cycle_demand,
                float(cfg.reaction_next_window_demand_factor))
            if cfg.reaction_stock_carry_value else {}
        ),
        buffer={
            int(k): min(float(v), float(demand.get(k, 0.0)))
            for k, v in (buffer or {}).items()
            if v > _EPS and float(demand.get(k, 0.0)) > _EPS
        },
        buy_premium={
            int(k): float(v) for k, v in (value_per_unit or {}).items()
            if v > _EPS and int(k) in layer.product_ids
        },
    )
    return window, state


def input_demand_from_plan(
    layer: ReactionLayer,
    plan: ReactionPlan,
) -> dict[int, float]:
    """Non-reaction inputs consumed by W1 runs (moon materials, fuel blocks).

    Reaction products stay inside the layer; only materials without a layer
    recipe go back into the planner walk as manufacturing/buy demand.
    """
    by_key = {r.key: r for r in layer.recipes}
    consumed: dict[int, float] = {}
    for alloc in plan.recipes:
        recipe = by_key.get(alloc.recipe_key)
        if recipe is None or alloc.runs <= _EPS:
            continue
        for mid, qty in recipe.inputs.items():
            if mid in layer.product_ids:
                continue
            consumed[mid] = consumed.get(mid, 0.0) + float(qty) * float(alloc.runs)
    return {m: q for m, q in consumed.items() if q > _EPS}


def layer_input_demand_from_plan(
    layer: ReactionLayer,
    plan: ReactionPlan,
) -> dict[int, float]:
    """Reaction products of the layer consumed as inputs by W1 runs
    (intermediates such as Ferrofluid in Ferrogel); the counterpart of
    ``input_demand_from_plan`` for the products it leaves out."""
    by_key = {r.key: r for r in layer.recipes}
    consumed: dict[int, float] = {}
    for alloc in plan.recipes:
        recipe = by_key.get(alloc.recipe_key)
        if recipe is None or alloc.runs <= _EPS:
            continue
        for mid, qty in recipe.inputs.items():
            if mid in layer.product_ids:
                consumed[mid] = consumed.get(mid, 0.0) + float(qty) * float(alloc.runs)
    return {m: q for m, q in consumed.items() if q > _EPS}


def order_runs_from_plan(
    layer: ReactionLayer,
    window: ReactionWindow,
    plan: ReactionPlan,
    order_demand: Mapping[int, float],
    order_ids: Optional[Mapping[int, set[str]]] = None,
) -> tuple[dict[str, float], dict[str, set[str]]]:
    """Special-order share of each W1 recipe's runs.

    The solver pools order and stock-target demand, so its jobs carry no
    order of their own. ``order_demand`` is the order pass's demand at the
    reaction boundary. Orders come first (SPECIAL_ORDERS_INTEGRATION_PLAN.md
    D4): stock on hand and incoming covers order demand before any built
    unit counts, and the rest of the order's need is taken from the built
    units, split over the recipes making the product by their output. A
    recipe's order runs then pass the same share of its inputs down to the
    reactions making them (composite -> intermediate). ``order_ids``
    ({product: order ids} at the boundary) follows the same edges.

    Returns ``({recipe_key: order runs (fractional)}, {recipe_key: order
    ids})``; recipes without an order share are left out.
    """
    by_key = {r.key: r for r in layer.recipes}
    allocs = [
        (by_key[a.recipe_key], float(a.runs)) for a in plan.recipes
        if a.recipe_key in by_key and a.runs > _EPS
    ]
    produced: dict[int, float] = {}
    for recipe, runs in allocs:
        out = float(recipe.outputs.get(recipe.product_type_id, 0.0))
        produced[recipe.product_type_id] = produced.get(recipe.product_type_id, 0.0) + out * runs
    ids: dict[int, set[str]] = {
        int(p): set(v) for p, v in (order_ids or {}).items() if v}
    order_runs: dict[str, float] = {}
    # A reaction chain is a DAG a few levels deep; each pass settles one
    # more level, so len(allocs) + 1 passes always reach the fixed point.
    for _ in range(len(allocs) + 1):
        need: dict[int, float] = {int(p): float(q) for p, q in order_demand.items() if q > _EPS}
        for recipe, _runs in allocs:
            share = order_runs.get(recipe.key, 0.0)
            if share <= _EPS:
                continue
            for mid, per_run in recipe.inputs.items():
                if mid in produced:
                    need[mid] = need.get(mid, 0.0) + float(per_run) * share
                    ids.setdefault(mid, set()).update(ids.get(recipe.product_type_id, set()))
        new_runs: dict[str, float] = {}
        for recipe, runs in allocs:
            p = recipe.product_type_id
            total = produced.get(p, 0.0)
            if total <= _EPS:
                continue
            available = float(window.on_hand.get(p, 0.0)) + float(window.incoming1.get(p, 0.0))
            from_jobs = min(total, max(0.0, need.get(p, 0.0) - available))
            if from_jobs > _EPS:
                new_runs[recipe.key] = runs * from_jobs / total
        if new_runs == order_runs:
            break
        order_runs = new_runs
    return order_runs, {key: set(ids.get(by_key[key].product_type_id, set())) for key in order_runs}


def alchemy_build_runs_from_plan(
    layer: ReactionLayer,
    plan: ReactionPlan,
) -> dict[tuple[int, int, int], int]:
    """``_expand_all``-shaped build_runs for W1 alchemy allocations only."""
    by_key = {r.key: r for r in layer.recipes}
    out: dict[tuple[int, int, int], int] = {}
    for alloc in plan.recipes:
        if not alloc.recipe_key.startswith("alchemy:"):
            continue
        recipe = by_key.get(alloc.recipe_key)
        if recipe is None or alloc.runs <= _EPS:
            continue
        runs = int(math.ceil(alloc.runs - _TOL))
        if runs <= 0:
            continue
        key = (recipe.blueprint_type_id, ACTIVITY_REACTION, recipe.queued_product_type_id)
        out[key] = out.get(key, 0) + runs
    return out


def apply_plan_to_build_buy(
    layer: ReactionLayer,
    plan: ReactionPlan,
    *,
    cost_memo: Mapping[int, Optional[float]],
    home: Mapping[int, Any],
    jita: Mapping[int, Any],
    cfg: ProductionConfig,
) -> tuple[
    dict[tuple[int, int, int], int],
    dict[int, float],
    dict[int, str],
    dict[int, Optional[float]],
    dict[tuple[int, int, int], ReactionRecipe],
]:
    """Map a W1 solution onto planner ``build_runs`` / ``buy_totals``.

    Returns
    ``(build_runs, buy_totals, capacity_reason, isk_given_up, recipe_by_key)``.
    ``buy_totals`` holds reaction products and formulas only — non-reaction
    inputs are left for the planner walk via ``input_demand_from_plan``.
    """
    from . import pricing
    from .engine import _haul_volume

    by_key = {r.key: r for r in layer.recipes}
    build_runs: dict[tuple[int, int, int], int] = {}
    buy_totals: dict[int, float] = {}
    capacity_reason: dict[int, str] = {}
    isk_given_up: dict[int, Optional[float]] = {}
    recipe_by_build_key: dict[tuple[int, int, int], ReactionRecipe] = {}

    for alloc in plan.recipes:
        recipe = by_key.get(alloc.recipe_key)
        if recipe is None:
            continue
        runs = int(math.ceil(alloc.runs - _TOL)) if alloc.runs > _EPS else 0
        if runs <= 0 and alloc.jobs <= 0:
            continue
        if runs > 0:
            key = (recipe.blueprint_type_id, ACTIVITY_REACTION, recipe.queued_product_type_id)
            build_runs[key] = build_runs.get(key, 0) + runs
            recipe_by_build_key[key] = recipe
        if alloc.formulas_to_buy > 0:
            buy_totals[recipe.blueprint_type_id] = (
                buy_totals.get(recipe.blueprint_type_id, 0.0) + float(alloc.formulas_to_buy)
            )
            # "formula_next_window": the W1 jobs fit the owned formulas, the
            # purchase is only for the W2 preview's jobs (D11).
            capacity_reason[recipe.blueprint_type_id] = (
                "formula" if alloc.jobs > recipe.owned_formulas else "formula_next_window")
            if recipe.formula_price is not None:
                isk_given_up[recipe.blueprint_type_id] = (
                    float(recipe.formula_price) * float(alloc.formulas_to_buy)
                )

    # "inputs" instead of "capacity" when a limit other than slots forced
    # the buy (gap 7, D10):
    # - a W1 job needs it as an input at the window and W1 output cannot
    #   feed W1, so no slot count would have avoided it ("inputs" always);
    # - the chained product itself, bought while slots are still free
    #   because its own reaction inputs were not on hand. With full slots
    #   that product could also be short of slots, so it stays "capacity".
    slots_binding = plan.jobs_used >= plan.slots
    short_inputs: set[int] = set()
    for comparison in plan.chaining:
        short_inputs.update(comparison.short_input_ids)
    chained_products = {c.product_type_id for c in plan.chaining}

    for mid, qty in plan.buy.items():
        if qty <= _EPS:
            continue
        if mid not in layer.product_ids:
            # Moon materials / fuel: planner walk owns these.
            continue
        buy_totals[mid] = buy_totals.get(mid, 0.0) + float(qty)
        # D4: "capacity" / "inputs" only when a limit forces a buy that
        # building would have done cheaper. A buy that is simply cheaper stays
        # an ordinary Buy List row (capacity_reason None).
        build_cost = cost_memo.get(mid)
        buy_px = pricing.buy_price(mid, home, jita, _haul_volume(mid, cfg), cfg)
        if build_cost is not None and buy_px is not None:
            given_up = (float(buy_px) - float(build_cost)) * float(qty)
            if given_up > _EPS:
                inputs_limited = mid in short_inputs or (
                    not slots_binding and mid in chained_products)
                capacity_reason[mid] = "inputs" if inputs_limited else "capacity"
                isk_given_up[mid] = given_up
            else:
                isk_given_up[mid] = None
        else:
            isk_given_up[mid] = None

    return build_runs, buy_totals, capacity_reason, isk_given_up, recipe_by_build_key


def _recipe_kind(recipe_key: str) -> str:
    return "alchemy" if recipe_key.startswith("alchemy:") else "normal"


def _type_names(type_ids: Sequence[int]) -> dict[int, str]:
    """SDE type_id → name for the payload; missing ids omitted."""
    if not type_ids:
        return {}
    rows = storage.get_sde_types_bulk(list(type_ids))
    out: dict[int, str] = {}
    for tid, row in rows.items():
        if row is not None and len(row) > 2 and row[2]:
            out[int(tid)] = str(row[2])
    return out


def plan_payload(
    plan: ReactionPlan,
    state: WindowState,
    cfg: ProductionConfig,
    *,
    component_slot_days: float = 0.0,
    w2_demand: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """JSON-friendly ``reaction_capacity`` block for both plan results.

    ``w2_demand`` says where W2 demand came from (D16): ``source`` "sales"
    or "backlog", type counts and the reason sales were not used."""
    type_ids: set[int] = set()
    for a in plan.recipes:
        type_ids.add(a.product_type_id)
    for c in plan.chaining:
        type_ids.add(c.product_type_id)
    if plan.next_window is not None:
        for a in plan.next_window.recipes:
            type_ids.add(a.product_type_id)
    type_ids.update(plan.buffer_target)
    names = _type_names(sorted(type_ids))
    buffer_rows = sorted(
        (
            {
                "product_type_id": p,
                "type_name": names.get(p),
                "target": target,
                "open": float(plan.buffer_open.get(p, 0.0)),
                "filled": max(0.0, target - float(plan.buffer_open.get(p, 0.0))),
                "open_after_w2": float(plan.buffer_open_after_w2.get(p, 0.0)),
            }
            for p, target in plan.buffer_target.items()
            if target > _EPS
        ),
        key=lambda row: (-row["open"], row["type_name"] or ""),
    )

    by_recipe = [
        {
            "recipe_key": a.recipe_key,
            "product_type_id": a.product_type_id,
            "type_name": names.get(a.product_type_id),
            "recipe_kind": _recipe_kind(a.recipe_key),
            "jobs": a.jobs,
            "runs": a.runs,
            "runs_per_job": a.runs_per_job,
            "formulas_to_buy": a.formulas_to_buy,
            "formulas_needed_next_window": a.formulas_needed_next_window,
            "units": {str(k): v for k, v in a.units.items()},
        }
        for a in plan.recipes
    ]
    chaining = [
        {
            "product_type_id": c.product_type_id,
            "type_name": names.get(c.product_type_id),
            "buy_now_cost": c.buy_now_cost,
            "wait_cost": c.wait_cost,
            "isk_saved_by_waiting": c.isk_saved_by_waiting,
            "units_delayed": c.units_delayed,
            "preferred": c.preferred,
            "short_input_ids": list(c.short_input_ids),
        }
        for c in plan.chaining
    ]
    next_window = None
    if plan.next_window is not None:
        nw = plan.next_window
        next_window = {
            "jobs_used": nw.jobs_used,
            "buy": {str(k): v for k, v in nw.buy.items()},
            "recipes": [
                {
                    "recipe_key": a.recipe_key,
                    "product_type_id": a.product_type_id,
                    "type_name": names.get(a.product_type_id),
                    "recipe_kind": _recipe_kind(a.recipe_key),
                    "jobs": a.jobs,
                    "runs": a.runs,
                    "runs_per_job": a.runs_per_job,
                    "formulas_to_buy": a.formulas_to_buy,
                }
                for a in nw.recipes
            ],
        }
    window_anchor = cfg.reaction_window_next
    window_effective = effective_window_iso(
        window_anchor, float(cfg.reaction_window_interval_days),
    )
    return {
        "slots_used": plan.jobs_used,
        "slots_available": plan.slots,
        "total_slots": state.total_slots,
        "busy_slots": state.busy_slots,
        "window_anchor": window_anchor,
        "window_next": window_effective,
        "w1_cost": plan.w1_cost,
        "w2_preview_cost": plan.w2_preview_cost,
        "slot_shadow_price": plan.slot_shadow_price,
        "formula_shadow_prices": dict(plan.formula_shadow_prices),
        "formulas_to_buy_count": plan.formulas_to_buy_count,
        "formulas_to_buy_isk": plan.formulas_to_buy_isk,
        "chaining": chaining,
        "warnings": list(plan.warnings),
        "recipes": by_recipe,
        "buy": {str(k): v for k, v in plan.buy.items()},
        "deferred": {str(k): v for k, v in plan.deferred.items()},
        "next_window": next_window,
        "component_slot_days": component_slot_days,
        "cycle_days": cfg.reaction_cycle_days,
        "w2_demand": dict(w2_demand) if w2_demand is not None else None,
        "buffer": buffer_rows,
    }


# Solutions by full input content: plan_production and plan_asset_optimized
# pose the same problem in separate plan contexts, and so does a refresh that
# changed nothing. ``solve`` is a pure function of (layer, window), so an entry
# is never stale and holds nothing a tenant with the same input would not
# compute itself: no TTL, no invalidation (docs/claude/caching.md).
_SOLUTION_CACHE_MAX = 8
_solution_cache: dict[tuple, ReactionPlan] = {}
_solution_lock = threading.Lock()  # guards the two dicts only, never held while solving
_solution_key_locks: dict[tuple, threading.Lock] = {}  # same-input callers share one solve


def clear_solution_cache() -> None:
    with _solution_lock:
        _solution_cache.clear()


def _frozen(value: Any) -> Any:
    """Hashable copy of the content. Dataclasses are read field by field, so a
    field added later is part of the key without a change here."""
    if is_dataclass(value):
        return tuple(_frozen(getattr(value, f.name)) for f in fields(value))
    if isinstance(value, Mapping):
        return tuple(sorted((k, _frozen(v)) for k, v in value.items()))
    if isinstance(value, (list, tuple)):
        return tuple(_frozen(v) for v in value)
    return value


def _solve_shared(layer: ReactionLayer, window: ReactionWindow) -> ReactionPlan:
    """``solve``, or a copy of its earlier result for the same content. A
    failed or time-limited result is not kept: the next plan tries again."""
    key = (_frozen(layer), _frozen(window))
    with _solution_lock:
        key_lock = _solution_key_locks.setdefault(key, threading.Lock())
    try:
        with key_lock:
            with _solution_lock:
                plan = _solution_cache.get(key)
            if plan is None:
                plan = solve(layer, window)
                if plan.solve_ok and not any("time limit" in w for w in plan.warnings):
                    with _solution_lock:
                        _solution_cache[key] = plan
                        while len(_solution_cache) > _SOLUTION_CACHE_MAX:
                            del _solution_cache[next(iter(_solution_cache))]
            return copy.deepcopy(plan)
    finally:
        with _solution_lock:
            if _solution_key_locks.get(key) is key_lock:
                del _solution_key_locks[key]


def solve_cached(
    ctx: Any,
    cfg: ProductionConfig,
    demand: Mapping[int, float],
    cost_memo: Mapping[int, Optional[float]],
    *,
    chain_choice: Optional[Mapping[int, str]] = None,
    cycle_demand: Optional[Mapping[int, float]] = None,
    buffer: Optional[Mapping[int, float]] = None,
    value_per_unit: Optional[Mapping[int, float]] = None,
) -> tuple[ReactionLayer, ReactionWindow, WindowState, ReactionPlan]:
    """Solve once per plan context; reuse when demand fingerprint matches.

    ``ctx`` is a ``_PlanContext`` (duck-typed): needs ``home``, ``jita``,
    ``cost_indices``, ``adjusted_prices``, ``manual_stock``,
    ``manual_overrides``, and optional ``_reaction_solve_cache``.
    ``cycle_demand`` is W2's base demand (D16); None = ``demand``.
    ``buffer`` is the overbuild-buffer share of ``demand`` (D9 revised).
    ``value_per_unit`` is the end-product value per unit of a reaction
    product (``ReactionWindow.buy_premium``).
    """
    def _key(values: Optional[Mapping[int, float]]):
        if values is None:
            return None
        return tuple(sorted((int(k), round(float(v), 6)) for k, v in values.items() if v > _EPS))

    demand_key = (
        _key(demand),
        tuple(sorted((int(k), str(v)) for k, v in (chain_choice or {}).items())),
        _key(cycle_demand),
        _key(buffer),
        _key(value_per_unit),
    )
    cache = getattr(ctx, "_reaction_solve_cache", None)
    if cache is not None and cache[0] == demand_key:
        return cache[1]

    from .engine import production_excluded_hangar, production_excluded_location_ids, shared_production_owner_ids
    char_ids, corp_ids = shared_production_owner_ids("blueprints")
    # W2 may need products W1 does not (D16): recipes for both.
    layer_demand = dict(demand)
    for tid, qty in (cycle_demand or {}).items():
        layer_demand[tid] = max(layer_demand.get(tid, 0.0), float(qty))
    layer = build_layer(
        cfg, layer_demand,
        home=ctx.home, jita=ctx.jita,
        cost_indices=ctx.cost_indices,
        adjusted_prices=ctx.adjusted_prices,
        cost_memo=cost_memo,
        owner_character_ids=char_ids,
        owner_corporation_ids=corp_ids,
        exclude_location_ids=production_excluded_location_ids(cfg),
        exclude_hangar=production_excluded_hangar(),
    )
    window, state = build_window(
        cfg, demand, layer,
        home=ctx.home, jita=ctx.jita,
        cost_memo=cost_memo,
        manual_overrides=ctx.manual_overrides,
        manual_stock=ctx.manual_stock,
        chain_choice=chain_choice,
        cycle_demand=cycle_demand,
        buffer=buffer,
        value_per_unit=value_per_unit,
    )
    plan = _solve_shared(layer, window) if layer.recipes else ReactionPlan(
        recipes=(), buy={}, total_cost=0.0, slot_shadow_price=0.0,
        formula_shadow_prices={}, warnings=(), slots=window.slots,
        w1_cost=0.0, w2_preview_cost=0.0,
    )
    result = (layer, window, state, plan)
    ctx._reaction_solve_cache = (demand_key, result)
    return result
