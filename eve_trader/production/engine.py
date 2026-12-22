"""Core Production calculation: for every stock target, decide whether missing
units should be bought or built, and (recursively, since a built item's own
materials go through the same buy-vs-build decision) produce a flat buy list
and a build/job list.

ME/TE stacks in two independently-stacking layers (see constants.py):
1. The blueprint/BPC's own research level:
   - Tech I: prefers your actual owned BPO's real ME/TE (storage.
     get_owned_bpo_best_me_te via _owned_bpo_mods, best across every owned
     Original of that blueprint_id - a BPC's ME/TE doesn't count, see
     _owned_bpo_mods) when you own that BPO; falls back to a flat "perfect"
     BPO research (ME10/TE20, constants.ACTIVITY_MODS) baseline otherwise -
     a deliberate simplification, used only when you don't actually own the
     blueprint (or haven't ESI-synced it).
   - Reaction: flat base (constants.ACTIVITY_MODS), no research at all - a
     real EVE mechanic (reactions have no BPO research), not a simplification,
     so owned-BPO data is never consulted for Reaction even if present.
   - Tech II: the resulting BPC's ME/TE depends on which decryptor it was
     invented with (see production/invention.py) - resolved per item, either
     from a manual override (storage.selected_decryptors) or by picking
     whichever decryptor minimizes *net* cost per build run (invention cost
     amortized over runs, minus the ME material savings that run gives you).
     Falls back to the flat Tech II ACTIVITY_MODS entry if no invention
     recipe is found.
2. Your structure + installed rig (constants.STRUCTURE_TYPES / RIG_TIERS) -
   applied on top of #1, since EVE always stacks these multiplicatively
   regardless of blueprint/BPC research level. Which structure/rig setting
   applies is itself split by build profile (see _structure_profile), same
   split as job_cost_rate below but one step finer-grained: reactions use
   ProductionConfig.reaction_structure_type/reaction_rig_tier (typically a
   Refinery), the item groups covered by the two capital/advanced-component
   ME rigs (constants.COMPONENT_GROUP_IDS) use component_structure_type/
   component_rig_tier, Titan/Supercarrier hulls (constants.SHIP_SIZE_
   GROUP_IDS["Super Capital Ship"] - confirmed with the user 2026-09-16:
   these need a genuinely bigger structure than the rest of "Capital Ship",
   a real EVE build-location restriction, not just a display grouping) use
   supercapital_structure_type/supercapital_rig_tier, everything else uses
   manufacturing_structure_type/manufacturing_rig_tier - you may well run
   four different structures.
   Rig bonuses additionally scale with the security status of the system the
   structure sits in (real EVE mechanic, confirmed via rig dogma attributes),
   but Engineering Complex and Refinery/reactor rigs use two *different*
   tables: Engineering Complex is 1x highsec, 1.9x lowsec, 2.1x null-sec/
   wormhole; Refinery/reactor has no highsec case at all (reactor rigs are
   hard-banned from highsec, since reactions themselves can't run there),
   1x lowsec, 1.1x null-sec/wormhole - see constants.rig_security_multiplier's
   is_reaction flag / _security_multiplier_for), read from the local SDE
   cache (static per-system data, not an ESI call). Reactor Time Efficiency
   rigs are a real EVE item (e.g. "Standup M-Set Composite Reactor Time
   Efficiency I/II", confirmed via dogma attributes - not the "no reactor TE
   rig exists" assumption an earlier version of this module made), so a
   reaction's rig te_bonus applies exactly like every other activity's, on
   top of the refinery's own te_multiplier (Tatara -25%, Athanor has no
   reaction-duration bonus of its own at all - confirmed against
   wiki.eveuniversity.org's Refinery page, re-checked 2026-08-18 after an
   earlier, wrong -3% Athanor figure was found here with no matching real
   EVE attribute).
   Likewise a refinery's "yield" stat (Athanor 2%, Tatara 4%) is a
   *reprocessing* bonus, confirmed not to apply to reactions - refineries
   get no ME bonus of their own beyond whatever reactor ME rig is fitted.

Once the material_multiplier from the two layers above is known, every actual
material-quantity computation (_unit_cost, _base_runs, _expand_all,
plan_asset_optimized, logistics_status) must go through _material_qty rather
than a plain `base_qty * material_mult * runs`: real EVE rounds a job's
material requirement UP once for the whole batch of runs, and never reduces
it below `runs` itself (confirmed via wiki.eveuniversity.org's Blueprint
research page) - a material with base_qty=1 (common in blueprints) is never
ME-reduced at all, no matter how large the % reduction, since 1 unit/run is
already the floor.

job_cost_rate (facility tax) is priced off a *live* system cost index, split by
*what's being built* - not by Tech I/II/Reaction: reactions and the item
groups covered by the two capital/advanced-component ME rigs
(constants.COMPONENT_GROUP_IDS) use ProductionConfig.component_system_id,
everything else uses manufacturing_system_id (see _job_cost_rate) - one
system per build category rather than one global system. Note this system
split is 2-way (component vs. manufacturing), one level coarser than the 3-way
structure/rig split above, since reactions and rig-covered components are
commonly hosted in the same low-cost-index system even when built in
different structures. Falls back to the flat ACTIVITY_MODS job_cost_rate if
the relevant system isn't configured or ESI can't be reached - note a
system's cost index is a real EVE mechanic that only affects job installation
*cost*, never ME/TE (which is purely blueprint/BPC research + structure/rig,
per the layers above). job_cost_rate itself is a unitless rate - the actual
job_cost ISK amount is job_cost_rate x EIV (Estimated Item Value), *not* a
percentage markup on the real material cost. Confirmed real EVE formula
(wiki.eveuniversity.org/Manufacturing): `job_cost_rate = system_index x
structure_cost_bonus + facility_tax_rate + SCC_SURCHARGE_RATE` - the tax/
surcharge terms are additive, not folded into the index multiplication (see
_job_cost_rate).
EIV sums each material's *base* (ME 0, unreduced) quantity times its
ESI-published adjusted_price (a CCP-regulated valuation, decoupled from real
market prices) - see _unit_cost. This mirrors the real (community
reverse-engineered, since CCP never published it) job-fee formula; using the
ME-reduced quantity/real market price for the fee itself, as an earlier
version of this module did, would both use the wrong quantity basis and the
wrong price basis.

Other known simplifications:
- Tech I vs. Tech II is classified by whether a real invention recipe exists
  for the blueprint, not by metaLevel (see classify_activity's docstring for
  why metaLevel alone is unreliable).
- Current stock is manual entry (storage.manual_stock) plus ESI-derived assets/
  incoming industry jobs, corp-wide unless ProductionConfig.home_location_id is
  set (see _current_stock). _expand nets this against demand at *every* level
  of the bill of materials (not just the top-level stock target), each level
  sized up by ProductionConfig.component_overbuild first so intermediate
  components keep a buffer instead of being built down to exactly zero - a
  shared stock_used ledger (threaded through the whole plan_production call)
  keeps the same physical stock from being counted against two different
  branches that both need it. plan_asset_optimized (a separate, second
  Bauliste) does something related but stricter: it also figures out, per
  job, how many of its runs are startable *right now* vs. still blocked on an
  upstream material shortfall - not just the net quantity still needed.
- Recursion is capped at MAX_DEPTH to guard against unexpected SDE cycles.

market_status() is a separate, simpler read: personal stock vs. backup target,
plus home/Jita *market-listed* stock (open sell order volume, not owned
inventory) vs. their own targets - same three targets/sources _total_missing()
uses to size Buy/Build demand, just presented as three independent rows
instead of summed into one number.
"""
from __future__ import annotations

import contextvars
import functools
import heapq
import logging
import math
import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from typing import TYPE_CHECKING, Callable, Iterable, Optional

from .. import hubs, storage, tenant_eligibility
from ..actions import _emit_progress
from ..config import TRADING_CONFIG
from ..refining.config import REFINING_CONFIG, RefiningConfig
from ..refining.engine import apply_reprocessing_yield, scrapmetal_yield
from . import dynamic_targets, facility_tax, invention, pricing, reaction_capacity
from . import jita_price_cache
from .jita_price_cache import JITA_REGION_ID
from .config import PRODUCTION_CONFIG, ProductionConfig
from .constants import (
    ACTIVITY_MANUFACTURING, ACTIVITY_MODS, ACTIVITY_REACTION, ADVANCED_COMPONENT_GROUP_IDS, ANCIENT_RELIC_CATEGORY_ID,
    ADVANCED_INDUSTRY_TIME_BONUS_PCT, CAPITAL_COMPONENT_GROUP_IDS, CHARGE_CATEGORY_ID, COMPONENT_GROUP_IDS,
    DEADSPACE_META_GROUP_ID, DECRYPTORS, DRONE_CATEGORY_ID, FACTION_META_GROUP_ID, FIGHTER_CATEGORY_ID,
    INDUSTRY_TIME_BONUS_PCT, MODULE_CATEGORY_ID, OFFICER_META_GROUP_ID, REACTIONS_TIME_BONUS_PCT,
    SCC_SURCHARGE_RATE, SHIP_CATEGORY_ID, SHIP_SIZE_GROUP_IDS, SPECIALIST_TIME_SKILLS,
    SPECIAL_EDITION_SHIPS_MARKET_GROUP_ID, STORYLINE_META_GROUP_ID, SUBSYSTEM_GROUP_IDS,
    rig_security_multiplier, structure_rig_multiplier, tier_security_multiplier,
)
from . import rig_sheet
from .facility_names import SPLIT_BY_TECH_CATEGORIES, rig_tiers_from_name
from .jobs import character_slot_overview
from .models import (
    AlchemyComparison, AssetPlanBlocker, AssetPlanJob, BuildJobEntry, BuyListEntry, DistributionRow, InventionNeedRow,
    InventionResult, InventoryRow, LogisticsRow, MarketRestockRow, MarketStatusRow, PullFromStop, SpecialOrderLineItem, StockOverlapWarningRow,
    T1BpcInventionNeedRow,
)

if TYPE_CHECKING:  # the client is imported lazily where it is built
    from ..goonmetrics_client import GoonmetricsClient

log = logging.getLogger("eve_trader.production.engine")

MAX_DEPTH = 10

CostIndices = dict[str, "dict[str, float] | float | tuple[int, int]"]
# {"component"|"manufacturing": {"manufacturing"|"reaction": rate}} - plus,
# per job_category actually configured with a resolved-system structure in
# Logistik (GitHub issue #12), a "category:<name>" entry of the same shape;
# plus, per job_category with its own per-category cost-index override
# (confirmed with the user 2026-09-16), an "override:<name>" entry - this
# one a bare float, not a nested dict, since a manual override is a single
# rate, not split by manufacturing/reaction the way a live system lookup
# is - see _job_cost_rate/_PlanContext.
#
# Plus, per Reaction product that actually has an "Unrefined X" alchemy
# formula (only when ProductionConfig.alchemy_reactions_enabled), an
# "alchemy:<type_id>" entry holding find_alchemy_alternative's own return
# tuple - same "_PlanContext resolves it once, every cheap caller passing
# {} correctly sees none" reasoning as the two namespaces below, and it
# keeps find_alchemy_alternative's storage.search_sde_types lookup out of
# _unit_cost's recursive hot path.
#
# Also carries a completely unrelated concern piggybacked onto the same
# dict (confirmed with the user 2026-09-16): a "me_te_override:<type_id>"
# entry, a (material_efficiency, time_efficiency) int tuple, one per
# manually-registered row in manual_blueprint_me_te_overrides - see
# _manual_me_te_override/_PlanContext. This isn't a cost index at all, but
# reuses this same dict (rather than threading a whole new parameter
# through every _activity_mods call site) for the exact same reason
# "category:"/"override:" do: _PlanContext already loads it once and passes
# this one object everywhere cost actually gets computed, and every *cheap*
# call site (passing plain {} or a flat dict, no _PlanContext involved)
# correctly sees no override at all - same "stays as cheap and storage-
# independent as before" guarantee _job_cost_rate's own category lookup
# already relies on.


def _material_qty(base_qty: float, material_mult: float, runs: float) -> float:
    """Real EVE material-quantity rounding (wiki.eveuniversity.org Blueprint
    research page): a job's material requirement is rounded UP once for the
    whole batch of `runs`, and can never drop below `runs` itself - ME never
    reduces a material below 1 unit/run, no matter how large the reduction.
    Every other computation in this module that previously did a plain
    `base_qty * material_mult * runs` must go through this instead, or a
    base_qty=1 material (common in blueprints) gets silently under-counted by
    its full ME reduction instead of being floored at `runs`."""
    return max(runs, math.ceil(round(base_qty * material_mult * runs, 2)))


def _unit_material_qty(base_qty: float, material_mult: float) -> float:
    """Per-run material quantity for the *cost estimate* (buy-vs-build unit
    cost): the ME-reduced quantity floored at 1 unit, without the per-run
    ceil `_material_qty` applies. A real job rounds up once for the whole
    batch of runs, so a one-run ceil here overstates the per-unit cost of
    every batch larger than one run (a 0.9 -> 1 unit rounding is up to ~10 %
    per run). Job planning and demand expansion keep using `_material_qty`
    with the real run count."""
    return max(1.0, base_qty * material_mult)


def _invention_cost_per_unit(type_id: int, product_qty: float,
                             chosen: Optional[InventionResult]) -> Optional[float]:
    """Amortized invention cost per produced unit, or None when there is none
    to add. The invented BPC is consumed by the job, so its replacement cost
    belongs in the decision cost even when a copy is already owned. A bought
    BPC (manual copy cost per run) already carries its own price, so it is not
    counted twice. `chosen.expected_cost_per_run` is None when an invention
    input is unpriced - nothing is guessed then."""
    if chosen is None or chosen.expected_cost_per_run is None:
        return None
    if _manual_bpc_cost_per_run(type_id) is not None:
        return None
    if not product_qty:
        return None
    return chosen.expected_cost_per_run / product_qty


def _t2_invention_per_unit(type_id: int, t2_memo: dict) -> Optional[float]:
    """The invention slice of `type_id`'s build cost per unit, read off the
    `_tech_ii_mods` memo `_unit_cost` filled. None for anything without an
    invention step (or whose invention inputs are unpriced), so callers can
    show "-" instead of a 0."""
    entry = t2_memo.get(type_id)
    if entry is None or len(entry) < 4:
        return None
    bp = storage.get_blueprint_for_product(type_id)
    if bp is None:
        return None
    return _invention_cost_per_unit(type_id, bp[2], entry[3])


def classify_activity(type_id: int) -> tuple[str, Optional[tuple[int, int, float]]]:
    """Returns (activity_label, blueprint_info). blueprint_info is
    (blueprint_type_id, activity_id, product_qty_per_run), or None if `type_id`
    has no known Manufacturing/Reaction formula (must be bought).

    "Tech II" (meaning: decryptor-invented, routed through _tech_ii_mods) is
    decided *solely* by whether a real invention recipe exists for the
    blueprint (storage.find_invention_recipe_candidates_by_product_type_id) -
    not by metaLevel. This used to be "metaLevel>=2 OR has an invention
    recipe" to catch Tech III hulls/subsystems, whose metaLevel doesn't
    reliably track "genuinely invented" (confirmed against real SDE data: a
    Loki hull is metaLevel 5, but its "Loki Core - Augmented Nuclear Reactor"
    subsystem is metaLevel 1, even though it's genuinely invented via a real
    T1-equivalent blueprint) - but that metaLevel>=2 fallback turned out to
    be both unnecessary (find_invention_recipe_candidates_by_product_type_id
    already correctly catches the Loki Core case directly, no metaLevel
    needed) and actively wrong elsewhere: confirmed live (2026-07-16) that
    metaLevel>=2 also covers every Faction/Pirate ship (Machariel, Nestor:
    metaLevel 8), Officer/Deadspace module, and faction booster/drug - none
    of which are actually decryptor-invented
    (find_invention_recipe_candidates_by_product_type_id correctly returns
    an empty tuple for all of them; they're built from their own real,
    directly-researchable blueprint, same as a Tech I item, just not
    obtainable from an NPC seller). The metaLevel branch alone misclassified
    854 of 4208 scanned manufacturable items as "Tech II" in a live scan -
    each one then got priced off the flat Tech II ACTIVITY_MODS ME/TE
    baseline (and shown as "Tech II" in the Bauliste/Build Candidates UI)
    instead of the correct Tech I-style baseline (owned BPO ME/TE if you
    have it, else the flat "perfect BPO" assumption). Tech III uses the
    exact same activity_id=8 Invention this tool already models for Tech II
    (CCP removed the old relic-based "Reverse Engineering" mechanic years
    ago - confirmed empirically, the current SDE has zero rows for
    activity_id 7) for probability/runs/materials - but its *input* is a
    Sleeper relic (Intact/Malfunctioning/Wrecked, one of 3 grades), never a
    real T1 blueprint, which DOES need its own separate handling elsewhere
    (buy-list/logistics routing, cost pricing, grade optimization - see
    production/constants.py's ANCIENT_RELIC_CATEGORY_ID and production/
    invention.py's best_recipe_and_decryptor).

    Non-invented items get a second check against the SDE's real metaGroupID
    (storage.get_sde_type, populated from Fuzzwork's invMetaTypes.csv - see
    production/sde.py): "Faction" (confirmed with the user, 2026-07-16 -
    "Faction items are de facto T1 items, but add a separate category for
    them"), extended 2026-07-17 to "Storyline" and
    "Officer" the same way (both confirmed to have real, blueprint-backed,
    market-priceable products in this app's own cached SDE - not just SDE
    rows that happen to exist but are never reachable here) and "Deadspace"
    for completeness (currently unreachable - zero blueprint-backed
    Deadspace products exist in the SDE, deadspace modules are drop-only -
    but costs nothing to check for a future SDE that might add one). Falls
    back to plain "Tech I" if metaGroupID matches none of these. This is a
    *label* distinction for the user's own tracking/filtering, not a purely
    cosmetic one: all four of these blueprint types are fixed at ME0/TE0 and
    can never be researched or changed at all (Faction confirmed with the
    user 2026-07-16; Storyline/Officer share the same non-researchable
    treatment by the same reasoning - see constants.ACTIVITY_MODS) - unlike a
    genuine Tech I BPO, which CAN be researched up to ME10/TE20 - so none of
    them get Tech I's "assumes perfect research, or your real owned BPO's
    ME/TE if better" treatment (see _activity_mods)."""
    bp = storage.get_blueprint_for_product(type_id)
    if bp is None:
        return "Input", None
    blueprint_id, activity_id, _ = bp
    if activity_id == ACTIVITY_REACTION:
        return "Reaction", bp
    if storage.find_invention_recipe_candidates_by_product_type_id(blueprint_id):
        return "Tech II", bp
    sde_type = storage.get_sde_type(type_id)
    meta_group_id = sde_type[7] if sde_type else None
    meta_group_labels = {
        FACTION_META_GROUP_ID: "Faction",
        STORYLINE_META_GROUP_ID: "Storyline",
        OFFICER_META_GROUP_ID: "Officer",
        DEADSPACE_META_GROUP_ID: "Deadspace",
    }
    return meta_group_labels.get(meta_group_id, "Tech I"), bp


def _sde_type_name(type_id: int) -> str:
    """SDE type_name for `type_id`, or the raw id if the cache has no row -
    same fallback every other display path in this file already uses."""
    sde_type = storage.get_sde_type(type_id)
    return sde_type[2] if sde_type else str(type_id)


def find_alchemy_alternative(product_type_id: int) -> Optional[tuple[tuple[int, int, float], int, list[tuple[int, float]]]]:
    """Returns (alchemy_blueprint_tuple, unrefined_type_id, reprocess_materials)
    if `product_type_id` is produced by a Reaction AND a matching
    "Unrefined <name>" alchemy formula also exists in the SDE, else None.
    `alchemy_blueprint_tuple` is (blueprint_type_id, activity_id, quantity),
    same shape as storage.get_blueprint_for_product's own return - this is
    the reverse-lookup call already used everywhere else in this file for
    recipe discovery (classify_activity etc.), just applied to the
    "Unrefined X" intermediate's own product_type_id instead of the real
    target's.

    Detection is name-based ("Unrefined " + the real target's SDE type
    name, exact match via storage.unrefined_type_ids) - this matches every
    currently known alchemy pair (Caesarium Cadmide, Dysporite, Vanadium
    Hafnite, Neo Mercurite, Crystallite Alloy, Ferrofluid) with no
    heuristics or hardcoded item lists. Returns None (not an error) for
    any product with no such intermediate, or where the intermediate
    exists but has no registered reaction formula or no reprocessing
    materials (storage.get_type_materials empty) - all "no alchemy path",
    not error conditions.
    """
    normal = storage.get_blueprint_for_product(product_type_id)
    if normal is None or normal[1] != ACTIVITY_REACTION:
        return None
    product_name = _sde_type_name(product_type_id)
    if not product_name or product_name == str(product_type_id):
        return None
    unrefined_name = f"Unrefined {product_name}"
    unrefined_type_id = storage.unrefined_type_ids().get(unrefined_name.strip().lower())
    if unrefined_type_id is None:
        return None
    alchemy_recipe = storage.get_blueprint_for_product(unrefined_type_id)
    if alchemy_recipe is None:
        return None
    reprocess_materials = storage.get_type_materials(unrefined_type_id)
    if not reprocess_materials:
        return None
    return alchemy_recipe, unrefined_type_id, reprocess_materials


def _current_material_prices(cfg: ProductionConfig, type_ids: list[int],
                              home: Optional[dict] = None, jita: Optional[dict] = None) -> dict:
    """Home-first, Jita-fallback current quotes for `type_ids` (only quotes
    with a real sell > 0). Used by compare_alchemy_profitability to value
    recipe outputs / reprocess yields - input costing goes through
    pricing.buy_price instead (landed home-vs-Jita), same as _unit_cost."""
    unique = list(dict.fromkeys(type_ids))
    if home is None:
        home = pricing.home_prices(cfg, unique)
    if jita is None:
        jita = pricing.jita_prices(unique)
    out = {}
    for tid in unique:
        home_quote = home.get(tid)
        if home_quote is not None and home_quote.sell > 0:
            out[tid] = home_quote
            continue
        jita_quote = pricing.reference_quote(jita.get(tid))
        if jita_quote is not None and jita_quote.sell > 0:
            out[tid] = jita_quote
    return out


def _reaction_run_cost_and_time(recipe: tuple[int, int, float], product_type_id: int,
                                 cfg: ProductionConfig, home: dict, jita: dict,
                                 cost_indices: CostIndices, adjusted_prices: dict[int, float]
                                 ) -> tuple[Optional[float], float, float]:
    """Per-run ISK cost, output quantity, and hours for one Reaction recipe.

    Reuses this file's existing `_activity_mods` (structure/rig ME/TE +
    `_job_cost_rate` facility-tax/SCC math), `_material_qty` (EVE batch
    rounding), `storage.get_blueprint_materials`, and
    `storage.get_blueprint_time` - the same machinery `_unit_cost` /
    `_build_build_list` already use. Deliberately omits any amortized BPC
    purchase cost: Reaction Formula BPCs are a one-time, unlimited-run
    purchase. Returns `(None, qty, hours)` if any input is unpriced so the
    caller can leave that path's ISK/hour as None rather than guessing.
    """
    blueprint_id, activity_id, product_qty = recipe
    material_mult, time_mult, job_cost_rate = _activity_mods(
        "Reaction", product_type_id, cfg, cost_indices, blueprint_id)
    materials = storage.get_blueprint_materials(blueprint_id, activity_id)
    material_cost = 0.0
    eiv = 0.0
    for material_id, base_qty in materials:
        qty = _unit_material_qty(base_qty, material_mult)
        volume = _haul_volume(material_id, cfg)
        unit = pricing.buy_price(material_id, home, jita, volume, cfg)
        if unit is None:
            base_time = storage.get_blueprint_time(blueprint_id, activity_id) or 0
            return None, product_qty, (base_time * time_mult) / 3600.0
        material_cost += qty * unit
        eiv += base_qty * adjusted_prices.get(material_id, 0.0)
    job_cost = eiv * job_cost_rate
    base_time = storage.get_blueprint_time(blueprint_id, activity_id) or 0
    hours = (base_time * time_mult) / 3600.0
    return material_cost + job_cost, product_qty, hours


def compare_alchemy_profitability(product_type_id: int, cfg: ProductionConfig = PRODUCTION_CONFIG,
                                   home: Optional[dict] = None, jita: Optional[dict] = None,
                                   cost_indices: Optional[CostIndices] = None,
                                   adjusted_prices: Optional[dict[int, float]] = None,
                                   refining_cfg: RefiningConfig = REFINING_CONFIG
                                   ) -> Optional[AlchemyComparison]:
    """Live normal-vs-alchemy ISK/hour comparison for one Reaction product.
    Returns None if alchemy_reactions_enabled is False (feature-flag gate -
    see ProductionConfig), or if find_alchemy_alternative finds no pair.
    Never used to pick a recipe for real build/buy math - purely for
    display (see AlchemyComparison's own docstring). Output value (normal
    product and alchemy reprocess yields) is net of cfg.market_fees, same
    factor margin_home / discover_build_candidates' potential_daily_profit
    already apply - a raw .sell figure would sit ~5% too high next to
    those columns on the same Build Candidates row.

    Optional `home`/`jita`/`cost_indices`/`adjusted_prices` let a batch
    caller (discover_build_candidates) reuse one already-fetched price
    context instead of re-hitting ESI per Reaction row; omitted kwargs are
    fetched here for the single-item do_compare_alchemy path.
    """
    if not cfg.alchemy_reactions_enabled:
        return None
    normal = storage.get_blueprint_for_product(product_type_id)
    if normal is None:
        return None
    alt = find_alchemy_alternative(product_type_id)
    if alt is None:
        return None
    alchemy_recipe, unrefined_type_id, reprocess_materials = alt

    needed_ids = [product_type_id, unrefined_type_id]
    needed_ids.extend(tid for tid, _ in storage.get_blueprint_materials(normal[0], normal[1]))
    needed_ids.extend(tid for tid, _ in storage.get_blueprint_materials(alchemy_recipe[0], alchemy_recipe[1]))
    needed_ids.extend(tid for tid, _ in reprocess_materials)

    if home is None:
        home = pricing.home_prices(cfg, needed_ids)
    if jita is None:
        jita = pricing.jita_prices(needed_ids)
    if cost_indices is None:
        cost_indices = {}
        try:
            from ..esi_client import ESIClient
            esi_client = ESIClient()
            cost_indices = {
                "component": pricing.system_cost_indices_for(esi_client, cfg.component_system_id),
                "manufacturing": pricing.system_cost_indices_for(esi_client, cfg.manufacturing_system_id),
            }
        except Exception:  # noqa: BLE001 - same best-effort fallback _PlanContext uses
            cost_indices = {}
    if adjusted_prices is None:
        try:
            from ..esi_client import ESIClient
            adjusted_prices = ESIClient().get_adjusted_prices()
        except Exception:  # noqa: BLE001 - job_cost falls back to 0, not a guess
            adjusted_prices = {}

    fee_keep = 1 - cfg.market_fees
    normal_cost, normal_output_qty, normal_hours = _reaction_run_cost_and_time(
        normal, product_type_id, cfg, home, jita, cost_indices, adjusted_prices)
    output_prices = _current_material_prices(cfg, [product_type_id], home=home, jita=jita)
    normal_output_price = output_prices.get(product_type_id)
    normal_isk_per_hour = (
        (normal_output_qty * normal_output_price.sell * fee_keep - normal_cost) / normal_hours
        if normal_output_price is not None and normal_cost is not None and normal_hours else None
    )

    alchemy_cost, alchemy_output_qty, alchemy_hours = _reaction_run_cost_and_time(
        alchemy_recipe, unrefined_type_id, cfg, home, jita, cost_indices, adjusted_prices)
    yield_pct = scrapmetal_yield(refining_cfg)
    # Scrapmetal Processing only - structure/rig/security/implant have no
    # effect on this reprocessing step (real EVE mechanic, see
    # refining.engine.scrapmetal_yield). Quantity is the alchemy recipe's
    # own output per run (SDE product qty), not a hardcoded 1 - every
    # currently known pair happens to produce 1 Unrefined, but a later
    # formula with a different yield must still reprocess the full batch.
    reprocess_qty = int(alchemy_output_qty)
    reprocessed = (
        apply_reprocessing_yield(unrefined_type_id, reprocess_qty, yield_pct)
        if reprocess_qty > 0 else {}
    )
    material_prices = _current_material_prices(cfg, list(reprocessed.keys()), home=home, jita=jita)
    have_all_prices = bool(reprocessed) and all(tid in material_prices for tid in reprocessed)
    alchemy_value = (
        sum(qty * material_prices[tid].sell * fee_keep for tid, qty in reprocessed.items())
        if have_all_prices else None
    )
    alchemy_isk_per_hour = (
        (alchemy_value - alchemy_cost) / alchemy_hours
        if alchemy_value is not None and alchemy_cost is not None and alchemy_hours else None
    )

    return AlchemyComparison(
        product_type_id=product_type_id,
        product_type_name=_sde_type_name(product_type_id),
        normal_isk_per_hour=normal_isk_per_hour,
        alchemy_isk_per_hour=alchemy_isk_per_hour,
        alchemy_unrefined_type_id=unrefined_type_id,
        alchemy_unrefined_type_name=_sde_type_name(unrefined_type_id),
        scrapmetal_yield_pct=yield_pct,
    )


def _is_component(type_id: int) -> bool:
    """True if `type_id` is in one of the item groups covered by the two
    capital/advanced-component ME rigs (constants.COMPONENT_GROUP_IDS)."""
    sde_type = storage.get_sde_type(type_id)
    group_id = sde_type[1] if sde_type else None
    return group_id in COMPONENT_GROUP_IDS


def _is_supercapital(type_id: int) -> bool:
    """True if `type_id` is a Titan or Supercarrier hull (constants.
    SHIP_SIZE_GROUP_IDS["Super Capital Ship"]) - confirmed with the user
    2026-09-16: these need a genuinely bigger structure than the rest of
    the "Capital Ship" bucket (Rorqual/Carrier/Dreadnought/FAX/Lancer
    Dreadnought), a real EVE build-location restriction - not built at a
    regular capital-ship structure at all, only a dedicated supercapital-
    capable one. See _structure_profile."""
    sde_type = storage.get_sde_type(type_id)
    group_id = sde_type[1] if sde_type else None
    return group_id in SHIP_SIZE_GROUP_IDS["Super Capital Ship"]


def job_category(type_id: int) -> Optional[str]:
    """Which of the "where do I start this job" buckets `type_id` belongs to
    - Reactions / Advanced Components / Capital Components / Equipment /
    Drones & Fighters / Ammunition / Small|Medium|Large Ships / Capital Ship - purely a
    Bauliste display grouping (see constants.py's "job category" section);
    doesn't feed ME/TE/job-cost, which stays the existing 3-way reaction/
    component/manufacturing split (_structure_profile). None for anything
    that doesn't have a blueprint (nothing to "start") or doesn't fall into
    any of the buckets (e.g. Blueprints themselves, Skillbooks, PI output)."""
    activity, bp = classify_activity(type_id)
    if activity == "Reaction":
        return "Reactions"
    if bp is None:
        return None
    sde_type = storage.get_sde_type(type_id)
    group_id = sde_type[1] if sde_type else None
    if group_id in CAPITAL_COMPONENT_GROUP_IDS:
        return "Capital Components"
    if group_id in ADVANCED_COMPONENT_GROUP_IDS:
        return "Advanced Components"
    if group_id in SUBSYSTEM_GROUP_IDS:
        return "Medium Ships"
    for size, group_ids in SHIP_SIZE_GROUP_IDS.items():
        if group_id in group_ids:
            return size
    category_id = storage.get_type_category(type_id)
    if category_id in (DRONE_CATEGORY_ID, FIGHTER_CATEGORY_ID):
        return "Drones & Fighters"
    if category_id == CHARGE_CATEGORY_ID:
        return "Ammunition"
    if category_id == MODULE_CATEGORY_ID:
        return "Equipment"
    return None


def _structure_profile(activity: str, type_id: int) -> str:
    """Which structure/rig setting applies: reactions use the reaction profile
    (typically a Refinery), rig-covered component groups use the component
    profile (an Engineering Complex with the component ME rigs), Titan/
    Supercarrier hulls use the supercapital profile (confirmed with the user
    2026-09-16 - see _is_supercapital), everything else uses the
    manufacturing profile - each independently configurable
    (ProductionConfig.reaction_/component_/supercapital_/manufacturing_
    structure_type + _rig_tier), since you may well build in four different
    structures. supercapital is checked after component (not before) since
    the two group sets are disjoint by construction (COMPONENT_GROUP_IDS
    vs. SHIP_SIZE_GROUP_IDS["Super Capital Ship"] - components and ship
    hulls never overlap), so the order between them doesn't actually matter,
    but component is the pre-existing check and this keeps its diff minimal."""
    if activity == "Reaction":
        return "reaction"
    if _is_component(type_id):
        return "component"
    if _is_supercapital(type_id):
        return "supercapital"
    return "manufacturing"


def _structure_rig(profile: str, cfg: ProductionConfig) -> tuple[str, str]:
    if profile == "reaction":
        return cfg.reaction_structure_type, cfg.reaction_rig_tier
    if profile == "component":
        return cfg.component_structure_type, cfg.component_rig_tier
    if profile == "supercapital":
        return cfg.supercapital_structure_type, cfg.supercapital_rig_tier
    if profile == "invention":
        # Invention jobs run in the manufacturing structure; the rig is the
        # invention cost rig.
        return cfg.manufacturing_structure_type, cfg.invention_rig_tier
    return cfg.manufacturing_structure_type, cfg.manufacturing_rig_tier


def _global_te_rig(profile: str, cfg: ProductionConfig) -> Optional[str]:
    """The profile's global time-efficiency rig tier; None = follow the ME tier."""
    return {
        "reaction": cfg.reaction_te_rig_tier,
        "component": cfg.component_te_rig_tier,
        "supercapital": cfg.supercapital_te_rig_tier,
        "manufacturing": cfg.manufacturing_te_rig_tier,
    }.get(profile)


def _security_status_for(structure_profile: str, cfg: ProductionConfig) -> Optional[float]:
    """Security status of the system the profile's structure sits in (the
    flat per-profile system; a category structure's own system outranks it in
    facility_resolution). Reaction/component structures use the component
    system, manufacturing structures the manufacturing system - same system
    mapping as the cost index (see _job_cost_rate). An invention job uses the
    invention structure's system. Read from the local SDE cache (static
    data), not ESI."""
    if structure_profile == "invention":
        if cfg.invention_rig_tier == "No Rig":
            return None  # nothing to scale; skip the system lookup
        system_id = invention._invention_system_id(cfg)
    elif structure_profile in ("reaction", "component"):
        system_id = cfg.component_system_id
    else:
        system_id = cfg.manufacturing_system_id
    return storage.get_system_security(system_id)


def _security_multiplier_for(structure_profile: str, cfg: ProductionConfig) -> float:
    """Rig bonuses scale with the security status of the system the structure
    sits in (see constants.rig_security_multiplier - reaction/refinery rigs use
    a different table than Engineering Complex rigs, hence is_reaction below)."""
    return rig_security_multiplier(_security_status_for(structure_profile, cfg),
                                   is_reaction=(structure_profile == "reaction"))


# Per-category facilities (job_category_facilities + the category structure's
# name and system). Read once per tenant: _facility_mults runs for every item
# of a plan. Explicit invalidation from every write path that changes it
# (facility and category-location actions); the short TTL only covers a
# structure name the location resolver fills in later.
_FACILITY_CACHE_TTL_SECONDS = 60.0
_facility_cache: dict[Optional[str], tuple[float, dict[str, dict]]] = {}
_facility_cache_lock = threading.Lock()


def invalidate_facility_cache(all_tenants: bool = False) -> None:
    with _facility_cache_lock:
        if all_tenants:
            _facility_cache.clear()
        else:
            _facility_cache.pop(storage.get_current_tenant(), None)
    facility_tax.invalidate(all_tenants)


def _stored_rig_sheet_systems() -> Optional[dict]:
    """The stored rig sheet rows, only while a link is set and the rows come
    from that link's sheet (a changed link never reads the old sheet). Never a
    network call; None = no sheet source."""
    url = PRODUCTION_CONFIG.rig_sheet_url
    if not url:
        return None
    try:
        key = rig_sheet.source_key(url)
    except rig_sheet.RigSheetError:
        return None
    state = storage.load_rig_sheet()
    if state is None or state["source_key"] != key or state["fetched_at"] is None:
        return None
    return state["systems"]


def _load_category_facilities() -> dict[str, dict]:
    """{category: {structure_type, rig_tier_basic, rig_tier_advanced,
    te_rig_tier_basic, te_rig_tier_advanced, tax_rate_override (saved, each None when not set), location_id,
    structure_name, system_id, security, observed_tax}}. `observed_tax` is
    {job activity id: facility_tax.ObservedTax} for the category's structure
    (activity 1 manufacturing, 11 reaction), read once for every category
    from the same one-query observation. Empty without a tenant (pure unit
    tests)."""
    tenant_id = storage.get_current_tenant()
    if tenant_id is None:
        return {}
    now = time.time()
    with _facility_cache_lock:
        cached = _facility_cache.get(tenant_id)
    if cached is not None and now - cached[0] < _FACILITY_CACHE_TTL_SECONDS:
        return cached[1]
    saved = storage.load_category_facilities()
    locations = storage.load_category_locations()
    systems = storage.load_category_system_ids()
    names = storage.get_location_names(set(locations.values())) if locations else {}
    observed = facility_tax.observed_rates() if locations else {}
    sheet_systems = _stored_rig_sheet_systems() if locations else None
    result: dict[str, dict] = {}
    for category in set(saved) | set(locations):
        row = saved.get(category, {})
        location_id = locations.get(category)
        system_id = systems.get(category)
        result[category] = {
            "structure_type": row.get("structure_type"),
            "rig_tier_basic": row.get("rig_tier_basic"),
            "rig_tier_advanced": row.get("rig_tier_advanced"),
            "te_rig_tier_basic": row.get("te_rig_tier_basic"),
            "te_rig_tier_advanced": row.get("te_rig_tier_advanced"),
            "tax_rate_override": row.get("facility_tax_rate"),
            "location_id": location_id,
            "structure_name": names.get(location_id) if location_id is not None else None,
            "system_id": system_id,
            "security": storage.get_system_security(system_id) if system_id is not None else None,
            "sheet_cells": (rig_sheet.system_cells(sheet_systems, storage.get_system_name(system_id))
                            if sheet_systems and system_id is not None else None),
            "observed_tax": {
                activity_id: observed[(location_id, activity_id)]
                for activity_id in (facility_tax.ACTIVITY_MANUFACTURING, facility_tax.ACTIVITY_REACTION)
                if location_id is not None and (location_id, activity_id) in observed
            },
        }
    with _facility_cache_lock:
        _facility_cache[tenant_id] = (now, result)
    return result


def _is_advanced_tech(activity: str) -> bool:
    """Invented items ("Tech II", which also covers Tech III - see
    classify_activity) use the "Advanced" ship rigs, everything else the
    "Basic" ones."""
    return activity == "Tech II"


def facility_resolution(category: Optional[str], activity: str, profile: str,
                        cfg: ProductionConfig) -> dict:
    """Which structure type, rig tier and security apply to one job category
    and tech level, and where each came from. Order: the tier saved for the
    category, then the tier the rig sheet states for the category structure's
    system (only with a link set, read from the stored state; "No Rig" there
    beats the name), then the tier its structure's name states, then the global
    profile (ProductionConfig.<profile>_structure_type/_rig_tier). Security
    comes from the category structure's system when it is known, else the
    profile's flat system.

    The time-efficiency rig (`te_rig_tier`, `te_rig_source`) resolves
    separately: the TE tier saved for the category, then the profile's global
    TE field, else the same tier as ME. `security_multiplier` is the ME rig's,
    `te_security_multiplier` the TE rig's (a tier may carry its own security
    table).

    The facility tax rate resolves the same way (`tax_rate`, `tax_source`
    "override" | "observed" | "settings", plus the observation's date and job
    count): the category's saved override, else the rate observed on our own
    last jobs at the category's structure for this job activity, else
    `cfg.facility_tax_rate`. A structure owner changes the tax, so no rate
    is tied to a category or station beyond what was last seen."""
    global_structure, global_rig = _structure_rig(profile, cfg)
    facility = _load_category_facilities().get(category) if category is not None else None
    # Only ship categories have separate Basic/Advanced rigs; elsewhere one
    # rig covers every tech level, stored in the "basic" slot.
    advanced = _is_advanced_tech(activity) and category in SPLIT_BY_TECH_CATEGORIES
    structure_type, structure_source = global_structure, "global"
    is_reaction = profile == "reaction"
    security_status = _security_status_for(profile, cfg)
    tax_rate, tax_source = cfg.facility_tax_rate, "settings"
    tax_observed_at, tax_jobs = None, None
    # ME rig tier: the first source that states one wins. Sources are
    # (tier, source) candidates in rank order, so a further source slots in
    # between "set" and "name" without touching the rest.
    me_candidates: list[tuple[Optional[str], str]] = []
    te_saved: Optional[str] = None
    if facility is not None:
        override = facility.get("tax_rate_override")
        job_activity = facility_tax.ACTIVITY_REACTION if is_reaction else facility_tax.ACTIVITY_MANUFACTURING
        observation = (facility.get("observed_tax") or {}).get(job_activity)
        if override is not None:
            tax_rate, tax_source = override, "override"
        elif observation is not None:
            tax_rate, tax_source = observation.rate, "observed"
            tax_observed_at, tax_jobs = observation.observed_at, observation.jobs
        if facility["structure_type"]:
            structure_type, structure_source = facility["structure_type"], "set"
        me_candidates.append((facility["rig_tier_advanced" if advanced else "rig_tier_basic"], "set"))
        if cfg.rig_sheet_url and facility.get("sheet_cells"):
            me_candidates.append((rig_sheet.lookup(facility["sheet_cells"], category, advanced, structure_type),
                                  "sheet"))
        te_saved = facility.get("te_rig_tier_advanced" if advanced else "te_rig_tier_basic")
        named_basic, named_advanced = rig_tiers_from_name(facility["structure_name"], category)
        me_candidates.append((named_advanced if advanced else named_basic, "name"))
        if facility["system_id"] is not None:
            security_status = facility["security"]
    me_candidates.append((global_rig, "global"))
    rig_tier, rig_source = next((tier, source) for tier, source in me_candidates if tier)
    # TE rig tier: the category's saved TE tier, else the profile's global TE
    # tier, else the same tier as ME (so nothing changes until a TE tier is set).
    global_te = _global_te_rig(profile, cfg)
    if te_saved:
        te_rig_tier, te_rig_source = te_saved, "set"
    elif global_te:
        te_rig_tier, te_rig_source = global_te, "global"
    else:
        te_rig_tier, te_rig_source = rig_tier, "same as ME"
    security_multiplier = tier_security_multiplier(rig_tier, security_status, is_reaction)
    te_security_multiplier = tier_security_multiplier(te_rig_tier, security_status, is_reaction)
    return {
        "structure_type": structure_type, "structure_source": structure_source,
        "rig_tier": rig_tier, "rig_source": rig_source,
        "te_rig_tier": te_rig_tier, "te_rig_source": te_rig_source,
        "security_multiplier": security_multiplier,
        "te_security_multiplier": te_security_multiplier,
        "tax_rate": tax_rate, "tax_source": tax_source,
        "tax_observed_at": tax_observed_at, "tax_jobs": tax_jobs,
    }


def category_profile(category: str) -> str:
    """The global structure profile a job category falls back to (see
    _structure_profile, which decides the same per item)."""
    if category == "Reactions":
        return "reaction"
    if category in ("Advanced Components", "Capital Components"):
        return "component"
    if category == "Super Capital Ship":
        return "supercapital"
    return "manufacturing"


def _item_facility(activity: str, type_id: int, cfg: ProductionConfig) -> dict:
    """facility_resolution for building `type_id`, from the structure of its
    job category."""
    profile = _structure_profile(activity, type_id)
    # job_category costs SDE lookups; skip it when no category has a facility.
    category = job_category(type_id) if _load_category_facilities() else None
    return facility_resolution(category, activity, profile, cfg)


def _facility_mults(activity: str, type_id: int, cfg: ProductionConfig) -> tuple[float, float, float]:
    """(cost, ME, TE) structure/rig multipliers for building `type_id`, from
    the structure of its job category (see facility_resolution)."""
    resolved = _item_facility(activity, type_id, cfg)
    return structure_rig_multiplier(resolved["structure_type"], resolved["rig_tier"],
                                    resolved["security_multiplier"], resolved["te_rig_tier"],
                                    resolved["te_security_multiplier"])


def _job_cost_rate(activity: str, type_id: int, cfg: ProductionConfig, cost_indices: CostIndices) -> float:
    """Live system-cost-index-derived job cost rate, split by build profile
    (see module docstring). Falls back to the flat ACTIVITY_MODS rate if that
    profile's system isn't configured or its cost index is missing.

    Confirmed real EVE formula (wiki.eveuniversity.org/Manufacturing):
    `Total job cost = EIV * ((system cost index * structure bonus) +
    facility tax + SCC surcharge)` - facility tax and the SCC surcharge are
    flat *additive* terms, not folded into the cost-index multiplier the way
    this function used to compute it (index * cost_mult only, confirmed real
    bug: every job/build cost estimate understated the true ISK fee by the
    whole facility-tax + surcharge amount, at least ~4.25% of EIV at the NPC
    defaults). SCC surcharge is a fixed CCP-wide rate (not configurable, unlike
    the facility tax, which a player structure's owner can change). The
    facility tax is the category's override, else the rate last observed on
    our own jobs at the category's structure, else cfg.facility_tax_rate
    (see facility_resolution and facility_tax.py).

    GitHub issue #12: prefers the cost index of the system `type_id`'s own
    job_category is actually configured to build in (Logistik's per-category
    structure assignment, resolved to a system by storage.
    load_category_system_ids and stashed into cost_indices under a
    "category:<name>" key by _PlanContext - see CostIndices' own comment)
    over the flat component/manufacturing 2-way split, since a real account
    can easily have build categories split across more than two systems.
    Falls back to that flat split when the category has no assigned
    structure, or its system hasn't been resolved yet - so this is a
    strict refinement, never a regression, for anyone not using Logistik at
    all. The job_category(type_id) lookup itself (re-derives classify_
    activity - a real storage/tenant-scoped call, unlike everything else in
    this function) is only made at all when cost_indices actually carries at
    least one "category:" entry - the overwhelming majority of call sites
    (every _activity_mods call whose job_cost_rate is immediately discarded,
    material_mult/time_mult-only formula tests included) pass a plain
    component/manufacturing dict or {} and must stay exactly as cheap and
    storage-independent as before.

    cfg.reaction_cost_index_override/component_cost_index_override/
    manufacturing_cost_index_override (confirmed with the user 2026-08-27)
    outrank the category/system lookup below - a manual value always wins
    when set, skipping the category/system lookup entirely (not just as a
    tiebreaker), so it works even with no system configured at all. Three
    fields, not two, because the "component" profile alone actually needs
    both a reaction rate and a manufacturing rate (see esi_activity below) -
    there's deliberately no override for the "manufacturing" profile's own
    reaction rate, since that combination is never read by any code path
    (Reaction jobs always resolve to the "component" profile, never
    "manufacturing").

    A per-category override (GitHub issue, confirmed with the user
    2026-09-16 - storage.job_category_cost_index_overrides, stashed into
    cost_indices under an "override:<name>" key by _PlanContext, same
    lazy-lookup-only-if-present shape as "category:<name>" below) outranks
    even those three flat fields - it's strictly finer-grained (any of the
    JOB_CATEGORIES buckets individually, e.g. "Super Capital Ship"
    separately from "Capital Ship", which the flat fields can't express
    since both currently share one "manufacturing" override), so a more
    specific value set here should always win over a broader one. Falls
    through to the flat fields (and everything below) when no override is
    set for that specific category."""
    facility = _item_facility(activity, type_id, cfg)
    cost_mult, _, _ = structure_rig_multiplier(facility["structure_type"], facility["rig_tier"],
                                               facility["security_multiplier"])
    esi_activity = "reaction" if activity == "Reaction" else "manufacturing"
    is_component_profile = activity == "Reaction" or _is_component(type_id)

    category = None
    if any(key.startswith("category:") or key.startswith("override:") for key in cost_indices):
        category = job_category(type_id)

    category_override = cost_indices.get(f"override:{category}") if category is not None else None

    if activity == "Reaction":
        flat_override = cfg.reaction_cost_index_override
    elif is_component_profile:
        flat_override = cfg.component_cost_index_override
    else:
        flat_override = cfg.manufacturing_cost_index_override

    if category_override is not None:
        index = category_override
    elif flat_override is not None:
        index = flat_override
    else:
        index = None
        if category is not None:
            index = cost_indices.get(f"category:{category}", {}).get(esi_activity)
        if index is None:
            system_profile = "component" if is_component_profile else "manufacturing"
            index = cost_indices.get(system_profile, {}).get(esi_activity)

    index_rate = ACTIVITY_MODS[activity].job_cost_rate if index is None else index
    return index_rate * cost_mult + facility["tax_rate"] + SCC_SURCHARGE_RATE


def _owned_bpo_mods(blueprint_id: Optional[int]) -> Optional[tuple[float, float]]:
    """Real (material_multiplier, time_multiplier) from an owned BPO's actual
    ME/TE (storage.get_owned_bpo_best_me_te), if you own `blueprint_id` -
    None otherwise (falls back to the flat "perfect research" baseline, see
    _activity_mods). Only meaningful for Tech I - Reaction has no BPO
    research at all (real EVE mechanic) and Tech II/III use the decryptor's
    ME/TE instead (_tech_ii_mods), never a BPO's own stat."""
    if blueprint_id is None:
        return None
    best = _owned_bpo_best_me_te(blueprint_id)
    if best is None:
        return None
    me, te = best
    return (1 - me / 100, 1 - te / 100)


def _manual_me_te_override(type_id: int, cost_indices: CostIndices) -> Optional[tuple[float, float]]:
    """Real (material_multiplier, time_multiplier) from a manually-registered
    ME/TE override (the Blueprints page's third table - confirmed with the
    user 2026-09-16), if one is set for `type_id` - None otherwise. Reads it
    out of `cost_indices` (populated once by _PlanContext, see CostIndices'
    own comment for why) rather than querying storage directly here - same
    lazy-if-present, zero-extra-storage-calls shape as _job_cost_rate's own
    "category:"/"override:" lookups, so every *cheap* _activity_mods caller
    (passing plain {} or a flat dict, no _PlanContext involved) stays exactly
    as storage-independent as before. `type_id` here is the *product*,
    matching manual_blueprint_me_te_overrides' own convention (see its
    schema comment) - not `blueprint_id`, unlike _owned_bpo_mods, since
    _activity_mods already has `type_id` on hand for every caller
    (blueprint_id is optional/not always available)."""
    override = cost_indices.get(f"me_te_override:{type_id}")
    if override is None:
        return None
    me, te = override
    return (1 - me / 100, 1 - te / 100)


def _skill_time_mult(is_reaction: bool, blueprint_id: Optional[int], cfg: ProductionConfig) -> float:
    """Character-skill job-time multiplier, applied on top of the blueprint/
    structure/rig time_mult _activity_mods/_tech_ii_mods already compute.
    Confirmed real gap (found live 2026-09-27, comparing a real reaction job's
    "Job Duration Modifiers" panel against this tool's own predicted duration
    for the same blueprint/quantity): neither function modeled any skill (or
    implant) time bonus at all before this.

    Two independent layers, both real EVE mechanics (see constants.py's own
    "job-time skills" section for the dogma-attribute sourcing):
    1. Universal - Industry + Advanced Industry for every Manufacturing job
       (also covers Tech I/II/III and Faction/Storyline/Officer/Deadspace,
       all of which route through this same activity_id=1 Manufacturing
       mechanic), or Reactions alone for a Reaction job (no "Advanced
       Reactions" time skill exists).
    2. Blueprint-specific "specialist" skill (constants.SPECIALIST_TIME_SKILLS,
       e.g. Molecular Engineering) - only applies if `blueprint_id`'s own
       industryActivitySkills.csv row (storage.get_blueprint_skills) actually
       requires it; multiple qualifying skills on one blueprint stack
       multiplicatively, same as EVE itself.

    Every level is a flat cfg assumption (industry_skill_level/
    advanced_industry_skill_level/reactions_skill_level/specialist_skill_level)
    - same "one tenant-wide number, no per-character selection" design this
    tool already uses for invention's encryption_skill_level/datacore_skill_
    *_level, confirmed deliberately kept that way with the user 2026-09-27
    (real per-character ESI skill data exists for job slots, see
    constants.job_slots_from_skills, but isn't reused here)."""
    if is_reaction:
        mult = 1 - (REACTIONS_TIME_BONUS_PCT * cfg.reactions_skill_level) / 100
    else:
        mult = 1 - (INDUSTRY_TIME_BONUS_PCT * cfg.industry_skill_level) / 100
        mult *= 1 - (ADVANCED_INDUSTRY_TIME_BONUS_PCT * cfg.advanced_industry_skill_level) / 100
    if blueprint_id is not None:
        activity_id = ACTIVITY_REACTION if is_reaction else ACTIVITY_MANUFACTURING
        for skill_id, _min_level in storage.get_blueprint_skills(blueprint_id, activity_id):
            pct = SPECIALIST_TIME_SKILLS.get(skill_id)
            if pct is not None:
                mult *= 1 - (pct * cfg.specialist_skill_level) / 100
    return mult


def _activity_mods(activity: str, type_id: int, cfg: ProductionConfig,
                    cost_indices: CostIndices, blueprint_id: Optional[int] = None) -> tuple[float, float, float]:
    """Returns (material_multiplier, time_multiplier, job_cost_rate) for Tech I
    / Reaction with your structure/rig bonus applied on top, and a live
    system-cost-index-derived job_cost_rate. Tech II doesn't use this for
    ME/TE - see _tech_ii_mods, which applies the same structure/rig
    multiplier to its per-item decryptor result.

    A manual ME/TE override (_manual_me_te_override, confirmed with the user
    2026-09-16) is the top priority tier, checked first, for every activity
    this function handles - not just Tech I. It's a deliberate, explicit
    per-item entry, so it outranks even the fixed ME0/TE0 that Faction/
    Storyline/Officer/Deadspace items would otherwise always get (e.g. a
    Titan/Supercarrier hull whose real blueprint genuinely can't be
    researched in-game, but whose actual known ME/TE - from a rented/
    contracted copy, say - differs from the tool's own ME0/TE0 assumption);
    same "an explicit per-item entry always wins over the app's inferred/
    default value" precedent as manual_blueprint_copy_costs (GitHub issue
    #40).

    Absent a manual override, Tech I still prefers your actual owned BPO's
    real ME/TE (_owned_bpo_mods, requires `blueprint_id`) over the flat
    "perfect research" (ME10/TE20) baseline (constants.ACTIVITY_MODS) -
    callers that have `blueprint_id` handy should always pass it; it's
    optional only because a couple of call sites (e.g. logistics'
    _direct_material_mult) don't have easy access to it. Reaction never uses
    owned-BPO data (real EVE mechanic: reactions have no BPO research at
    all) - neither does Faction/Storyline/Officer/Deadspace: their
    blueprints are always ME0/TE0 and can't be researched at all (Faction
    confirmed with the user 2026-07-16; same treatment applied to the other
    three, see classify_activity), so their flat constants.ACTIVITY_MODS
    entry (1.00/1.00) is the one and only correct value absent a manual
    override, not a fallback to override with owned data the way Tech I's
    "assumes perfect research" baseline is."""
    base = ACTIVITY_MODS[activity]
    _, me_mult, te_mult = _facility_mults(activity, type_id, cfg)
    job_cost_rate = _job_cost_rate(activity, type_id, cfg, cost_indices)

    base_material_mult, base_time_mult = base.material_multiplier, base.time_multiplier
    manual = _manual_me_te_override(type_id, cost_indices)
    if manual is not None:
        base_material_mult, base_time_mult = manual
    elif activity == "Tech I":
        owned = _owned_bpo_mods(blueprint_id)
        if owned is not None:
            base_material_mult, base_time_mult = owned

    skill_mult = _skill_time_mult(activity == "Reaction", blueprint_id, cfg)
    return base_material_mult * me_mult, base_time_mult * te_mult * skill_mult, job_cost_rate


def _tech_ii_mods(type_id: int, blueprint_id: int, activity_id: int, cfg: ProductionConfig,
                   home: dict, jita: dict, selected_decryptors: dict[int, str],
                   memo: dict[int, tuple[float, float, Optional[str], Optional[InventionResult]]]
                   ) -> tuple[float, float, Optional[str], Optional[InventionResult]]:
    """Returns (material_multiplier, time_multiplier, decryptor_name, chosen)
    for a Tech II *or* Tech III item: the resulting BPC's own ME/TE (per the
    module docstring), with your structure/rig bonus applied on top - same as
    every other activity. `chosen` is the full InventionResult the material/
    time multipliers and decryptor_name were derived from (None in both
    fallback branches below) - callers that need more than just the
    multipliers (plan_production's own invention-need-row building) can reuse
    it directly instead of re-resolving/re-estimating from scratch.

    Tech II and Tech III hulls/subsystems use the exact same activity_id=8
    Invention (CCP removed the old relic-based "Reverse Engineering"
    mechanic years ago - see classify_activity's docstring) - what varies is
    the *invention-source candidates* storage.find_invention_recipe_
    candidates_by_product_type_id returns: always exactly one (a real T1
    blueprint) for Tech II, up to three (Intact/Malfunctioning/Wrecked relic
    grades) for Tech III - invention.best_recipe_and_decryptor explores every
    candidate x every decryptor and returns the single cheapest, which for
    Tech II reduces to exactly today's single-candidate "best decryptor"
    optimization. The `elif override and override in DECRYPTORS` branch below
    is only a defensive fallback for the rare case where no invention recipe
    can be found at all (e.g. missing/stale SDE data) but the user has still
    manually picked a decryptor for the item (storage.selected_decryptors) -
    that decryptor's ME/TE still applies rather than silently ignoring it.
    Falls back further to the flat ACTIVITY_MODS["Tech II"] entry
    (decryptor_name=None) if neither an invention recipe nor a manual
    decryptor override exists."""
    if type_id in memo:
        return memo[type_id]

    _, me_mult, te_mult = _facility_mults("Tech II", type_id, cfg)
    # Tech II/III's own build is always Manufacturing (activity_id=1) - a
    # product whose blueprint activity is genuinely Reaction is classified
    # "Reaction" by classify_activity before ever reaching _tech_ii_mods, so
    # `is_reaction` is never true here.
    te_mult *= _skill_time_mult(False, blueprint_id, cfg)
    fallback = ACTIVITY_MODS["Tech II"]
    override = selected_decryptors.get(type_id)
    candidates = storage.find_invention_recipe_candidates_by_product_type_id(blueprint_id)

    chosen: Optional[InventionResult] = None
    if candidates:
        reducible_cost = invention.reducible_material_cost(blueprint_id, activity_id, home, jita, cfg)
        if override:
            # Decryptor fixed by the user - the grade (Tech III's relic
            # tiers) is still auto-optimized against that fixed decryptor.
            chosen = invention.best_recipe_for_decryptor(blueprint_id, override, home, jita, cfg, reducible_cost)
        else:
            chosen = invention.best_recipe_and_decryptor(blueprint_id, home, jita, cfg, reducible_cost)
    elif override and override in DECRYPTORS:
        # No invention recipe found (rare - see docstring), but the
        # manually-selected decryptor's ME/TE still applies directly.
        decryptor = DECRYPTORS[override]
        result = ((1 - decryptor.me_bonus / 100) * me_mult, (1 - decryptor.te_bonus / 100) * te_mult, override, None)
        memo[type_id] = result
        return result

    if chosen is None:
        result = (fallback.material_multiplier * me_mult, fallback.time_multiplier * te_mult, None, None)
    else:
        result = ((1 - chosen.me / 100) * me_mult, (1 - chosen.te / 100) * te_mult, chosen.decryptor, chosen)
    memo[type_id] = result
    return result


def _invention_need_row(type_id: int, type_name: str, activity: str,
                        bp: Optional[tuple[int, int, float]], missing: float,
                        stockpile_quantity: float, cfg: ProductionConfig,
                        home: dict, jita: dict, selected_decryptors: dict[int, str],
                        t2_memo: dict[int, tuple[float, float, Optional[str], Optional[InventionResult]]],
                        bpc_buffer_multiplier: float = 1.0,
                        extra_target_quantity: float = 0.0,
                        ) -> Optional[InventionNeedRow]:
    """One InventionNeedRow for a Tech II/III product, or None if it isn't
    invention-sourced. Reuses `_tech_ii_mods`' chosen InventionResult
    (grade x decryptor already optimized there) instead of re-resolving the
    recipe. `stockpile_quantity` sizes the buffered BPC-run target (a stock
    target's backup+home+Jita total, or a special order's ordered qty -
    plan_special_order measures stockpile against the order itself, not a
    standing backup target); `missing` only acts as a floor on that target.
    runs_needed, bpcs_needed, recommended_invention_runs and stockpile_pct
    all derive from that one target, net of owned T2 BPC runs and the
    expected runs of running invention jobs.

    `bpc_buffer_multiplier` is ProductionConfig.bpc_inventory on the
    standing-target path (default 4.0 = keep 4x needed BPC runs on stock)
    and 1.0 on the special-order path so a one-off order invents exactly
    the ordered quantity. With multiplier 1.0 and
    stockpile_quantity == missing, t2_bpc_target_runs is the order's own
    manufacturing runs.

    `extra_target_quantity` is integrated special-order demand for the same
    item (SPECIAL_ORDERS_INTEGRATION_PLAN.md D6/D10): its manufacturing runs
    are added to the T2 target *after* the buffered stock-target formula,
    unbuffered, so one row carries the combined target and owned/in-progress
    BPC runs are subtracted once. An order-only item passes missing=0,
    stockpile_quantity=0 and its order quantity here. The same runs, as T1
    invention runs, are added to t1_bpc_target_runs; special_order_runs
    reports them.

    This is the only constructor of InventionNeedRow in production code
    (SF-7). CLI, API routers, and the frontend must not invent a second
    formula.
    """
    if activity != "Tech II" or bp is None:
        return None
    blueprint_id, activity_id, product_qty = bp
    _, _, _, chosen = _tech_ii_mods(type_id, blueprint_id, activity_id, cfg, home, jita,
                                    selected_decryptors, t2_memo)
    if chosen is None or chosen.output_runs <= 0 or chosen.probability <= 0:
        return None
    # blueprint_id here IS this item's invented T2/T3 manufacturing
    # blueprint - not `type_id` (the manufactured item), and not
    # chosen.t1_blueprint_type_id (the relic/T1 consumed to invent it).
    # Do not substitute chosen.product_type_id: a single T1 often invents
    # into two T2s (Condor Blueprint → Crow *and* Raptor), and
    # get_invention_recipe's unfiltered fetchone used to return one sibling
    # for both rows, so both counted the same T2 BPC runs (live: Crow and
    # Raptor each showing 507).
    t2_bpc_owned = int(_available_blueprint_copies(blueprint_id, None))
    t2_bpc_in_progress = _invention_bpc_runs_in_progress(blueprint_id, chosen)
    t2_bpc_covered = t2_bpc_owned + t2_bpc_in_progress
    shortfall_runs = math.ceil(missing / product_qty) if missing > 0 else 0
    base_target_runs = math.ceil(stockpile_quantity / product_qty) if stockpile_quantity > 0 else 0
    # One demand figure (confirmed with the user 2026-10-04): today's
    # shortfall and the BPC buffer are not two separate numbers. The target
    # is the buffered stock target, never less than the actual shortfall;
    # runs_needed is that target net of owned T2 BPC runs and the expected
    # runs of invention jobs still running, and bpcs_needed/
    # recommended_invention_runs/stockpile_pct all derive from the same
    # target. Before, runs_needed showed the bare shortfall (0 for a stocked
    # item) next to 517 recommended runs sized from the buffer.
    extra_runs = math.ceil(extra_target_quantity / product_qty) if extra_target_quantity > 0 else 0
    t2_bpc_target_runs = max(shortfall_runs, math.ceil(bpc_buffer_multiplier * base_target_runs)) + extra_runs
    runs_needed = max(0, t2_bpc_target_runs - t2_bpc_covered)
    bpcs_needed = math.ceil(runs_needed / chosen.output_runs) if runs_needed > 0 else 0
    recommended_runs = math.ceil(bpcs_needed / chosen.probability) if bpcs_needed > 0 else 0
    # T1 forward buffer is independent of owned T2 BPCs and is never
    # compounded on top of recommended_invention_runs (that would be
    # bpc_inventory^2). Sized from the unbuffered manufacturing target.
    base_bpcs_needed = math.ceil(base_target_runs / chosen.output_runs) if base_target_runs > 0 else 0
    base_t1_invention_runs = (
        math.ceil(base_bpcs_needed / chosen.probability) if base_bpcs_needed > 0 else 0)
    extra_bpcs = math.ceil(extra_runs / chosen.output_runs) if extra_runs > 0 else 0
    extra_t1_runs = math.ceil(extra_bpcs / chosen.probability) if extra_bpcs > 0 else 0
    t1_bpc_target_runs = math.ceil(bpc_buffer_multiplier * base_t1_invention_runs) + extra_t1_runs
    # Owning BPC runs against a zero configured target must not collapse to
    # a hardcoded 0% (same class of bug as backup_stock=0 hiding a real
    # market-listing target, 2026-08-31): the row is still on the Invention
    # table, T2 BPCs Owned is a real number, and a gray 0% badge next to it
    # reads as "you have none". 100% here means "covered relative to a
    # nothing-to-cover target", not "exactly on target". Denominator is the
    # same combined target runs_needed nets against and the numerator the
    # same owned + in-invention runs, so 100% means runs_needed is 0.
    if t2_bpc_target_runs > 0:
        stockpile_pct = max(0.0, t2_bpc_covered / t2_bpc_target_runs * 100)
    else:
        stockpile_pct = 100.0 if t2_bpc_covered > 0 else 0.0
    return InventionNeedRow(
        type_id=type_id, type_name=type_name,
        t1_blueprint_type_id=chosen.t1_blueprint_type_id, t1_blueprint_name=chosen.t1_blueprint_name,
        decryptor=chosen.decryptor, probability=chosen.probability, output_runs=chosen.output_runs,
        runs_needed=runs_needed, bpcs_needed=bpcs_needed,
        recommended_invention_runs=recommended_runs,
        t2_bpc_owned=t2_bpc_owned, t2_bpc_in_progress=t2_bpc_in_progress,
        stockpile_pct=stockpile_pct,
        bpc_target_runs=t2_bpc_target_runs, t1_bpc_target_runs=t1_bpc_target_runs,
        special_order_runs=extra_runs,
    )


def _use_stocked_relics(invention_list: list[InventionNeedRow], cfg: ProductionConfig,
                        home: dict, jita: dict, selected_decryptors: dict[int, str],
                        manual_stock: dict[int, float]) -> list[InventionNeedRow]:
    """Tech III rows invent from relics already in stock before the most
    profitable grade is bought (confirmed with the user 2026-10-12).

    _invention_need_row sizes every Tech III row on the single most
    profitable (grade, decryptor), so Intact or Malfunctioning relics in
    stock were ignored whenever Wrecked won and more Wrecked went on the Buy
    List. Here each Tech III row's demand is first covered by stocked relics
    of the other grades, each with that grade's own best decryptor (or the
    user's selected one), better net cost per run first. Each grade used
    gets its own from_stock row; the original row keeps only the rest.
    Coverage is compared in expected T2 BPC runs (probability x output runs
    per attempt), for both the runs to invent now (runs_needed ->
    recommended_invention_runs) and the relic buffer (t1_bpc_target_runs).

    Only stock no row of the most profitable grade claims is used (stock
    minus the summed t1_bpc_target_runs of the rows choosing that relic), so
    a relic that is some other item's best grade is not taken away from it.
    Relics shared by several items (one Hull Section grade serves all four
    Tech III cruisers) are handed out in two passes, lowest stockpile_pct
    first: the runs to invent now for every row, then the buffers. One item's
    buffer must not use up stock another item needs now (2026-10-12: Proteus,
    Legion and Tengu buffers took every Malfunctioning Hull Section while the
    Loki had to buy Wrecked ones for its current runs). A from_stock row's
    t1_bpc_target_runs never exceeds the stock it was given, so only the
    most profitable grade can reach the Buy List; its datacores and
    decryptor are still bought as needed. The build cost keeps the most
    profitable grade's ME/TE (_tech_ii_mods)."""
    relic_rows = [r for r in invention_list
                  if storage.get_type_category(r.t1_blueprint_type_id) == ANCIENT_RELIC_CATEGORY_ID]
    if not relic_rows:
        return invention_list

    claimed: dict[int, float] = {}
    for r in relic_rows:
        claimed[r.t1_blueprint_type_id] = claimed.get(r.t1_blueprint_type_id, 0.0) + r.t1_bpc_target_runs
    free: dict[int, float] = {}

    def _free(relic_id: int) -> float:
        if relic_id not in free:
            free[relic_id] = max(0.0, math.floor(
                _current_stock(relic_id, manual_stock, cfg, None) - claimed.get(relic_id, 0.0)))
        return free[relic_id]

    # Per relic row: its stocked-grade options (best net cost first), what is
    # still uncovered, and per option the relics granted now / for the buffer.
    plans: dict[int, dict] = {}
    for row in relic_rows:
        _, bp = classify_activity(row.type_id)
        best_yield = row.probability * row.output_runs
        if bp is None or best_yield <= 0:
            continue
        blueprint_id, activity_id, _ = bp
        others = [c for c in storage.find_invention_recipe_candidates_by_product_type_id(blueprint_id)
                  if c != row.t1_blueprint_type_id and _free(c) >= 1]
        if not others:
            continue
        reducible_cost = invention.reducible_material_cost(blueprint_id, activity_id, home, jita, cfg)
        override = selected_decryptors.get(row.type_id)
        options: list[InventionResult] = []
        for relic_id in others:
            try:
                if override in DECRYPTORS:
                    option = invention.estimate(relic_id, override, home, jita, cfg, reducible_cost,
                                                product_type_id=blueprint_id)
                else:
                    option = invention.compare_decryptors(relic_id, home, jita, cfg, reducible_cost,
                                                          product_type_id=blueprint_id)[0]
            except ValueError:
                continue
            if option.probability > 0 and option.output_runs > 0:
                options.append(option)
        if not options:
            continue
        options.sort(key=lambda o: o.net_cost_per_run if o.net_cost_per_run is not None else float("inf"))
        plans[id(row)] = {
            "options": options, "best_yield": best_yield,
            "runs_left": float(row.runs_needed), "buffer_left": row.t1_bpc_target_runs * best_yield,
            "now": [0] * len(options), "extra": [0] * len(options), "covered": [0.0] * len(options),
        }

    by_urgency = sorted((r for r in relic_rows if id(r) in plans), key=lambda r: r.stockpile_pct)
    for r in by_urgency:  # pass 1: runs to invent now
        plan = plans[id(r)]
        for i, option in enumerate(plan["options"]):
            if plan["runs_left"] <= 0:
                break
            option_yield = option.probability * option.output_runs
            take = int(min(_free(option.t1_blueprint_type_id), math.ceil(plan["runs_left"] / option_yield)))
            if take <= 0:
                continue
            covered = min(plan["runs_left"], take * option_yield)
            free[option.t1_blueprint_type_id] -= take
            plan["now"][i] += take
            plan["covered"][i] += covered
            plan["runs_left"] -= covered
            plan["buffer_left"] -= take * option_yield
    for r in by_urgency:  # pass 2: relic buffers
        plan = plans[id(r)]
        for i, option in enumerate(plan["options"]):
            if plan["buffer_left"] <= 0:
                break
            option_yield = option.probability * option.output_runs
            take = int(min(_free(option.t1_blueprint_type_id), math.ceil(plan["buffer_left"] / option_yield)))
            if take <= 0:
                continue
            free[option.t1_blueprint_type_id] -= take
            plan["extra"][i] += take
            plan["buffer_left"] -= take * option_yield

    result: list[InventionNeedRow] = []
    for row in invention_list:
        plan = plans.get(id(row))
        if plan is None:
            result.append(row)
            continue
        for i, option in enumerate(plan["options"]):
            allotted = plan["now"][i] + plan["extra"][i]
            if allotted <= 0:
                continue
            covered_runs = plan["covered"][i]
            result.append(replace(
                row, t1_blueprint_type_id=option.t1_blueprint_type_id, t1_blueprint_name=option.t1_blueprint_name,
                decryptor=option.decryptor, probability=option.probability, output_runs=option.output_runs,
                runs_needed=math.ceil(covered_runs),
                bpcs_needed=math.ceil(covered_runs / option.output_runs) if covered_runs > 0 else 0,
                recommended_invention_runs=plan["now"][i], t1_bpc_target_runs=allotted, from_stock=True,
            ))
        runs_needed = max(0, math.ceil(plan["runs_left"] - 1e-9))
        bpcs_needed = math.ceil(runs_needed / row.output_runs) if runs_needed > 0 else 0
        result.append(replace(
            row, runs_needed=runs_needed, bpcs_needed=bpcs_needed,
            recommended_invention_runs=math.ceil(bpcs_needed / row.probability) if bpcs_needed > 0 else 0,
            t1_bpc_target_runs=max(0, math.ceil(plan["buffer_left"] / plan["best_yield"] - 1e-9)),
        ))
    return result


def _alchemy_yield(type_id: int, cost_indices: CostIndices
                    ) -> Optional[tuple[tuple[int, int, float], int, dict[int, int]]]:
    """(alchemy_recipe, unrefined_type_id, reprocessed) for `type_id`'s
    "Unrefined X" alchemy path, or None when there is no usable one.
    `reprocessed` is what *one run* of that formula yields after
    reprocessing its whole output batch ({material_type_id: qty}, including
    `type_id` itself plus any byproduct).

    Reads the recipe out of `cost_indices` (populated once per plan by
    _PlanContext - see CostIndices' own comment) rather than calling
    find_alchemy_alternative here, so this stays cheap enough for
    _unit_cost's recursion and _expand_all's per-round loop. Returns None
    for a formula whose reprocess step recovers none of `type_id` at all -
    that isn't an alternate recipe for it, whatever the name says."""
    alt = cost_indices.get(f"alchemy:{type_id}")
    if not alt:
        return None
    alchemy_recipe, unrefined_type_id, _reprocess_materials = alt
    reprocess_qty = int(alchemy_recipe[2])
    if reprocess_qty <= 0:
        return None
    # Scrapmetal Processing only - structure/rig/security/implant have no
    # effect on this reprocessing step (see refining.engine.scrapmetal_yield).
    reprocessed = apply_reprocessing_yield(unrefined_type_id, reprocess_qty, scrapmetal_yield(REFINING_CONFIG))
    if reprocessed.get(type_id, 0) <= 0:
        return None
    return alchemy_recipe, unrefined_type_id, reprocessed


def _alchemy_build_run_keys(cost_indices: CostIndices) -> dict[tuple[int, int, int], tuple[int, dict[int, int]]]:
    """Reverse index from an alchemy job's own _expand_all build_runs key
    ((blueprint_id, activity_id, unrefined_type_id)) back to
    (target_type_id, per-run reprocess yield) - the direction _build_build_list
    and plan_production's byproduct pass both need, since a build_runs entry
    on its own carries only the "Unrefined X" side of the pair."""
    index: dict[tuple[int, int, int], tuple[int, dict[int, int]]] = {}
    for key in cost_indices:
        if not key.startswith("alchemy:"):
            continue
        target_type_id = int(key.split(":", 1)[1])
        resolved = _alchemy_yield(target_type_id, cost_indices)
        if resolved is None:
            continue
        (blueprint_id, activity_id, _), unrefined_type_id, reprocessed = resolved
        index[(blueprint_id, activity_id, unrefined_type_id)] = (target_type_id, reprocessed)
    return index


def _alchemy_byproduct_stock(build_runs: dict[tuple[int, int, int], int],
                              cost_indices: CostIndices) -> dict[int, float]:
    """{type_id: quantity} of everything *other than* the alchemy target
    itself that `build_runs`' alchemy jobs would drop out of the reprocess
    step (Mercury from Unrefined Neo Mercurite, Hafnium from Unrefined
    Ferrofluid, ...). Fed back into a second _expand_all pass as overlay
    stock - confirmed with the user during planning: a byproduct is real
    physical stock that offsets demand elsewhere in the same plan, not a
    cash credit."""
    index = _alchemy_build_run_keys(cost_indices)
    byproduct_stock: dict[int, float] = {}
    for key, runs in build_runs.items():
        entry = index.get(key)
        if entry is None:
            continue
        target_type_id, reprocessed = entry
        for material_id, qty in reprocessed.items():
            if material_id == target_type_id:
                continue
            byproduct_stock[material_id] = byproduct_stock.get(material_id, 0.0) + qty * runs
    return byproduct_stock


def _byproduct_stock_for_reaction_inputs(byproduct_stock: dict[int, float],
                                         reaction_inputs: dict[int, float]) -> dict[int, float]:
    """The byproduct overlay with every reaction input removed, for netting
    the capacity solver's reaction input seed.

    A byproduct only exists after its alchemy job has finished and been
    reprocessed, so it cannot cover what the planned reaction jobs consume
    before they start. Unrefined Promethium Mercurite takes 100 Mercury per
    run and gives 95 back after reprocessing: crediting that Mercury against
    the input seed hid almost all Mercury from the Buy List, while the
    Asset-Optimized plan (on-hand stock only) showed the runs blocked on
    Mercury. Once reprocessed it is real stock and nets the next plan
    through `_current_stock`. The overlay still nets demand deeper in the
    walk (fuel block components and other manufacturing)."""
    return {type_id: qty for type_id, qty in byproduct_stock.items() if type_id not in reaction_inputs}


def _alchemy_unit_cost(type_id: int, cfg: ProductionConfig, home: dict, jita: dict,
                        memo: dict[int, Optional[float]], selected_decryptors: dict[int, str],
                        t2_memo: dict[int, tuple[float, float, Optional[str]]], cost_indices: CostIndices,
                        adjusted_prices: dict[int, float], depth: int,
                        alchemy_memo: Optional[dict[int, bool]] = None) -> Optional[float]:
    """Per-unit cost of sourcing `type_id` via its "Unrefined X" alchemy
    formula instead of its normal Reaction recipe - the alternate-recipe
    candidate _unit_cost picks between, exactly like _tech_ii_mods picks
    between decryptors. None if there's no alchemy path or any of its inputs
    is unpriced (caller then keeps the normal recipe's own build_cost).

    Deliberately mirrors _unit_cost's own material loop instead of reusing
    _reaction_run_cost_and_time: that helper prices every material at a flat
    pricing.buy_price, never recursing into a cheaper sub-build, which is
    fine for its own display-only ISK/hour comparison but would make this
    number incomparable with the normal recipe's build_cost right next to it.

    The byproduct (Mercury from Unrefined Neo Mercurite, Hafnium from
    Unrefined Ferrofluid, ...) is credited at its own _unit_cost - what it
    would otherwise cost to buy or build - not at a sell price: this number
    competes against `buy`/`build_cost`, which are both buy-side figures.
    That's a different basis from compare_alchemy_profitability's
    sell-price ISK/hour column, which keeps answering its own question
    ("what if I sold the whole batch") - the two are not meant to agree."""
    resolved = _alchemy_yield(type_id, cost_indices)
    if resolved is None:
        return None
    (blueprint_id, activity_id, _), unrefined_type_id, reprocessed = resolved
    material_mult, _, job_cost_rate = _activity_mods("Reaction", unrefined_type_id, cfg, cost_indices, blueprint_id)

    material_cost = 0.0
    eiv = 0.0
    for material_id, base_qty in storage.get_blueprint_materials(blueprint_id, activity_id):
        m_cost = _unit_cost(material_id, cfg, home, jita, memo, selected_decryptors, t2_memo,
                             cost_indices, adjusted_prices, depth + 1, alchemy_memo)
        if m_cost is None:
            return None
        material_cost += _unit_material_qty(base_qty, material_mult) * m_cost
        eiv += base_qty * adjusted_prices.get(material_id, 0.0)
    run_cost = material_cost + eiv * job_cost_rate

    byproduct_credit = 0.0
    for byproduct_id, qty in reprocessed.items():
        if byproduct_id == type_id:
            continue
        b_cost = _unit_cost(byproduct_id, cfg, home, jita, memo, selected_decryptors, t2_memo,
                             cost_indices, adjusted_prices, depth + 1, alchemy_memo)
        if b_cost is None:
            # An unpriceable byproduct is credited at 0 rather than voiding
            # the whole alchemy path - the run still really produces it.
            continue
        byproduct_credit += qty * b_cost
    return (run_cost - byproduct_credit) / reprocessed[type_id]


def _unit_cost(type_id: int, cfg: ProductionConfig, home: dict, jita: dict,
               memo: dict[int, Optional[float]], selected_decryptors: dict[int, str],
               t2_memo: dict[int, tuple[float, float, Optional[str]]], cost_indices: CostIndices,
               adjusted_prices: dict[int, float], depth: int = 0,
               alchemy_memo: Optional[dict[int, bool]] = None) -> Optional[float]:
    """Pure (no side effects) recursive best-of-buy-or-build unit cost estimate,
    used only to decide whether building beats buying. Memoized per type_id.

    job_cost (the facility/installation fee) is *not* a percentage markup on
    the real material cost - real EVE computes it as EIV x job_cost_rate,
    where EIV ("Estimated Item Value") is the sum of each material's *base*
    (ME 0, unreduced) quantity times its ESI-published adjusted_price (a
    CCP-regulated valuation, decoupled from live market prices) - confirmed
    via community reverse-engineering (forums.eveonline.com/t/118718), since
    CCP has never published this formula directly. material_cost (what you
    actually spend to source materials) still correctly uses the ME-reduced
    quantity and real market price - EIV is a separate, parallel calculation
    solely to price the facility fee.

    A Reaction product with an "Unrefined X" alchemy formula gets that
    formula priced as a second recipe candidate (_alchemy_unit_cost) and
    keeps whichever is cheaper - the same auto-pick _tech_ii_mods already
    does across decryptors. `alchemy_memo`, if given, records per type_id
    which recipe won, so _expand_all can queue the matching real job (see
    its own `alchemy_memo` param); costs are alchemy-aware either way."""
    if type_id in memo:
        return memo[type_id]
    memo[type_id] = None  # break cycles defensively; refined below once computed
    volume = _haul_volume(type_id, cfg)
    buy = pricing.buy_price(type_id, home, jita, volume, cfg)

    if depth >= MAX_DEPTH:
        memo[type_id] = buy
        return buy

    activity, bp = classify_activity(type_id)
    if bp is None:
        memo[type_id] = buy
        return buy

    blueprint_id, activity_id, product_qty = bp
    invention_per_unit = 0.0
    if activity == "Tech II":
        material_mult, _, _, chosen = _tech_ii_mods(type_id, blueprint_id, activity_id, cfg, home, jita,
                                                     selected_decryptors, t2_memo)
        job_cost_rate = _job_cost_rate("Tech II", type_id, cfg, cost_indices)
        invention_per_unit = _invention_cost_per_unit(type_id, product_qty, chosen) or 0.0
    else:
        material_mult, _, job_cost_rate = _activity_mods(activity, type_id, cfg, cost_indices, blueprint_id)
    materials = storage.get_blueprint_materials(blueprint_id, activity_id)

    material_cost = 0.0
    eiv = 0.0
    for material_id, base_qty in materials:
        m_cost = _unit_cost(material_id, cfg, home, jita, memo, selected_decryptors, t2_memo,
                             cost_indices, adjusted_prices, depth + 1, alchemy_memo)
        if m_cost is None:
            memo[type_id] = buy
            return buy
        material_cost += _unit_material_qty(base_qty, material_mult) * m_cost
        eiv += base_qty * adjusted_prices.get(material_id, 0.0)

    job_cost = eiv * job_cost_rate
    # GitHub issue #40: some items can only be built from a blueprint *copy*
    # that must be bought outright (never owned as a BPO, not inventable) -
    # its purchase cost, amortized over however many runs it came with, is a
    # real per-run cost of building this item, on top of materials/job fee.
    bpc_cost_per_run = _manual_bpc_cost_per_run(type_id)
    bpc_cost_per_unit = (bpc_cost_per_run / product_qty) if bpc_cost_per_run is not None else 0.0
    build_cost = (material_cost + job_cost) / product_qty + bpc_cost_per_unit + invention_per_unit
    use_alchemy = False
    if activity == "Reaction" and cfg.alchemy_reactions_enabled:
        alchemy_cost = _alchemy_unit_cost(type_id, cfg, home, jita, memo, selected_decryptors, t2_memo,
                                           cost_indices, adjusted_prices, depth, alchemy_memo)
        if alchemy_cost is not None and alchemy_cost < build_cost:
            build_cost = alchemy_cost
            use_alchemy = True
    if alchemy_memo is not None:
        alchemy_memo[type_id] = use_alchemy
    best = build_cost if buy is None else min(buy, build_cost)
    memo[type_id] = best
    return best


def unit_cost_detail(type_id: int, cfg: ProductionConfig, home: dict, jita: dict,
                      memo: dict[int, Optional[float]], selected_decryptors: dict[int, str],
                      t2_memo: dict[int, tuple[float, float, Optional[str]]], cost_indices: CostIndices,
                      adjusted_prices: dict[int, float],
                      alchemy_memo: Optional[dict[int, bool]] = None
                      ) -> tuple[Optional[float], Optional[float], Optional[float]]:
    """Like _unit_cost, but for callers (Doctrine's Shopping List) that need
    Buy vs Build shown side by side, not just the cheaper of the two -
    returns (best, build_cost, buy_price) instead of just `best`. Recurses
    into _unit_cost (not itself) for sub-materials, same as _unit_cost's own
    recursion - sub-material sourcing still picks whichever of buy/build is
    cheaper at each level, only this top-level type_id's own build_cost/
    buy_price are exposed separately here. Deliberately duplicates _unit_
    cost's own top-level formula rather than modifying it - this is only
    ever called once per top-level item (not recursively on itself), so the
    duplication is small and isolated, and _unit_cost's own recursive
    machinery (and its existing tests) stay completely unchanged. The
    alchemy recipe candidate (see _unit_cost) is applied to the returned
    `build_cost` the same way, so "Build" here still means the cheaper of
    the two recipes, not specifically the normal one."""
    volume = _haul_volume(type_id, cfg)
    buy = pricing.buy_price(type_id, home, jita, volume, cfg)
    activity, bp = classify_activity(type_id)
    if bp is None:
        return buy, None, buy
    blueprint_id, activity_id, product_qty = bp
    invention_per_unit = 0.0
    if activity == "Tech II":
        material_mult, _, _, chosen = _tech_ii_mods(type_id, blueprint_id, activity_id, cfg, home, jita,
                                                     selected_decryptors, t2_memo)
        job_cost_rate = _job_cost_rate("Tech II", type_id, cfg, cost_indices)
        invention_per_unit = _invention_cost_per_unit(type_id, product_qty, chosen) or 0.0
    else:
        material_mult, _, job_cost_rate = _activity_mods(activity, type_id, cfg, cost_indices, blueprint_id)
    materials = storage.get_blueprint_materials(blueprint_id, activity_id)
    material_cost = 0.0
    eiv = 0.0
    for material_id, base_qty in materials:
        m_cost = _unit_cost(material_id, cfg, home, jita, memo, selected_decryptors, t2_memo,
                             cost_indices, adjusted_prices, depth=1, alchemy_memo=alchemy_memo)
        if m_cost is None:
            return buy, None, buy
        material_cost += _unit_material_qty(base_qty, material_mult) * m_cost
        eiv += base_qty * adjusted_prices.get(material_id, 0.0)
    job_cost = eiv * job_cost_rate
    # GitHub issue #40 - see _unit_cost's own comment on this same line.
    bpc_cost_per_run = _manual_bpc_cost_per_run(type_id)
    bpc_cost_per_unit = (bpc_cost_per_run / product_qty) if bpc_cost_per_run is not None else 0.0
    build_cost = (material_cost + job_cost) / product_qty + bpc_cost_per_unit + invention_per_unit
    use_alchemy = False
    if activity == "Reaction" and cfg.alchemy_reactions_enabled:
        alchemy_cost = _alchemy_unit_cost(type_id, cfg, home, jita, memo, selected_decryptors, t2_memo,
                                           cost_indices, adjusted_prices, 0, alchemy_memo)
        if alchemy_cost is not None and alchemy_cost < build_cost:
            build_cost = alchemy_cost
            use_alchemy = True
    if alchemy_memo is not None:
        alchemy_memo[type_id] = use_alchemy
    best = build_cost if buy is None else min(buy, build_cost)
    return best, build_cost, buy


def _sell_margin(sell_price: float, build_cost: Optional[float]) -> Optional[float]:
    """Shared core of margin_home/margin_jita - (sell_price - build_cost) /
    build_cost, or None if build_cost isn't a real positive cost (gate not
    applied, falls back to the plain cost comparison - a temporary
    market-data gap shouldn't block every build outright)."""
    if build_cost is None or build_cost <= 0:
        return None
    return (sell_price - build_cost) / build_cost


def margin_home(type_id: int, build_cost: Optional[float], home: dict, cfg: ProductionConfig) -> Optional[float]:
    """Margin if you built and sold one unit of `type_id` at the C-J (home)
    sell quote right now, net of cfg.market_fees - its real opportunity-cost
    value even if it's actually consumed internally rather than resold.
    Returns None if there's no home sell quote to check against."""
    home_quote = home.get(type_id)
    if not home_quote or home_quote.sell <= 0:
        return None
    return _sell_margin(home_quote.sell * (1 - cfg.market_fees), build_cost)


def home_sell_and_profit(type_id: int, unit_cost: Optional[float], home: dict,
                         cfg: ProductionConfig) -> tuple[Optional[float], Optional[float]]:
    """(C-J sell quote, profit per unit after cfg.market_fees) for the Build
    List row drawers - the same fee rule as margin_home. Either is None when
    there is no C-J sell quote; the profit also when unit_cost is None."""
    home_quote = home.get(type_id)
    home_sell = home_quote.sell if home_quote and home_quote.sell > 0 else None
    if home_sell is None or unit_cost is None:
        return home_sell, None
    return home_sell, home_sell * (1 - cfg.market_fees) - unit_cost


def margin_jita(type_id: int, build_cost: Optional[float], jita: dict, cfg: ProductionConfig) -> Optional[float]:
    """Margin if you built and shipped one unit of `type_id` to Jita and sold
    it there right now, net of cfg.market_fees and export haul cost (the same
    haul_cost_per_m3 rate used for the reverse Jita->C-J import haul, just
    subtracted instead of added). Returns None if there's no Jita sell quote
    to check against."""
    jita_quote = pricing.reference_quote(jita.get(type_id))
    if not jita_quote or jita_quote.sell <= 0:
        return None
    export_cost = cfg.haul_cost_per_m3 * (_haul_volume(type_id, cfg) or 0)
    return _sell_margin(jita_quote.sell * (1 - cfg.market_fees) - export_cost, build_cost)


def _build_margin(type_id: int, build_cost: Optional[float], jita_target: Optional[float],
                   home: dict, jita: dict, cfg: ProductionConfig) -> Optional[float]:
    """Margin if you built and sold one unit of `type_id` right now - gates
    whether a *stock target* is worth building at all, separate from
    _expand's plain build-cheaper-than-buy sourcing comparison (that's about
    minimizing cost for something you're building anyway; this is "should you
    even bother"). A stock target with a Jita-market target (sell there) uses
    margin_jita; everything else (home-market target or pure backup/component
    stock with no direct resale) uses margin_home - see those functions' own
    docstrings for the actual pricing. Thin dispatcher, kept for
    plan_production/discover_build_candidates (both single-margin, gated by
    whether *this specific stock target* has a jita_target) - the new
    Margin page (engine.discover_ship_margins/actions.do_get_item_margin)
    computes both unconditionally instead of picking one via this gate."""
    if jita_target and jita_target > 0:
        return margin_jita(type_id, build_cost, jita, cfg)
    return margin_home(type_id, build_cost, home, cfg)


def _buy_or_build_decision(type_id: int, cfg: ProductionConfig, home: dict, jita: dict,
                            manual_overrides: dict[int, str], cost_memo: dict[int, Optional[float]],
                            bp: Optional[tuple[int, int, float]], depth: int = 0) -> str:
    """Whether to source `type_id` by buying or building it: a manual override
    (storage.manual_build_buy) if set, else whichever the modeled unit cost
    (cost_memo, populated by _unit_cost) says is cheaper - "Buy" if there's no
    blueprint or MAX_DEPTH was hit. Factored out of _expand so asset_plan's
    per-level resolution makes the exact same call (differing only in *how
    much* needs sourcing, not *whether* to build it) - the two Baulisten
    should never disagree on build-vs-buy for the same item."""
    override = manual_overrides.get(type_id)
    if override is not None:
        return override
    if bp is None or depth >= MAX_DEPTH:
        return "Buy"
    volume = _haul_volume(type_id, cfg)
    buy = pricing.buy_price(type_id, home, jita, volume, cfg)
    build_cost = cost_memo.get(type_id)
    return "Build" if (build_cost is not None and (buy is None or build_cost < buy)) else "Buy"


def _base_runs(cfg: ProductionConfig, home: dict, jita: dict, manual_overrides: dict[int, str],
                cost_memo: dict[int, Optional[float]], selected_decryptors: dict[int, str],
                t2_memo: dict[int, tuple[float, float, Optional[str]]], cost_indices: CostIndices,
                adjusted_prices: dict[int, float], stock_targets: list[tuple],
                alchemy_memo: Optional[dict[int, bool]] = None) -> dict[int, float]:
    """Pure structural run count per type_id, completely ignoring current
    stock and never buffered by overbuild: if every stock target's full
    backup+home+Jita total had to be built from absolute zero, how many runs
    of each item would that take. Used only as a *stable* sizing baseline for
    _expand_all's overbuild buffer - it must not shrink just because some
    stock happens to be on hand right now, and it must not itself compound
    level over level (see _expand_all's docstring for why a naive
    multiplicative buffer would).

    Walks breadth-first, level by level (same shape as _expand_all's real
    demand walk): demand for a type_id is pooled across every parent that
    reaches it *this round*, then rounded once with ceil(qty / product_qty).
    A type that appears again at a deeper level is handled in that later
    round separately - never merged across depths. The previous depth-first
    walk rounded once per parent edge, so a shared component claimed by N
    parents paid N separate ceils; this matches how the plan itself rounds.

    `alchemy_memo` is threaded straight into _unit_cost below and otherwise
    unused here (the buffer baseline stays sized off the normal recipe):
    this pass is the *first* thing that prices the whole tree, so its
    cost_memo entries are what every later _unit_cost call in the same plan
    returns - without this the memo would end up empty and _expand_all would
    never see an alchemy decision at all."""
    base_runs: dict[int, float] = {}
    jobs_this_level: dict[int, float] = {}
    for type_id, _type_name, backup_stock, home_market_stock, jita_market_stock in stock_targets:
        demand = backup_stock + (home_market_stock or 0.0) + (jita_market_stock or 0.0)
        if demand > 0:
            jobs_this_level[type_id] = jobs_this_level.get(type_id, 0.0) + demand

    depth = 0
    while jobs_this_level and depth < MAX_DEPTH:
        next_level: dict[int, float] = {}
        for type_id, quantity in jobs_this_level.items():
            if quantity <= 0:
                continue
            activity, bp = classify_activity(type_id)
            _unit_cost(type_id, cfg, home, jita, cost_memo, selected_decryptors, t2_memo, cost_indices,
                        adjusted_prices, 0, alchemy_memo)
            decision = _buy_or_build_decision(type_id, cfg, home, jita, manual_overrides, cost_memo, bp, depth)
            if decision == "Buy" or bp is None:
                continue
            blueprint_id, activity_id, product_qty = bp
            runs = math.ceil(quantity / product_qty)
            base_runs[type_id] = base_runs.get(type_id, 0.0) + runs
            if activity == "Tech II":
                material_mult, _, _, _ = _tech_ii_mods(type_id, blueprint_id, activity_id, cfg, home, jita,
                                                        selected_decryptors, t2_memo)
            else:
                # cost_indices (a real param of the enclosing _base_runs, not {}) so a manual
                # ME/TE override affects this sizing baseline too - see _expand_all's own
                # docstring for the same fix/reasoning; _base_runs feeds only the overbuild
                # buffer, not real demand, but should still reflect the same material_mult.
                material_mult, _, _ = _activity_mods(activity, type_id, cfg, cost_indices, blueprint_id)
            for material_id, base_qty in storage.get_blueprint_materials(blueprint_id, activity_id):
                needed = _material_qty(base_qty, material_mult, runs)
                if needed > 0:
                    next_level[material_id] = next_level.get(material_id, 0.0) + needed
        jobs_this_level = next_level
        depth += 1
    return base_runs


def _parent_base_runs_for_buffer(type_id: int, base_runs: dict[int, float], buffered_parents: set[int]) -> float:
    """The overbuild-buffer baseline to use for `type_id`'s materials *this*
    round: base_runs[type_id] (its whole-tree, stock-oblivious aggregate run
    count - see _base_runs) the *first* time type_id is processed as a
    parent across the whole call, 0.0 every later time. Mutates
    `buffered_parents` as a side effect (marks type_id buffered).

    Prevents exactly the double-counting bug _expand_all's own docstring
    describes: a widely-shared component can legitimately reappear as a
    parent in a *later* round (reached at a different BOM depth from a
    different stock target) - without this guard, that reappearance would
    read the same whole-tree aggregate fresh again and add a second full
    buffer on top of the first.

    Shared by _expand_all and plan_asset_optimized's Phase A specifically so
    the two Baulisten can never disagree on how much overbuild buffer a
    given parent contributes - confirmed real gap (2026-08-01): Asset-
    Optimized used to apply *no* buffer at all (bare gross demand only),
    which only became visible once stock was counted correctly everywhere -
    it showed far fewer Reaction jobs than the regular Bauliste for the same
    underlying data, because the regular one was still trying to build up
    cfg.component_overbuild's stock cushion and the asset-optimized one
    wasn't accounting for that goal at all."""
    if type_id in buffered_parents:
        return 0.0
    buffered_parents.add(type_id)
    return base_runs.get(type_id, 0.0)


def _expand_all(seed_missing: dict[int, float], cfg: ProductionConfig, home: dict, jita: dict,
                 manual_overrides: dict[int, str], cost_memo: dict[int, Optional[float]],
                 selected_decryptors: dict[int, str], t2_memo: dict[int, tuple[float, float, Optional[str]]],
                 manual_stock: dict[int, float], stock_used: dict[int, float],
                 base_runs: dict[int, float],
                 gross_demand: Optional[dict[int, float]] = None,
                 ignore_current_stock: bool = False,
                 component_overbuild: Optional[float] = None,
                 cost_indices: Optional[CostIndices] = None,
                 alchemy_memo: Optional[dict[int, bool]] = None,
                 byproduct_stock: Optional[dict[int, float]] = None,
                 stop_at_reactions: bool = False,
                 reaction_demand: Optional[dict[int, float]] = None,
                 reaction_buffer: Optional[dict[int, float]] = None,
                 ) -> tuple[dict[int, float], dict[tuple[int, int, int], int]]:
    """Resolves every stock target's `seed_missing` quantity into buy_totals
    ({type_id: qty}) and build_runs ({(blueprint_id, activity_id, product_type_id): runs}),
    using the buy-vs-build decisions already computed in cost_memo.

    `ignore_current_stock`, if True, treats every material's on-hand stock
    as 0 regardless of what _current_stock would actually report - used by
    plan_special_order's own `net_against_stock=False` ("from scratch")
    mode, so a special order can be priced/planned independently of
    whatever's currently sitting in the hangar. Default False preserves
    today's behavior exactly for plan_production/plan_asset_optimized, the
    only two callers this had before.

    `component_overbuild`, if given, overrides `cfg.component_overbuild` for
    the whole call - used by plan_special_order, which passes `0.0`
    explicitly (GitHub issue, confirmed with the user 2026-09-16): the
    "keep a buffer instead of being built down to exactly zero" stock
    cushion (see the buffer math below) is a standing-Bauliste concept -
    it makes sense for stock_targets, which get replenished run after run
    and benefit from never quite hitting zero, but not for a one-off order
    ("I need exactly 1 Leviathan for this order"), which has no ongoing
    replenishment to cushion at all. Default None reads cfg.component_
    overbuild exactly as before for plan_production/plan_asset_optimized -
    this parameter only exists so plan_special_order can opt out without
    mutating/copying `cfg` itself (which may be the live ConfigProxy
    singleton, not a plain dataclass instance - dataclasses.replace() would
    not work safely on it).

    `gross_demand`, if given, is mutated in place with each material's total
    *pre-stock-netting* pooled demand (this round's `target`, before
    `available`/`consumed` are subtracted), accumulated across every round -
    same shared-across-rounds accumulation shape as `buy_totals`/`build_runs`
    themselves. Used by plan_production to show what fraction of an item's
    total demand is already covered by stock (Buy List "on hand %" column) -
    seed it with each top-level stock target's own gross backup+home+Jita
    target before calling this, so a type_id that's *both* a stock target
    and a shared material downstream gets one correctly-combined total, not
    two disconnected numbers.

    Processed breadth-first, level by level (one dict of pooled per-type_id
    quantities per round) rather than depth-first per stock target/edge -
    this is required, not just a style choice: a shared material (e.g. a
    reaction input feeding a dozen different Tech II components) must be
    decided on and expanded *once*, using its *total* pooled demand, not once
    per parent edge that happens to reach it. An earlier depth-first version
    of this function got that wrong in a way that only shows up with a
    widely-shared material: it read base_runs[type_id] - `type_id`'s
    *whole-tree* aggregate base run count (from the separate, stock-oblivious
    _base_runs pass, see its docstring) - to size the overbuild buffer, but
    did so *inside* the per-edge material loop, so a material reached via N
    different parent edges got that same whole-tree buffer counted N times
    over instead of once. Pooling first (jobs_this_level) means base_runs is
    only ever read once per type_id per round.

    Each material's target = gross pooled demand (base_qty x material_mult x
    runs, summed across every parent claiming it this round) + an overbuild
    buffer (component_overbuild x base_qty x material_mult x base_runs[parent],
    summed the same way, deliberately from parents' *base* runs rather than
    their final total runs) - this avoids what a naive
    target = gross_demand * (1 + overbuild) would do: since gross_demand
    already carries the previous level's buffer, multiplying it *again* by
    (1 + overbuild) would compound the buffer exponentially with recursion
    depth ((1+overbuild)^depth) - a capital-ship BOM 4 levels deep would then
    get an 8x+ buffer instead of a flat 70%. Skipped (overbuild=0) for a
    material with a manual Build/Buy override - a manually forced Buy needs
    no build-chain buffer at all, since it's never actually built.

    `buffered_parents` guards the *other* half of that same double-counting
    risk: pooling within a round (see above) only dedupes N parent *edges*
    reaching a material in the *same* round - a widely-shared component (e.g.
    a common Tech I part several different Tech II stock targets all need,
    at different tree depths) can still legitimately show up as a parent
    again in a *later* round once its own upstream demand has been pooled
    and resolved. Without this guard, that reappearance would read
    base_runs[type_id] - the *whole-tree* aggregate - fresh again and add a
    second full buffer on top of the first (confirmed real bug: reproduced
    with a 2-stock-target/shared-component BOM where a raw material ended up
    ~20% too high from exactly one duplicate buffer application; with
    hundreds of real stock targets sharing common minerals/components across
    many depths, this compounds far worse - the reported case landed in the
    billions of units for a base mineral). Each type_id's buffer is
    contributed at most once, the *first* round it's processed as a parent -
    every later round still pools its (correctly cascading) gross demand,
    just with buffer=0.

    `stock_used` is a running ledger (seeded by the caller for
    top-level stock targets, mutated here for everything below them) so a
    component needed by two different branches doesn't have the same
    physical stock counted against both of them.

    `cost_indices`, if given, is threaded into each material_mult's own
    _activity_mods call below (confirmed real bug, 2026-09-16: this used to
    always pass {} instead, so a manual per-blueprint ME/TE override - which
    lives inside this same dict, see CostIndices' own comment - silently had
    zero effect on the actual material quantities a plan computes, only on
    cost estimates elsewhere that never drove real demand). Defaults to None
    (treated as {}) for callers that genuinely have no live cost_indices to
    offer (this function's own tests included) - job_cost_rate itself still
    isn't needed here (only material_mult drives sub-material quantities),
    so a missing/empty cost_indices still falls back cleanly to the flat
    baseline, same as before.

    `alchemy_memo` (populated by _unit_cost, see its own docstring) switches
    a Reaction product whose alchemy recipe won the cost comparison over to
    that recipe for real: the queued job becomes the "Unrefined X" formula's
    own (blueprint_id, activity_id, unrefined_type_id) and its run count is
    sized off how much X one run actually recovers after reprocessing, not
    off the normal recipe's product_qty. classify_activity/storage.
    get_blueprint_for_product always return the *normal* recipe, so this
    substitution can only happen here, not upstream.

    `byproduct_stock` ({type_id: qty}) is overlay stock that nets against
    demand exactly like real on-hand stock does - the alchemy byproducts a
    provisional first pass established this plan will produce (see
    plan_production's two-pass call). Unlike `_current_stock` it is *not*
    suppressed by `ignore_current_stock`: it isn't stock sitting in a hangar
    today, it's output this very plan generates.

    `stop_at_reactions` (docs/REACTION_CAPACITY_PLAN.md phase 3): when True,
    Reaction products are not expanded. Their **gross** pooled target
    (overbuild-buffered, *before* stock netting) is accumulated into
    `reaction_demand` at the next_level netting step — the capacity solver
    owns all on_hand/incoming netting for reaction products (live bug:
    netting here and again in ``build_window`` zeroed demand). A manual Buy
    still nets and goes to buy_totals (D6). Stock netting above the boundary
    is unchanged. Default False preserves today's behaviour exactly when
    `reaction_capacity_enabled` is off.

    `reaction_buffer`, if given, receives the overbuild-buffer share of each
    `reaction_demand` entry (D9 revised 2026-11-02): the capacity solver fills
    that share only with its own jobs and never buys a reaction product for
    it."""
    effective_overbuild = cfg.component_overbuild if component_overbuild is None else component_overbuild
    cost_indices = cost_indices or {}
    alchemy_memo = alchemy_memo or {}
    byproduct_stock = byproduct_stock or {}
    buy_totals: dict[int, float] = {}
    build_runs: dict[tuple[int, int, int], int] = {}
    buffered_parents: set[int] = set()

    jobs_this_level: dict[int, float] = {tid: q for tid, q in seed_missing.items() if q > 0}
    depth = 0
    while jobs_this_level and depth < MAX_DEPTH:
        next_level: dict[int, float] = {}
        next_level_buffer: dict[int, float] = {}

        for type_id, quantity in jobs_this_level.items():
            activity, bp = classify_activity(type_id)
            # Capacity solver owns every Reaction product except a manual Buy
            # (D6 / D7). Non-manual "Buy because cheaper" still goes to the
            # solver so it can trade slot time against purchase cost (D4).
            if stop_at_reactions and activity == "Reaction" and bp is not None:
                if manual_overrides.get(type_id) == "Buy":
                    buy_totals[type_id] = buy_totals.get(type_id, 0) + quantity
                elif reaction_demand is not None:
                    reaction_demand[type_id] = reaction_demand.get(type_id, 0.0) + quantity
                continue

            decision = _buy_or_build_decision(type_id, cfg, home, jita, manual_overrides, cost_memo, bp, depth)
            if decision == "Buy" or bp is None:
                buy_totals[type_id] = buy_totals.get(type_id, 0) + quantity
                continue

            alchemy = _alchemy_yield(type_id, cost_indices) if alchemy_memo.get(type_id) else None
            if alchemy is not None:
                (blueprint_id, activity_id, _), job_product_type_id, reprocessed = alchemy
                runs = math.ceil(quantity / reprocessed[type_id])
            else:
                blueprint_id, activity_id, product_qty = bp
                job_product_type_id = type_id
                runs = math.ceil(quantity / product_qty)
            key = (blueprint_id, activity_id, job_product_type_id)
            build_runs[key] = build_runs.get(key, 0) + runs

            if alchemy is not None:
                material_mult, _, _ = _activity_mods("Reaction", job_product_type_id, cfg, cost_indices, blueprint_id)
            elif activity == "Tech II":
                material_mult, _, _, _ = _tech_ii_mods(type_id, blueprint_id, activity_id, cfg, home, jita,
                                                        selected_decryptors, t2_memo)
            else:
                # job_cost_rate isn't needed here (only material_mult drives sub-material
                # quantities) - cost_indices is passed anyway (not {}) so a manual ME/TE
                # override (see this function's own docstring) still reaches material_mult.
                material_mult, _, _ = _activity_mods(activity, type_id, cfg, cost_indices, blueprint_id)
            parent_base_runs = _parent_base_runs_for_buffer(type_id, base_runs, buffered_parents)
            for material_id, base_qty in storage.get_blueprint_materials(blueprint_id, activity_id):
                gross_needed = _material_qty(base_qty, material_mult, runs)
                if gross_needed <= 0:
                    continue
                overbuild = 0.0 if material_id in manual_overrides else effective_overbuild
                buffer = overbuild * base_qty * material_mult * parent_base_runs
                next_level[material_id] = next_level.get(material_id, 0.0) + gross_needed + buffer
                if buffer > 0:
                    next_level_buffer[material_id] = next_level_buffer.get(material_id, 0.0) + buffer

        jobs_this_level = {}
        for material_id, target in next_level.items():
            if target <= 0:
                continue
            if gross_demand is not None:
                gross_demand[material_id] = gross_demand.get(material_id, 0.0) + target
            m_activity, m_bp = classify_activity(material_id)
            # Capacity boundary: solver nets reaction stock once. Pass the
            # gross target and do not touch stock_used (except manual Buy).
            if (stop_at_reactions and reaction_demand is not None
                    and m_activity == "Reaction" and m_bp is not None
                    and manual_overrides.get(material_id) != "Buy"):
                reaction_demand[material_id] = reaction_demand.get(material_id, 0.0) + target
                buffered = next_level_buffer.get(material_id, 0.0)
                if reaction_buffer is not None and buffered > 0:
                    reaction_buffer[material_id] = reaction_buffer.get(material_id, 0.0) + buffered
                continue
            on_hand = 0.0 if ignore_current_stock else _current_stock(material_id, manual_stock, cfg, m_bp)
            available = max(0.0, on_hand + byproduct_stock.get(material_id, 0.0) - stock_used.get(material_id, 0.0))
            consumed = min(target, available)
            stock_used[material_id] = stock_used.get(material_id, 0.0) + consumed
            net_needed = target - consumed
            if net_needed > 0:
                jobs_this_level[material_id] = jobs_this_level.get(material_id, 0.0) + net_needed

        depth += 1

    return buy_totals, build_runs


def invalidate_production_locations_cache() -> None:
    """No-op kept for callers still wired up to invalidate a per-location
    cache (Logistik tab category-location changes, home_location_id Settings
    changes) - _current_stock no longer caches a curated location list at
    all (see its docstring for why), so there's nothing left to invalidate.
    Safe/cheap to keep calling from those call sites rather than ripping the
    invalidation calls out too."""


# Third caching shape (see CLAUDE.md's Caching pattern section): a single
# lock guarding a small process-wide dict, plus explicit invalidation from
# the one write path that can make it stale - same shape _discover_cache/
# invalidate_discover_cache already use just above, for the same reason.
# Not a TTL cache: _current_stock/_stock_on_hand/_total_missing call
# shared_production_owner_ids once per type_id from inside a demand loop
# (Logistik, invention needs, Buy/Build) that can run over hundreds of
# materials in one request - an indexed SELECT on esi_sharing is cheap
# once, not hundreds of times per request. A TTL would let a just-toggled
# Characters-page sharing row keep leaking into/out of Production's stock
# figures for the rest of the window; explicit invalidation on the one
# write path (esi_data.actions.do_set_sharing) does not have that gap.
_owner_ids_cache: dict[tuple[Optional[str], str], tuple[list[int], list[int]]] = {}
_owner_ids_cache_lock = threading.Lock()


def shared_production_owner_ids(data_kind: str) -> tuple[list[int], list[int]]:
    """(shared character ids, shared corporation ids) this tenant has
    currently shared with Production for `data_kind` - docs/ESI_ACCESS_PLAN.md
    Known gap 3. Production reads the shared snapshot tables
    (character_assets/corp_assets, character_industry_jobs/corp_industry_jobs,
    character_blueprints/corp_blueprints, character_sell_orders) directly
    via storage.py's own SQL rather than through the fail-closed accessor
    (`esi_data.access.read_esi`) - the accessor loads every matching row into
    Python, and several of these reads run once per type_id inside a demand
    loop (Logistik, invention needs), where that would be a real performance
    regression. This resolves the same sharing rows the accessor itself
    would check and hands storage.py's `owner_character_ids`/
    `owner_corporation_ids` filter the ids to restrict the SQL to.

    Exported (not `_`-prefixed) since production/actions.py and
    production/jobs.py call it too - every direct reader of those tables
    lives in the `production` package, not just this module. Cached per
    (tenant_id, data_kind) - see the cache's own comment just above for
    why this needs explicit invalidation rather than a TTL."""
    tenant_id = storage.get_current_tenant()
    key = (tenant_id, data_kind)
    with _owner_ids_cache_lock:
        cached = _owner_ids_cache.get(key)
    if cached is not None:
        return cached
    from ..esi_data.access import shared_owner_ids
    result = (
        shared_owner_ids(data_kind, "production", "character"),
        shared_owner_ids(data_kind, "production", "corporation"),
    )
    with _owner_ids_cache_lock:
        _owner_ids_cache[key] = result
    return result


# (tenant_id, excluded system ids) -> (cached_at, location ids). Short TTL plus
# explicit invalidation on a Settings save: newly resolved structures (the
# location resolver runs after every ESI sync) show up within a minute.
_excluded_locations_cache: dict[tuple[Optional[str], tuple[int, ...]], tuple[float, list[int]]] = {}
_excluded_locations_lock = threading.Lock()
_EXCLUDED_LOCATIONS_TTL_SECONDS = 60.0


def production_excluded_location_ids(cfg: ProductionConfig = PRODUCTION_CONFIG) -> Optional[list[int]]:
    """Location ids inside ProductionConfig.excluded_system_ids (stations,
    structures, Offices/containers there, the system itself), or None when no
    system is excluded. Every Production stock/blueprint/job read passes this
    as `exclude_location_ids`, so stock in an excluded system does not exist
    for Production."""
    systems = tuple(sorted({int(s) for s in (cfg.excluded_system_ids or ()) if s}))
    if not systems:
        return None
    key = (storage.get_current_tenant(), systems)
    now = time.time()
    with _excluded_locations_lock:
        cached = _excluded_locations_cache.get(key)
        if cached is not None and now - cached[0] < _EXCLUDED_LOCATIONS_TTL_SECONDS:
            return cached[1]
    ids = storage.location_ids_in_systems(list(systems))
    with _excluded_locations_lock:
        _excluded_locations_cache[key] = (now, ids)
    return ids


def production_excluded_kwargs(cfg: Optional[ProductionConfig] = None) -> dict:
    """`{"exclude_location_ids": ids}` for a storage reader whose filter is
    optional (manual stock, manual blueprints, manual jobs), or `{}` when no
    system is excluded, so those calls stay exactly as before then."""
    ids = production_excluded_location_ids() if cfg is None else production_excluded_location_ids(cfg)
    return {"exclude_location_ids": ids} if ids else {}


def _excluded_reads_key(cfg: ProductionConfig = PRODUCTION_CONFIG) -> tuple:
    """The excluded systems as a memo key: planner_reads bags that hold
    filtered values carry it, so a value read under one set of excluded
    systems is never served under another."""
    return tuple(sorted({int(s) for s in (cfg.excluded_system_ids or ()) if s}))


def production_excluded_hangar():
    """The Doctrine strategic reserve hangar, or None: its contents do not exist
    for Production (GitHub issue #418, doctrine/reserve.py). Lazy import:
    doctrine.engine imports this module."""
    from ..doctrine.reserve import active_hangar
    return active_hangar()


def invalidate_excluded_locations_cache() -> None:
    with _excluded_locations_lock:
        _excluded_locations_cache.clear()


def invalidate_shared_production_owner_ids_cache(all_tenants: bool = False) -> None:
    """Called from esi_data.actions.do_set_sharing - the one write path
    that can change what shared_production_owner_ids returns. `all_tenants`
    mirrors invalidate_discover_cache's own flag (tests, a process-wide
    reset); the per-tenant case drops every data_kind for the current
    tenant, since one sharing toggle can be for any of assets/industry_jobs/
    blueprints/market_orders and this cache is cheap enough to just refetch
    on the next call either way."""
    with _owner_ids_cache_lock:
        if all_tenants:
            _owner_ids_cache.clear()
            return
        tenant_id = storage.get_current_tenant()
        for key in [k for k in _owner_ids_cache if k[0] == tenant_id]:
            _owner_ids_cache.pop(key, None)


# ---------------------------------------------------------------- planner_reads
# Per-run memo of the DB raw values the planners hit once per type (owned
# BPO ME/TE, all-locations ESI stock, incoming jobs, packaged volume, manual
# BPC cost). Not a TTL cache: results live only inside the contextmanager and
# disappear when the run ends, so a sync / manual edit / settings change is
# visible on the next call. Nested planner_reads() reuses the outer scope.
# Never memoize a value the planer has already consumed (stock_used /
# _ReadinessLedger) - only the raw DB figure.
_planner_reads_var: contextvars.ContextVar[Optional["_PlannerReads"]] = contextvars.ContextVar(
    "planner_reads", default=None)
storage.register_thread_local_contextvar(_planner_reads_var, None)


class _PlannerReads:
    """Mutable per-run bags. Keys include every filter that changes the
    result (flags, exclude_intake, owners are resolved once into the value)."""

    def __init__(self) -> None:
        self.tenant_id = storage.get_current_tenant()
        # Keyed (excluded systems, type_id): every value below is read with
        # Production's excluded-system filter (_excluded_reads_key).
        self.bpo_me_te: dict[tuple, Optional[tuple[int, int]]] = {}
        self.esi_incoming: dict[tuple, dict[str, float]] = {}
        self.manual_incoming: dict[tuple, float] = {}
        self.haul_volume: dict[int, Optional[float]] = {}
        self.bpc_cost: dict[int, Optional[float]] = {}
        # (allowed_flags_tuple_or_None, exclude_intake_or_None) -> {type_id: qty}
        self.esi_stock_all: dict[tuple, dict[int, float]] = {}
        # Whole-table totals per type (own listings, manual listings, manual
        # stock per location, blueprint copies), loaded on first use: these
        # tables are small, so one GROUP BY replaces one query per type.
        self.totals: dict[tuple, dict] = {}
        # (flags, exclude_intake, location_id, excluded systems) -> {type_id: qty}
        # for the types known from prefetch.
        self.esi_stock_at: dict[tuple, dict[int, float]] = {}
        self.known_type_ids: dict[int, None] = {}

    def total(self, key: tuple, type_id: int, load, default=0.0):
        """`load()` returns {type_id: value} for the whole table; a type
        without a row gets `default`."""
        per_type = self.totals.get(key)
        if per_type is None:
            per_type = self.totals[key] = load()
        return per_type.get(type_id, default)

    def _same_tenant(self) -> bool:
        return storage.get_current_tenant() == self.tenant_id

    def prefetch(self, type_ids: Iterable[int], cfg: ProductionConfig,
                 blueprint_type_ids: Optional[Iterable[int]] = None) -> None:
        """One bulk load for every known type. Safe to call more than once;
        already-filled keys are left alone. Types discovered later in the
        run still fall through to the single-id readers (which then memoize).
        No ambient tenant (unit tests that monkeypatch the readers): skip
        the bulk DB load; memoization on miss still works for whatever the
        monkeypatched single-id path returns."""
        if not self._same_tenant() or self.tenant_id is None:
            return
        ids = list(dict.fromkeys(int(t) for t in type_ids))
        if not ids:
            return
        self.known_type_ids.update(dict.fromkeys(ids))
        bp_ids = list(dict.fromkeys(int(t) for t in (blueprint_type_ids or ())))
        if not bp_ids:
            # Every product's blueprint (if any) - cheap via the recipe cache.
            for tid in ids:
                bp = storage.get_blueprint_for_product(tid)
                if bp is not None:
                    bp_ids.append(int(bp[0]))
            bp_ids = list(dict.fromkeys(bp_ids))

        char_bp, corp_bp = shared_production_owner_ids("blueprints")
        excluded = production_excluded_location_ids()
        ex_key = _excluded_reads_key()
        hangar = production_excluded_hangar()
        need_bp = [t for t in bp_ids if (ex_key, t) not in self.bpo_me_te]
        if need_bp:
            esi_map = storage.get_owned_bpo_best_me_te_bulk(
                need_bp, owner_character_ids=char_bp, owner_corporation_ids=corp_bp,
                exclude_location_ids=excluded, exclude_hangar=hangar)
            manual_map = storage.manual_bpo_best_me_te_bulk(need_bp, **production_excluded_kwargs())
            for tid in need_bp:
                esi = esi_map.get(tid)
                manual = manual_map.get(tid)
                if esi is None and manual is None:
                    self.bpo_me_te[(ex_key, tid)] = None
                else:
                    esi_me, esi_te = esi or (0, 0)
                    man_me, man_te = manual or (0, 0)
                    self.bpo_me_te[(ex_key, tid)] = (max(esi_me, man_me), max(esi_te, man_te))

        char_jobs, corp_jobs = shared_production_owner_ids("industry_jobs")
        for tid, val in storage.esi_incoming_industry_qty_bulk(
                ids, owner_character_ids=char_jobs, owner_corporation_ids=corp_jobs,
                exclude_location_ids=excluded).items():
            self.esi_incoming.setdefault((ex_key, tid), val)
        for tid, val in storage.manual_incoming_qty_bulk(ids, **production_excluded_kwargs()).items():
            self.manual_incoming.setdefault((ex_key, tid), val)

        char_assets, corp_assets = shared_production_owner_ids("assets")
        flags = tuple(cfg.stock_hangar_flags) if cfg.stock_hangar_flags else None
        stock_key = (flags, cfg.home_location_id)
        if stock_key not in self.esi_stock_all:
            self.esi_stock_all[stock_key] = {}
        bag = self.esi_stock_all[stock_key]
        need_stock = [t for t in ids if t not in bag]
        if need_stock:
            bag.update(storage.esi_stock_at_location_bulk(
                need_stock, None,
                allowed_flags=cfg.stock_hangar_flags or None,
                exclude_intake_at_location_id=cfg.home_location_id,
                owner_character_ids=char_assets, owner_corporation_ids=corp_assets,
                exclude_location_ids=excluded, exclude_hangar=hangar))
            for tid in need_stock:
                bag.setdefault(tid, 0.0)

        for tid, val in storage.get_manual_blueprint_copy_cost_per_run_bulk(ids).items():
            self.bpc_cost.setdefault(tid, val)

        # Haul volumes from SDE + already-cached packaged volumes only.
        # Types that still need a live ESI packaged lookup stay unset so the
        # first _haul_volume call takes the real path (and memos the result).
        packaged = storage.get_cached_packaged_volumes_bulk(ids)
        cats = storage.prefetch_type_categories(ids)
        from ..esi_client import _SHIP_CATEGORY_ID, _MODULE_CATEGORY_ID
        for tid in ids:
            if tid in self.haul_volume:
                continue
            sde = storage.get_sde_type(tid)
            if sde is None:
                self.haul_volume[tid] = None
                continue
            vol = sde[3]
            cat = cats.get(tid)
            if cat not in (_SHIP_CATEGORY_ID, _MODULE_CATEGORY_ID):
                self.haul_volume[tid] = vol
            elif tid in packaged:
                self.haul_volume[tid] = packaged[tid]
            # else: leave unset for a later ESI/fallback resolve


@contextmanager
def planner_reads():
    """Open a per-run read memo. Nested calls reuse the outer scope."""
    existing = _planner_reads_var.get()
    if existing is not None:
        yield existing
        return
    scope = _PlannerReads()
    token = _planner_reads_var.set(scope)
    try:
        yield scope
    finally:
        _planner_reads_var.reset(token)


def with_planner_reads(fn):
    """Decorator form of planner_reads - wrap a planner entry point."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with planner_reads():
            return fn(*args, **kwargs)
    return wrapper


def _active_planner_reads() -> Optional[_PlannerReads]:
    scope = _planner_reads_var.get()
    if scope is None or not scope._same_tenant():
        return None
    return scope


def _bulk_reads() -> Optional[_PlannerReads]:
    """The active scope if it may read the database in bulk. None without an
    ambient tenant (unit tests that monkeypatch the single-id readers)."""
    scope = _active_planner_reads()
    return scope if scope is not None and scope.tenant_id is not None else None


def _prefetch_planner_reads(type_ids: Iterable[int], cfg: ProductionConfig,
                            blueprint_type_ids: Optional[Iterable[int]] = None) -> None:
    scope = _active_planner_reads()
    if scope is not None:
        scope.prefetch(type_ids, cfg, blueprint_type_ids)


# Thin wrappers around the storage.py readers Known gap 3 names - each
# resolves shared_production_owner_ids for the right data_kind (cached, see
# above) and forwards every other argument unchanged. Every direct call to
# the underlying storage.py function from this module goes through one of
# these instead, so a call site cannot accidentally read unfiltered.
def _stock_at_location(type_id: int, location_id: Optional[int], **kwargs) -> float:
    """docs/MANUAL_TRACKING_PLAN.md phase 3 (decision 6): manual stock is
    only added here when `location_id` is an actual location - callers that
    pass None (_current_stock/_stock_on_hand's own "every location" scan via
    manual_stock.get(type_id, 0), fed by storage.load_manual_stock's
    all-locations total) already have manual stock folded into their own
    total a different way, so adding it here too would double-count it.
    This is what actually lets Logistics/Invention (both of which call this
    with a real location_id) see manual stock at their own specific
    location - they never go through _current_stock/_stock_on_hand at all."""
    # All-locations ESI stock (location_id=None) is the hot path for the
    # planners; memoize the raw ESI figure inside planner_reads. Manual stock
    # is never added on this branch (see docstring), so the memo is ESI-only.
    if location_id is None:
        scope = _active_planner_reads()
        if scope is not None:
            flags = kwargs.get("allowed_flags")
            flags_key = tuple(flags) if flags else None
            stock_key = (flags_key, kwargs.get("exclude_intake_at_location_id"))
            bag = scope.esi_stock_all.get(stock_key)
            if bag is not None and type_id in bag:
                return bag[type_id]
            char_ids, corp_ids = shared_production_owner_ids("assets")
            total = storage.esi_stock_at_location(
                type_id, None, owner_character_ids=char_ids, owner_corporation_ids=corp_ids,
                exclude_location_ids=production_excluded_location_ids(),
                exclude_hangar=production_excluded_hangar(), **kwargs)
            scope.esi_stock_all.setdefault(stock_key, {})[type_id] = total
            return total
    else:
        scope = _bulk_reads()
        if scope is not None and type_id in scope.known_type_ids:
            return (_known_esi_stock_at(scope, type_id, location_id, **kwargs)
                    + _manual_stock_at(type_id, location_id))
    char_ids, corp_ids = shared_production_owner_ids("assets")
    total = storage.esi_stock_at_location(
        type_id, location_id, owner_character_ids=char_ids, owner_corporation_ids=corp_ids,
        exclude_location_ids=production_excluded_location_ids(), exclude_hangar=production_excluded_hangar(),
        **kwargs)
    if location_id is not None:
        total += _manual_stock_at(type_id, location_id)
    return total


def _known_esi_stock_at(scope: _PlannerReads, type_id: int, location_id: int, *,
                        allowed_flags: Optional[tuple[str, ...]] = None,
                        exclude_intake_at_location_id: Optional[int] = None) -> float:
    """ESI stock at one location, read for all of the run's known types at once."""
    key = (tuple(allowed_flags) if allowed_flags else None, exclude_intake_at_location_id,
           location_id, _excluded_reads_key())
    bag = scope.esi_stock_at.setdefault(key, {})
    if type_id not in bag:
        char_ids, corp_ids = shared_production_owner_ids("assets")
        bag.update(storage.esi_stock_at_location_bulk(
            [t for t in scope.known_type_ids if t not in bag], location_id, allowed_flags=allowed_flags or None,
            exclude_intake_at_location_id=exclude_intake_at_location_id,
            owner_character_ids=char_ids, owner_corporation_ids=corp_ids,
            exclude_location_ids=production_excluded_location_ids(),
            exclude_hangar=production_excluded_hangar()))
    return bag[type_id]


def _manual_stock_at(type_id: int, location_id: int) -> float:
    scope = _bulk_reads()
    if scope is None:
        return storage.manual_stock_at_location(type_id, location_id)
    return scope.total(("manual_stock", location_id), type_id,
                       lambda: storage.manual_stock_at_location_by_type(location_id))


def _manual_listed_qty(type_id: int, market: str) -> float:
    """docs/MANUAL_TRACKING_PLAN.md phase 7, decision 7."""
    scope = _bulk_reads()
    if scope is None:
        return storage.manual_listed_stock_qty(type_id, market)
    return scope.total(("manual_listed", market), type_id,
                       lambda: storage.manual_listed_stock_by_type(market))


def _stock_lookup(type_ids, exclude_intake_at_location_id: Optional[int] = None):
    """Returns `lookup(type_id, location_id) -> float`, same figure as
    _stock_at_location(type_id, location_id, exclude_intake_at_location_id=...)
    but read in bulk: the first lookup for a location loads every type in
    `type_ids` for it (one GROUP BY per asset table plus one manual-stock
    query), later lookups for that location are dict reads. Query count
    depends on the number of locations touched, never on the number of
    types. Owners, excluded systems and the excluded hangar are resolved once,
    on first use (a call with no lookups reads nothing). The loaded maps are
    never handed out or mutated: callers decrement their own copies.
    Used by logistics_status and distribution_recommendations only."""
    unique = list(dict.fromkeys(type_ids))
    cache: dict[Optional[int], dict[int, float]] = {}
    filters: dict = {}

    def lookup(type_id: int, location_id: Optional[int]) -> float:
        per_location = cache.get(location_id)
        if per_location is None:
            if not filters:
                char_ids, corp_ids = shared_production_owner_ids("assets")
                filters.update(
                    owner_character_ids=char_ids, owner_corporation_ids=corp_ids,
                    exclude_location_ids=production_excluded_location_ids(),
                    exclude_hangar=production_excluded_hangar())
            esi = storage.esi_stock_at_location_bulk(
                unique, location_id, exclude_intake_at_location_id=exclude_intake_at_location_id, **filters)
            manual = storage.manual_stock_at_location_bulk(unique, location_id) if location_id is not None else {}
            per_location = {tid: esi.get(tid, 0.0) + manual.get(tid, 0.0) for tid in unique}
            cache[location_id] = per_location
        if type_id not in per_location:
            return _stock_at_location(
                type_id, location_id, exclude_intake_at_location_id=exclude_intake_at_location_id)
        return per_location[type_id]

    return lookup


def _stock_holders_lookup(type_ids):
    """Returns `holders(type_id) -> list[int]`: every location that holds
    stock of that type (ESI assets by resolved_location_id plus manual stock
    with a known location), for the Logistics pull chain's last stop. One
    by-location read per source for all of `type_ids`, on the first call
    only (a lookup that is never called reads nothing). Same owner, excluded
    system and excluded hangar filters as _stock_lookup. How much a holder
    has is left to _stock_lookup, so the figures match the other stops."""
    unique = list(dict.fromkeys(type_ids))
    holders_of: dict[int, list[int]] = {}
    loaded: list[bool] = []

    def holders(type_id: int) -> list[int]:
        if not loaded:
            loaded.append(True)
            char_ids, corp_ids = shared_production_owner_ids("assets")
            excluded = set(production_excluded_location_ids() or ())
            esi = storage.esi_stock_by_location_bulk(
                unique, owner_character_ids=char_ids, owner_corporation_ids=corp_ids,
                exclude_location_ids=sorted(excluded) or None,
                exclude_hangar=production_excluded_hangar())
            manual = storage.manual_stock_by_location_bulk(unique)
            for tid in unique:
                locations = {loc for loc, qty in esi.get(tid, {}).items() if qty > 0}
                # Manual stock without a location (0) cannot be fetched from anywhere.
                locations |= {loc for loc, qty in manual.get(tid, {}).items()
                              if loc and qty > 0 and loc not in excluded}
                holders_of[tid] = sorted(locations)
        return holders_of.get(type_id, [])

    return holders


def _sell_order_qty_at_location(type_id: int, location_id: int) -> float:
    char_ids, corp_ids = shared_production_owner_ids("market_orders")
    scope = _bulk_reads()
    if scope is not None:
        return scope.total(("orders_at", location_id), type_id, lambda: storage.sell_order_qty_by_type(
            location_id=location_id, owner_character_ids=char_ids, owner_corporation_ids=corp_ids))
    return storage.sell_order_qty_at_location(
        type_id, location_id, owner_character_ids=char_ids, owner_corporation_ids=corp_ids)


def _listing_region_id(cfg: ProductionConfig) -> int:
    """Region whose own sell orders count as "listed at the hub" for market
    status / shortfall. ALL_HUBS (0) is not a region: listings are not
    buying, so Jita stays the reference (#222)."""
    return JITA_REGION_ID if cfg.hub_region_id == hubs.ALL_HUBS else cfg.hub_region_id


def _sell_order_qty_in_region(type_id: int, region_id: int) -> float:
    char_ids, corp_ids = shared_production_owner_ids("market_orders")
    scope = _bulk_reads()
    if scope is not None:
        return scope.total(("orders_in", region_id), type_id, lambda: storage.sell_order_qty_by_type(
            region_id=region_id, owner_character_ids=char_ids, owner_corporation_ids=corp_ids))
    return storage.sell_order_qty_in_region(
        type_id, region_id, owner_character_ids=char_ids, owner_corporation_ids=corp_ids)


def _owned_bpo_best_me_te(blueprint_type_id: int) -> Optional[tuple[int, int]]:
    """docs/MANUAL_TRACKING_PLAN.md phase 5: ME and TE each independently
    take the max of the ESI-synced value and the manually-registered one
    (decision 1) - not a max of the *pair*, so a manual ME10 entry still
    lifts ME even if the ESI-owned BPO's own TE happens to be higher."""
    scope = _active_planner_reads()
    memo_key = (_excluded_reads_key(), blueprint_type_id)
    if scope is not None and memo_key in scope.bpo_me_te:
        return scope.bpo_me_te[memo_key]
    char_ids, corp_ids = shared_production_owner_ids("blueprints")
    excluded = production_excluded_location_ids()
    esi = storage.get_owned_bpo_best_me_te(
        blueprint_type_id, owner_character_ids=char_ids, owner_corporation_ids=corp_ids,
        exclude_location_ids=excluded, exclude_hangar=production_excluded_hangar())
    manual = storage.manual_bpo_best_me_te(blueprint_type_id, **production_excluded_kwargs())
    if esi is None and manual is None:
        result = None
    else:
        esi_me, esi_te = esi or (0, 0)
        manual_me, manual_te = manual or (0, 0)
        result = (max(esi_me, manual_me), max(esi_te, manual_te))
    if scope is not None:
        scope.bpo_me_te[memo_key] = result
    return result


def _available_blueprint_copies(type_id: int, location_id: Optional[int]) -> float:
    char_ids, corp_ids = shared_production_owner_ids("blueprints")
    excluded = production_excluded_location_ids()
    scope = _bulk_reads() if location_id is None else None
    if scope is not None:
        ex_key = _excluded_reads_key()
        return (scope.total(("copies", ex_key), type_id, lambda: storage.available_blueprint_copies_by_type(
                    owner_character_ids=char_ids, owner_corporation_ids=corp_ids,
                    exclude_location_ids=excluded, exclude_hangar=production_excluded_hangar()))
                + scope.total(("manual_copies", ex_key), type_id,
                              lambda: storage.manual_bpc_runs_by_type(**production_excluded_kwargs())))
    esi_copies = storage.available_blueprint_copies(
        type_id, location_id, owner_character_ids=char_ids, owner_corporation_ids=corp_ids,
        exclude_location_ids=excluded, exclude_hangar=production_excluded_hangar())
    return esi_copies + storage.manual_bpc_runs(type_id, location_id, **production_excluded_kwargs())


def _has_bpo_at_location(type_id: int, location_id: int) -> bool:
    char_ids, corp_ids = shared_production_owner_ids("blueprints")
    return storage.has_bpo_at_location(
        type_id, location_id, owner_character_ids=char_ids, owner_corporation_ids=corp_ids,
        exclude_hangar=production_excluded_hangar(),
    ) or storage.manual_has_bpo_at_location(type_id, location_id)


def _invention_bpc_runs_in_progress(t2_blueprint_id: int, chosen: InventionResult) -> int:
    """Expected T2 BPC runs from invention jobs still running for this T2
    blueprint: expected successes (ESI's per-job probability) x the row's
    chosen output_runs. ESI does not report which decryptor a job used, so
    runs per BPC assume the decryptor this row recommends (decided with the
    user 2026-10-04 - inferring it from the probability is ambiguous:
    Symmetry and no decryptor share the same x1.0 chance)."""
    char_ids, corp_ids = shared_production_owner_ids("industry_jobs")
    # Copies delivered into an excluded system do not exist for Production.
    excluded = production_excluded_location_ids()
    scope = _bulk_reads()
    ex_key = _excluded_reads_key()
    if scope is not None:
        known, unknown_runs = scope.total(
            ("inventions", ex_key), t2_blueprint_id, lambda: storage.esi_expected_invention_successes_by_type(
                owner_character_ids=char_ids, owner_corporation_ids=corp_ids,
                exclude_location_ids=excluded), default=(0.0, 0.0))
        successes = known + unknown_runs * chosen.probability
    else:
        successes = storage.esi_expected_invention_successes(
            t2_blueprint_id, chosen.probability,
            owner_character_ids=char_ids, owner_corporation_ids=corp_ids,
            exclude_location_ids=excluded)
    # Delivered inventions whose copies the (rarely synced) blueprint
    # snapshot does not show yet still count; their successes are known.
    lag_chars, lag_corps = _owners_sharing_both("industry_jobs", "blueprints")
    if scope is not None and (lag_chars or lag_corps):
        successes += scope.total(
            ("delivered_inventions", ex_key), t2_blueprint_id,
            lambda: storage.delivered_inventions_after_blueprints_by_type(
                owner_character_ids=lag_chars, owner_corporation_ids=lag_corps, exclude_location_ids=excluded))
    elif lag_chars or lag_corps:
        successes += storage.delivered_inventions_after_blueprints(
            t2_blueprint_id, owner_character_ids=lag_chars, owner_corporation_ids=lag_corps,
            exclude_location_ids=excluded)
    return int(round(successes * chosen.output_runs))


# Asset lag (jobs fresher than assets/blueprints). Cached per tenant and
# keyed on the newest esi_freshness attempt, so a sync that changes either
# snapshot is seen on the next read; within _ASSET_LAG_RECHECK_SECONDS even
# that check is skipped (the planners call _current_stock once per type).
_ASSET_LAG_RECHECK_SECONDS = 2.0
_asset_lag_cache: dict[Optional[str], tuple[float, object, tuple[dict, dict]]] = {}
_asset_lag_lock = threading.Lock()


def invalidate_asset_lag_cache(all_tenants: bool = False) -> None:
    with _asset_lag_lock:
        if all_tenants:
            _asset_lag_cache.clear()
        else:
            _asset_lag_cache.pop(storage.get_current_tenant(), None)


def _owners_sharing_both(first_kind: str, second_kind: str) -> tuple[list[int], list[int]]:
    """Owners shared with Production for both kinds: a job's output only ever
    shows up in stock when the same owner's assets are read too."""
    a_chars, a_corps = shared_production_owner_ids(first_kind)
    b_chars, b_corps = shared_production_owner_ids(second_kind)
    # None is "unfiltered" (only unit tests resolve no sharing); the lag
    # correction is then skipped rather than applied to every owner.
    return (sorted(set(a_chars or []) & set(b_chars or [])),
            sorted(set(a_corps or []) & set(b_corps or [])))


def _asset_lag_adjustments() -> tuple[dict[tuple[int, Optional[int]], float],
                                      dict[tuple[int, Optional[int]], float]]:
    """(delivered outputs, consumed inputs) per (type_id, station_id) that
    the owner's asset snapshot does not show yet - see
    storage.delivered_job_outputs_after_assets / started_job_inputs_after_assets.
    Added to / taken from stock by _current_stock and _stock_on_hand."""
    char_ids, corp_ids = _owners_sharing_both("industry_jobs", "assets")
    if not char_ids and not corp_ids:
        return {}, {}
    tenant_id = storage.get_current_tenant()
    now = time.time()
    with _asset_lag_lock:
        cached = _asset_lag_cache.get(tenant_id)
    if cached is not None and now - cached[0] < _ASSET_LAG_RECHECK_SECONDS:
        return cached[2]
    stamp = storage.newest_esi_freshness_attempt_at()
    if cached is not None and cached[1] == stamp:
        with _asset_lag_lock:
            _asset_lag_cache[tenant_id] = (now, stamp, cached[2])
        return cached[2]
    excluded = production_excluded_location_ids()
    result: tuple[dict, dict] = (
        storage.delivered_job_outputs_after_assets(
            char_ids, corp_ids, exclude_location_ids=excluded),
        storage.started_job_inputs_after_assets(
            char_ids, corp_ids, exclude_location_ids=excluded),
    )
    with _asset_lag_lock:
        _asset_lag_cache[tenant_id] = (now, stamp, result)
    return result


def _asset_lag_delta(type_id: int, location_id: Optional[int] = None) -> float:
    """Net stock correction for `type_id` (all locations when `location_id`
    is None): + delivered output not in assets yet, - consumed inputs still
    in assets."""
    outputs, inputs = _asset_lag_adjustments()
    if location_id is None:
        added = sum(q for (t, _loc), q in outputs.items() if t == type_id)
        taken = sum(q for (t, _loc), q in inputs.items() if t == type_id)
    else:
        added = outputs.get((type_id, location_id), 0.0)
        taken = inputs.get((type_id, location_id), 0.0)
    return added - taken


def _esi_incoming_industry_qty(type_id: int) -> dict[str, float]:
    scope = _active_planner_reads()
    memo_key = (_excluded_reads_key(), type_id)
    if scope is not None and memo_key in scope.esi_incoming:
        return scope.esi_incoming[memo_key]
    char_ids, corp_ids = shared_production_owner_ids("industry_jobs")
    result = storage.esi_incoming_industry_qty(
        type_id, owner_character_ids=char_ids, owner_corporation_ids=corp_ids,
        exclude_location_ids=production_excluded_location_ids())
    if scope is not None:
        scope.esi_incoming[memo_key] = result
    return result


def _manual_incoming_qty(type_id: int) -> float:
    scope = _active_planner_reads()
    memo_key = (_excluded_reads_key(), type_id)
    if scope is not None and memo_key in scope.manual_incoming:
        return scope.manual_incoming[memo_key]
    result = storage.manual_incoming_qty(type_id, **production_excluded_kwargs())
    if scope is not None:
        scope.manual_incoming[memo_key] = result
    return result


def _manual_bpc_cost_per_run(type_id: int) -> Optional[float]:
    scope = _active_planner_reads()
    if scope is not None and type_id in scope.bpc_cost:
        return scope.bpc_cost[type_id]
    result = storage.get_manual_blueprint_copy_cost_per_run(type_id)
    if scope is not None:
        scope.bpc_cost[type_id] = result
    return result


def _current_stock(type_id: int, manual_stock: dict[int, float], cfg: ProductionConfig,
                    bp: Optional[tuple[int, int, float]]) -> float:
    """manual entry + ESI assets at *every* location (location_id=None -
    corp/character-wide, not filtered to cfg.home_location_id or any other
    single/curated structure) + industry jobs already in progress (their
    eventual output counts as "as good as in stock").

    Deliberately corp-wide rather than a specific structure or a maintained
    location list: an earlier version of this checked only
    cfg.home_location_id (missed 8 other production structures' worth of
    stock entirely), then a curated "configured production locations" set
    (home + Logistik tab's job_category_locations + Jita) - still wrong:
    confirmed live (2026-08-01) that a real 1,572,335-unit Silicates stash
    sat at a structure that was in *neither* the active category-location
    list *nor* its saved quick-switch options, invisible either way. Any
    maintained whitelist can silently miss a real structure the same way.
    "Do I own this material anywhere" is inherently a corp-wide question,
    not a location-scoped one - passes cfg.stock_hangar_flags through as
    allowed_flags (empty by default = no filter, unchanged behaviour) so an
    operator who's actually sorted the shared Jita-import Wareneingang into
    per-tool hangar divisions can narrow this to just Production's own
    division(s) instead of counting Trading/Doctrine/Ore & Minerals' stock
    sitting in the same corp-wide location too (see production/config.py's
    own comment on that field). _stock_at_location(type_id, None)
    already exists exactly for this (its own docstring: "None = all
    locations"), and already excludes NON_STOCK_LOCATION_FLAGS (AssetSafety/
    Deliveries/CorpMarket/...) regardless of location, so this doesn't trade
    away that filtering to get the wider scope.

    Also excludes stacks sitting in a configured Sorting intake source at
    cfg.home_location_id (C-J) - that hangar is unsortiertes staging, not
    Production Ist. The same owner+flag at any other location still counts."""
    total = manual_stock.get(type_id, 0)
    # Asset lag: delivered output the asset snapshot does not show yet is
    # added, materials of jobs started since then are taken out (see
    # _asset_lag_adjustments).
    total += max(0.0, _stock_at_location(
        type_id, None, allowed_flags=cfg.stock_hangar_flags,
        exclude_intake_at_location_id=cfg.home_location_id) + _asset_lag_delta(type_id))
    incoming = _esi_incoming_industry_qty(type_id)
    if incoming["runs"] and bp is not None:
        _, _, product_qty = bp
        total += incoming["runs"] * product_qty
    # docs/MANUAL_TRACKING_PLAN.md phase 6, decision 2 - manual jobs already
    # store `quantity` in finished-product units (not runs), so this is a
    # flat add, unlike the ESI incoming branch above which multiplies runs
    # by product_qty.
    total += _manual_incoming_qty(type_id)
    return total


def _stock_on_hand(type_id: int, manual_stock: dict[int, float], cfg: ProductionConfig) -> float:
    """Physically-existing stock right now: manual entry + ESI assets, same
    scope as _current_stock above, but *without* its "industry jobs already
    in progress count as good as in stock" addition - an active/paused job's
    eventual output isn't real inventory yet, so it can't be handed to a
    *different* job you're trying to actually start in EVE right now.

    Confirmed real bug (2026-08-15, reported after the user physically tried
    to queue jobs off the Asset-Optimized list): plan_asset_optimized's
    readiness split (now _allocate_ready_runs/runs_ready_now) used
    to reuse the same incoming-inclusive _current_stock as its "available"
    pool - when several jobs shared a scarce material with a batch already
    cooking (e.g. Sylramic Fibers), every one of them could show as "Ready
    Now" against that same not-yet-delivered batch, so the Bauliste claimed
    more was startable right now than physically existed. _current_stock
    itself is *not* wrong for its other callers - job/shortfall *sizing*
    (how many total runs to plan for) legitimately should net against
    incoming production, so as not to recommend building a duplicate batch
    of something already queued. Only the "can I click start right now"
    readiness signal needs this on-hand-only number instead - see
    plan_asset_optimized's Phase B for the split ledger this requires
    (stock_used vs. stock_used_on_hand)."""
    # Delivered output is physically there even before the asset snapshot
    # shows it; started jobs' materials are not (see _asset_lag_adjustments).
    return manual_stock.get(type_id, 0) + max(0.0, _stock_at_location(
        type_id, None, allowed_flags=cfg.stock_hangar_flags,
        exclude_intake_at_location_id=cfg.home_location_id) + _asset_lag_delta(type_id))


def _net_seed_against_stock(seed: dict[int, float], manual_stock: dict[int, float], cfg: ProductionConfig,
                            stock_used: dict[int, float], byproduct_stock: Optional[dict[int, float]] = None,
                            gross_demand: Optional[dict[int, float]] = None) -> dict[int, float]:
    """Nets a gross material seed against stock the same way _expand_all nets
    every deeper level (stock minus what this plan already claimed in
    `stock_used`, plus the alchemy byproduct overlay), and records the claim.
    Used for the reaction capacity solver's non-reaction inputs (fuel blocks,
    moon materials): they enter the walk as a seed, and _expand_all never nets
    its seed. `gross_demand`, if given, gets the gross quantity for the Buy
    List's on-hand column."""
    byproduct_stock = byproduct_stock or {}
    net: dict[int, float] = {}
    for type_id, qty in seed.items():
        if qty <= 0:
            continue
        if gross_demand is not None:
            gross_demand[type_id] = gross_demand.get(type_id, 0.0) + qty
        _, bp = classify_activity(type_id)
        on_hand = _current_stock(type_id, manual_stock, cfg, bp)
        available = max(0.0, on_hand + byproduct_stock.get(type_id, 0.0) - stock_used.get(type_id, 0.0))
        consumed = min(qty, available)
        stock_used[type_id] = stock_used.get(type_id, 0.0) + consumed
        if qty - consumed > 0:
            net[type_id] = qty - consumed
    return net


def _reaction_capacity_gross_demand(
    type_id: int, backup_stock: float, home_market_stock: Optional[float],
    jita_market_stock: Optional[float], missing: float, cfg: ProductionConfig,
) -> float:
    """Demand the capacity solver should see for a top-level Reaction stock
    target: the shortfall *before* physical stock netting.

    ``missing`` already netted hangar + incoming jobs via ``_total_missing``;
    ``build_window`` nets ``on_hand`` / ``incoming`` again. Passing ``missing``
    therefore double-counts stock and can wipe the layer (live production
    finding, phase 3). Recompute with ``current_stock=0`` so the solver nets
    once. Listing coverage (home/Jita sell orders) stays inside
    ``_total_missing`` either way. Returns 0 when ``missing`` is already 0
    (nothing to build or buy)."""
    if missing <= 0:
        return 0.0
    return _total_missing(type_id, backup_stock, home_market_stock, jita_market_stock, 0.0, cfg)


# Market velocity of next-window fallback types (D17): one Goonmetrics
# history call per plan otherwise. Market history is daily, so a result is
# reused for the rest of the UTC day; key includes everything it depends on.
_w2_market_cache: dict[tuple, dict[int, float]] = {}
_w2_market_lock = threading.Lock()  # guards the two dicts only, never held over a network call
_w2_market_key_locks: dict[tuple, threading.Lock] = {}  # one per key: same-key callers share one computation
_W2_MARKET_CACHE_MAX = 8


def clear_w2_market_velocity_cache() -> None:
    with _w2_market_lock:
        _w2_market_cache.clear()


def _w2_market_cache_get(key: tuple) -> Optional[dict[int, float]]:
    with _w2_market_lock:
        cached = _w2_market_cache.get(key)
        return dict(cached) if cached is not None else None


def _w2_market_cache_put(key: tuple, found: dict[int, float]) -> None:
    """Drops entries of other days, then the oldest ones beyond the cap, so
    several tenants' keys coexist instead of evicting each other."""
    with _w2_market_lock:
        day = key[1]
        for old in [k for k in _w2_market_cache if k[1] != day]:
            del _w2_market_cache[old]
        _w2_market_cache.pop(key, None)
        _w2_market_cache[key] = dict(found)
        while len(_w2_market_cache) > _W2_MARKET_CACHE_MAX:
            del _w2_market_cache[next(iter(_w2_market_cache))]


def _w2_market_velocity(cfg: ProductionConfig, type_ids: list[int]) -> Optional[dict[int, float]]:
    """Units/day the market would take of each type (dynamic targets' market
    estimate: region turnover x dynamic_target_market_share). ``None`` when
    no type got a value at all. The history client swallows failed requests,
    so an outage and "none of these trade" look the same; the caller then
    keeps the backlog (the pre-D17 rule) rather than read an outage as
    "nothing sells". Not cached, so the next plan asks again.

    The network call runs outside the module lock: tenants with different keys
    do not wait for each other. Callers with the same key queue on that key's
    own lock and find the first one's result."""
    ids = sorted({int(t) for t in type_ids})
    if not ids:
        return {}
    region_id = TRADING_CONFIG.reference_region_id
    key = (region_id, dynamic_targets._today().isoformat(), int(cfg.dynamic_target_window_days),
           float(cfg.dynamic_target_market_share), tuple(ids))
    cached = _w2_market_cache_get(key)
    if cached is not None:
        return cached
    with _w2_market_lock:
        key_lock = _w2_market_key_locks.setdefault(key, threading.Lock())
    try:
        with key_lock:
            cached = _w2_market_cache_get(key)
            if cached is not None:
                return cached
            found = dynamic_targets.compute_market_velocity(cfg, ids, region_id=region_id)
            if not found:
                return None
            _w2_market_cache_put(key, found)
            return dict(found)
    finally:
        with _w2_market_lock:
            if _w2_market_key_locks.get(key) is key_lock:
                del _w2_market_key_locks[key]


# A unit value above this is a data error, not a real end product; keeps the
# objective far below the solver's short penalty (reaction_capacity, 1e12).
_REACTION_VALUE_CAP = 1e10


def _end_product_value(type_id: int, home: dict, jita: dict,
                       cost_memo: dict[int, Optional[float]]) -> Optional[float]:
    """What one unit of a planned product is worth: the home (C-J) sell
    quote, else the Jita sell quote, else its build cost."""
    home_quote = home.get(type_id)
    if home_quote and home_quote.sell > 0:
        return float(home_quote.sell)
    jita_quote = pricing.reference_quote(jita.get(type_id))
    if jita_quote and jita_quote.sell > 0:
        return float(jita_quote.sell)
    cost = cost_memo.get(type_id)
    return float(cost) if cost is not None and cost > 0 else None


def _reaction_unit_values(
    seed: dict[int, float], cfg: ProductionConfig, home: dict, jita: dict,
    manual_overrides: dict[int, str], cost_memo: dict[int, Optional[float]],
    t2_memo: dict[int, tuple], cost_indices: dict,
) -> dict[int, float]:
    """End-product value per unit of each reaction product the seed reaches
    (user decision 2026-11-07: reactions exist to enable components and so
    end products, even at a lower margin - reaction_capacity's
    ReactionWindow.buy_premium).

    `seed` is {planned product: missing qty} (stock targets after the
    margin gate, plus integrated orders). Each product is walked down its
    Build path to the first reaction product on every branch, giving units
    of reaction product per unit of end product (material multipliers, no
    stock, no batch rounding). Missing reaction product p holds up every
    end product e that needs it, so p's value per unit is
    sum(value(e) x missing(e)) / sum(missing(e) x units of p per e) over
    those e: what one unit of p lets you build. A top-level product that is
    bought, unpriced or needs no reaction product adds nothing."""
    ratio_memo: dict[int, dict[int, float]] = {}

    def _ratios(type_id: int, depth: int, path: frozenset[int]) -> dict[int, float]:
        if type_id in ratio_memo:
            return ratio_memo[type_id]
        activity, bp = classify_activity(type_id)
        out: dict[int, float] = {}
        if bp is None or depth >= MAX_DEPTH or type_id in path:
            return out
        if activity == "Reaction":
            out[type_id] = 1.0
            ratio_memo[type_id] = out
            return out
        blueprint_id, activity_id, product_qty = bp
        if activity == "Tech II" and type_id in t2_memo:
            material_mult = t2_memo[type_id][0]
        else:
            material_mult = _activity_mods(activity, type_id, cfg, cost_indices, blueprint_id)[0]
        for material_id, base_qty in storage.get_blueprint_materials(blueprint_id, activity_id):
            m_activity, m_bp = classify_activity(material_id)
            if m_bp is None or manual_overrides.get(material_id) == "Buy":
                continue
            if m_activity != "Reaction" and _buy_or_build_decision(
                    material_id, cfg, home, jita, manual_overrides, cost_memo, m_bp, depth + 1) != "Build":
                continue
            per_unit = base_qty * material_mult / (product_qty or 1)
            for product_id, ratio in _ratios(material_id, depth + 1, path | {type_id}).items():
                out[product_id] = out.get(product_id, 0.0) + per_unit * ratio
        ratio_memo[type_id] = out
        return out

    value_sum: dict[int, float] = {}
    units_sum: dict[int, float] = {}
    for type_id, qty in seed.items():
        if qty <= 0:
            continue
        activity, bp = classify_activity(type_id)
        if bp is None or manual_overrides.get(type_id) == "Buy":
            continue
        if activity != "Reaction" and _buy_or_build_decision(
                type_id, cfg, home, jita, manual_overrides, cost_memo, bp) != "Build":
            continue
        value = _end_product_value(type_id, home, jita, cost_memo)
        if value is None:
            continue
        for product_id, ratio in _ratios(type_id, 0, frozenset()).items():
            if ratio <= 0:
                continue
            value_sum[product_id] = value_sum.get(product_id, 0.0) + value * qty
            units_sum[product_id] = units_sum.get(product_id, 0.0) + ratio * qty
    return {
        product_id: min(_REACTION_VALUE_CAP, value_sum[product_id] / units)
        for product_id, units in units_sum.items() if units > 0
    }


def _reaction_cycle_demand(
    cfg: ProductionConfig, stock_targets: list[tuple], fallback_seed: dict[int, float],
    home: dict, jita: dict, manual_overrides: dict[int, str], cost_memo: dict[int, Optional[float]],
    selected_decryptors: dict[int, str], t2_memo: dict, manual_stock: dict[int, float],
    cost_indices: CostIndices, adjusted_prices: dict[int, float], alchemy_memo: dict[int, bool],
) -> tuple[Optional[dict[int, float]], dict]:
    """W2 base demand of the reaction solver: one cycle's use (D16, D17).

    Every stock target that clears the margin gate needs
    ``units per day x reaction_window_interval_days`` per cycle, expanded
    down to the reaction boundary with no stock and no overbuild
    (consumption, not a stock level). Units per day are the target's own
    sales: market sales at home plus item-exchange contract deliveries
    (D17). A target with neither uses the market estimate the dynamic
    targets use (region turnover x ``dynamic_target_market_share``); one the
    market does not trade either gets no W2 demand. Its own backlog is still
    covered in W1. Only when the market history is unavailable does such a
    target keep its W1 seed (``fallback_seed``), as before D17. Special
    orders are one-off and stay out. Returns ``(None, info)`` when the
    switch is off or the sales ledger is not usable; the solver then uses
    W1 demand as before."""
    info: dict = {"source": "backlog", "sales_types": 0, "contract_types": 0, "market_types": 0,
                  "no_sales_types": 0, "fallback_types": 0, "reason": None}
    if not cfg.reaction_w2_from_sales:
        info["reason"] = "switched_off"
        return None, info
    own = dynamic_targets.compute_own_sales(cfg)
    if not own.available:
        info["reason"] = own.reason
        return None, info
    contract = dynamic_targets.compute_contract_velocity(cfg)
    days = float(cfg.reaction_window_interval_days)
    seed: dict[int, float] = {}
    unsold: list[int] = []
    for type_id, _name, _backup, _home_qty, jita_market_stock in stock_targets:
        activity, bp = classify_activity(type_id)
        if bp is None:
            continue
        if type_id not in manual_overrides:
            _unit_cost(type_id, cfg, home, jita, cost_memo, selected_decryptors, t2_memo, cost_indices,
                       adjusted_prices, 0, alchemy_memo)
            margin = _build_margin(type_id, cost_memo.get(type_id), jita_market_stock, home, jita, cfg)
            if margin is not None and margin < cfg.min_margin:
                continue
        row = own.per_type.get(type_id)
        market_sales = row.velocity if row is not None else 0.0
        contract_sales = contract.get(type_id, 0.0)
        if market_sales + contract_sales > 0:
            seed[type_id] = seed.get(type_id, 0.0) + (market_sales + contract_sales) * days
            info["sales_types"] += 1
            if contract_sales > 0:
                info["contract_types"] += 1
        elif fallback_seed.get(type_id, 0.0) > 0:
            unsold.append(type_id)
    if unsold:
        market = _w2_market_velocity(cfg, unsold)
        for type_id in unsold:
            if market is None:
                seed[type_id] = seed.get(type_id, 0.0) + fallback_seed[type_id]
                info["fallback_types"] += 1
            elif market.get(type_id, 0.0) > 0:
                seed[type_id] = seed.get(type_id, 0.0) + market[type_id] * days
                info["market_types"] += 1
            else:
                info["no_sales_types"] += 1
        if market is None:
            info["reason"] = "market_unavailable"
    demand: dict[int, float] = {}
    _expand_all(
        seed, cfg, home, jita, manual_overrides, cost_memo, selected_decryptors, t2_memo,
        manual_stock, {}, {}, ignore_current_stock=True, component_overbuild=0.0,
        cost_indices=cost_indices, alchemy_memo=alchemy_memo,
        stop_at_reactions=True, reaction_demand=demand)
    info["source"] = "sales"
    return demand, info


def _total_missing(type_id: int, backup_stock: float, home_market_stock: Optional[float],
                    jita_market_stock: Optional[float], current_stock: float, cfg: ProductionConfig) -> float:
    """Total shortfall to build/buy for a stock target - see `_stock_allocation`."""
    return _stock_allocation(type_id, backup_stock, home_market_stock, jita_market_stock, current_stock, cfg)[0]


def _stock_allocation(type_id: int, backup_stock: float, home_market_stock: Optional[float],
                       jita_market_stock: Optional[float], current_stock: float, cfg: ProductionConfig
                       ) -> tuple[float, float]:
    """`(missing, reserved)` of one stock target: `missing` is `_total_missing`'s
    value, `reserved` is the owned stock that same allocation commits to the
    target - the backup reserve plus what is applied to the home and Jita
    listing shortfalls - capped at `current_stock` by construction. The
    planners hold `reserved` back from other jobs' material needs, so a unit
    that `missing` already counts as covering a listing target is not also
    consumed as a material (which would leave neither the listing nor the
    job covered).

    Total shortfall to build/buy for a stock target: backup_stock (an
    internal reserve, netted against owned current_stock - _current_stock)
    *plus* whatever's still short of the home/Jita market-*listing* targets,
    each netted against what's actually listed for sale there right now
    (open sell order volume - see market_status()/storage.sell_order_qty_*)
    *and* against whatever's left of current_stock once the backup reserve
    is covered. These are three pools with one shared physical source (your
    actual owned units): a backup-stock unit was never meant to be listed,
    and a unit already listed for sale doesn't count toward backup, but
    owned stock beyond what backup needs is exactly the stock you'd list to
    cover a market target instead of buying/building more of it - real bug,
    confirmed via a live example (Sentinel: backup_stock=0, current_stock=20,
    home/jita targets=20 each): the 20 owned-but-unlisted hulls were being
    fully discarded against the (already-zero) backup shortfall instead of
    covering 20 of the 40 units of market-target demand, so the Buy List
    recommended buying/building units already sitting in the hangar.
    Allocated backup-first (whatever's covering the reserve isn't available
    to double as market stock), then home, then Jita, in that order -
    arbitrary between home/Jita since both draw from the same leftover pool,
    but backup must go first since it's the one pool a listed/sold unit
    can't retroactively refill.

    Previously only backup_stock fed the Buy/Build engine (market-listing
    targets were market_status()-only, display-only) - a stock target with
    backup_stock=0 but a market target would show zero demand even though it
    still needs to be built.

    Deliberate design choice, unrelated to the fix above: this function
    always counts the full home/Jita target regardless of margin - the
    *reported* shortfall (this return value, shown on InventoryRow) is
    always the real one, so an unprofitable item still shows real demand
    rather than silently zero. Whether that shortfall actually turns into a
    Buy List/Bauliste entry is a separate decision made by the caller
    (plan_production/plan_asset_optimized skip a stock target's demand
    entirely - build *and* buy - once its build margin is below
    cfg.min_margin, rather than falling back to buying it; confirmed with
    the user 2026-08-01: an item not worth building isn't assumed worth
    buying either, since both compete on the same C-J sell price)."""
    missing = max(0.0, backup_stock - current_stock)
    surplus_stock = max(0.0, current_stock - backup_stock)  # owned units left over once the backup reserve is covered
    reserved = max(0.0, min(current_stock, backup_stock))
    if home_market_stock:
        home_listed = (
            _sell_order_qty_at_location(type_id, cfg.home_location_id)
            if cfg.home_location_id is not None else 0.0
        ) + _manual_listed_qty(type_id, "home")
        home_short = max(0.0, home_market_stock - home_listed)
        applied = min(surplus_stock, home_short)
        missing += home_short - applied
        surplus_stock -= applied
        reserved += applied
    if jita_market_stock:
        jita_listed = (_sell_order_qty_in_region(type_id, _listing_region_id(cfg))
                       + _manual_listed_qty(type_id, "jita"))
        jita_short = max(0.0, jita_market_stock - jita_listed)
        applied = min(surplus_stock, jita_short)
        missing += jita_short - applied
        surplus_stock -= applied
        reserved += applied
    return missing, reserved


@with_planner_reads
def market_listing_shortfall_by_type(cfg: ProductionConfig = PRODUCTION_CONFIG) -> dict[int, float]:
    """Shortfall only against the home/Jita market-*listing* pools
    (home_market_stock/jita_market_stock), WITHOUT backup_stock - the "must
    be listed at C-J/Jita" side of _total_missing, isolated for the
    Sorting tool's Markt pot (see eve_trader/sorting/). Runs through
    _total_missing's full three-pool calculation (so a unit that already
    covers the backup reserve is not double-counted as available for
    market listing) and then subtracts the pure backup shortfall, leaving
    only the market share.

    current_stock is _stock_on_hand (manual_stock + hangar-filtered ESI
    assets), not _current_stock: incoming industry jobs are not listed
    yet, so they must not shrink listing demand here the way they
    legitimately shrink "how many more runs to plan" on the Buy/Build
    lists."""
    manual_stock = storage.load_manual_stock(**production_excluded_kwargs())
    wanted: dict[int, float] = {}
    targets = [t for t in dynamic_targets.effective_stock_targets(cfg) if t[3] or t[4]]
    _prefetch_planner_reads([t[0] for t in targets], cfg)
    for type_id, _name, backup_stock, home_market_stock, jita_market_stock in targets:
        current_stock = _stock_on_hand(type_id, manual_stock, cfg)
        total = _total_missing(
            type_id, backup_stock, home_market_stock, jita_market_stock, current_stock, cfg,
        )
        backup_only = max(0.0, backup_stock - current_stock)
        market = total - backup_only
        if market > 0:
            wanted[type_id] = market
    return wanted


def _haul_volume(type_id: int, cfg: ProductionConfig) -> Optional[float]:
    """Volume to use for haul-cost math (cfg.haul_cost_per_m3 x this) - the
    *packaged* volume for ships and capital-sized modules (GitHub issue #11:
    e.g. Capital Shield Booster I lists volume=4000 in the SDE but
    packaged_volume=1000), which can be drastically smaller than the flight/
    assembled volume in sde_types.volume.

    Thin wrapper around esi_client.resolve_effective_volume - GitHub issue
    #73 moved the actual lookup+cache logic there so Trading's
    candidate_discovery could share the identical implementation instead of
    keeping its own copy that could drift out of sync; see that function's
    own docstring for the full ESI-lookup/cache/fallback behavior."""
    scope = _active_planner_reads()
    if scope is not None and type_id in scope.haul_volume:
        return scope.haul_volume[type_id]
    sde_type = storage.get_sde_type(type_id)
    if sde_type is None:
        result = None
    else:
        from ..esi_client import resolve_effective_volume  # local import: keeps this a rare, lazy call
        result = resolve_effective_volume(type_id, sde_type[3])
    if scope is not None:
        scope.haul_volume[type_id] = result
    return result


class _PlanContext:
    """Shared setup both plan_production and plan_asset_optimized need: live
    home/Jita prices, system cost indices, ESI adjusted prices, and the raw
    stock-target/manual-override/decryptor config - factored out so the two
    Baulisten can't drift apart on *how* they price or classify items, only
    on how they size jobs against available stock."""
    def __init__(self, cfg: ProductionConfig, extra_type_ids: Iterable[int] = (),
                 hub_region_id: Optional[int] = None):
        from ..esi_client import ESIClient

        self.stock_targets = storage.load_stock_targets()
        self.manual_stock = storage.load_manual_stock(**production_excluded_kwargs())
        self.manual_overrides = storage.load_manual_build_buy()
        self.selected_decryptors = storage.load_selected_decryptors()

        # Bounded, price-agnostic universe to price - see pricing.home_prices/
        # jita_prices' own docstrings for why this can't just be "everything"
        # now that both are ESI-first (Jita has no bulk-region endpoint).
        # `extra_type_ids` folds in plan_special_order's own line items
        # (never part of stock_targets) so a one-off order's own materials
        # get priced too, not just whatever stock_targets already covers.
        priced_type_ids = list(_structural_material_closure(
            [t[0] for t in self.stock_targets] + list(extra_type_ids)))
        self.home = pricing.home_prices(cfg, priced_type_ids)
        self.home_book_slow = getattr(self.home, "book_slow", False)
        # `hub_region_id` lets a caller with its own hub setting (Doctrine) price
        # its quotes against that hub instead of Production's (#222).
        self.jita = pricing.jita_prices(priced_type_ids, hub_region_id if hub_region_id is not None else cfg.hub_region_id)
        # False only when we asked for quotes and both markets came back empty
        # - a legitimate empty universe (priced_type_ids empty) stays True.
        self.prices_available = bool(self.home or self.jita) or not priced_type_ids

        esi_client = ESIClient()
        configured_systems = [
            sid for sid in (cfg.component_system_id, cfg.manufacturing_system_id) if sid is not None
        ]
        category_systems = storage.load_category_system_ids()
        configured_systems.extend(category_systems.values())
        self.cost_indices: CostIndices = {
            "component": pricing.system_cost_indices_for(esi_client, cfg.component_system_id),
            "manufacturing": pricing.system_cost_indices_for(esi_client, cfg.manufacturing_system_id),
        }
        # GitHub issue #12: also fetch cost indices for whichever solar
        # systems the user's own Logistik (per-category structure)
        # assignments actually resolve to - _job_cost_rate prefers these
        # "category:<name>" entries over the flat component/manufacturing
        # split above whenever the specific category being built has one.
        # One ESI call per *distinct* system (categories sharing a system
        # share the fetch, via system_indices_by_id's cache-by-system-id).
        system_indices_by_id: dict[int, dict[str, float]] = {}
        for category, system_id in category_systems.items():
            if system_id not in system_indices_by_id:
                system_indices_by_id[system_id] = pricing.system_cost_indices_for(esi_client, system_id)
            self.cost_indices[f"category:{category}"] = system_indices_by_id[system_id]
        # False only when at least one system is configured and the ESI
        # catalog never loaded. An empty {} for an unconfigured or unknown
        # system is legitimate and must not warn (falls back to flat rate).
        # getattr: test doubles that replace ESIClient may omit the new
        # classmethods; missing means "catalog loaded" (everything fine).
        self.cost_indices_available = (
            not configured_systems
            or getattr(ESIClient, "cost_indices_loaded", lambda: True)()
        )
        # Per-category cost-index overrides (confirmed with the user
        # 2026-09-16) - a pure DB read, no ESI call, so this is cheap
        # regardless of how many categories have one set. _job_cost_rate
        # prefers these "override:<name>" entries over everything else,
        # including the flat *_cost_index_override fields above (see its
        # own docstring for the full priority order).
        for category, value in storage.load_category_cost_index_overrides().items():
            self.cost_indices[f"override:{category}"] = value
        # Manual per-blueprint ME/TE overrides (confirmed with the user
        # 2026-09-16) - also a pure DB read, no ESI call. See CostIndices'
        # own comment for why this lives in self.cost_indices at all.
        for type_id, _type_name, me, te in storage.load_manual_blueprint_me_te_overrides():
            self.cost_indices[f"me_te_override:{type_id}"] = (me, te)
        # "Unrefined X" alchemy formulas for whichever Reaction products this
        # plan actually touches, resolved once here so _unit_cost's recursion
        # and _expand_all's per-round loop never re-run find_alchemy_
        # alternative's storage.search_sde_types lookup. Skipped entirely
        # while the feature flag is off, so nothing below it can fire either.
        if cfg.alchemy_reactions_enabled:
            for type_id in priced_type_ids:
                alternative = find_alchemy_alternative(type_id)
                if alternative is not None:
                    self.cost_indices[f"alchemy:{type_id}"] = alternative
        try:
            self.adjusted_prices = esi_client.get_adjusted_prices()
            self.adjusted_prices_available = True
        except Exception as e:  # noqa: BLE001 - best-effort; falls back to {} (job_cost=0 everywhere), not a guess
            # Confirmed real 2026-09-16: this used to fail silently - EIV (and
            # therefore every BuildJobEntry.job_cost/"Total Job Cost") reads
            # 0 for every item when adjusted_prices is empty, which looks
            # exactly like "there's no job cost" instead of "ESI's adjusted-
            # price data is currently unavailable". A real job_cost is never
            # actually 0 (job_cost_rate alone already includes a nonzero
            # facility_tax_rate + SCC_SURCHARGE_RATE - see _job_cost_rate),
            # so a silent, unlogged {} here was invisible until the Total Job
            # Cost/Gesamt fields gave it somewhere to show up.
            #
            # T2-02 (business-logic audit, 2026-09-25/26): the 2026-09-16 fix
            # above only added the log line - every BuildJobEntry.job_cost
            # still silently reads 0, indistinguishable from "genuinely free"
            # at the API/UI layer. adjusted_prices_available surfaces the
            # same fact plan_production's own return dict (not every
            # _PlanContext consumer - see that function's own docstring) so
            # the frontend can show a real "Job Cost figures are currently
            # unavailable" warning instead of silently trusting the zeros.
            log.warning("ESI get_adjusted_prices() failed (%s) - job_cost will read 0 for this plan.", e)
            self.adjusted_prices = {}
            self.adjusted_prices_available = False
        # Informational only: materials of the recipes in this plan that ESI's
        # list lacks (their EIV share reads 0). Never changes a number.
        self.adjusted_prices_missing = (
            _missing_adjusted_prices(priced_type_ids, self.adjusted_prices)
            if self.adjusted_prices_available else []
        )
        # Cost-index age only matters when a system is configured; otherwise
        # the plan never reads the class-wide catalog and a leftover stale
        # cache must not show "ESI is not reachable".
        ages = []
        adj_age = getattr(ESIClient, "adjusted_prices_stale_seconds", lambda: None)()
        if adj_age is not None:
            ages.append(adj_age)
        if configured_systems:
            ci_age = getattr(ESIClient, "cost_indices_stale_seconds", lambda: None)()
            if ci_age is not None:
                ages.append(ci_age)
        # The shared Jita quote cache counts as price data too once it is
        # older than twice its refresh interval.
        hub = hub_region_id if hub_region_id is not None else cfg.hub_region_id
        jita_age = (jita_price_cache.stale_age_seconds()
                    if hub in (JITA_REGION_ID, hubs.ALL_HUBS) else None)
        if jita_age is not None:
            ages.append(jita_age)
        self.price_data_stale_hours = (max(ages) / 3600.0) if ages else None
        # docs/REACTION_CAPACITY_PLAN.md phase 3: solve once per plan context.
        self._reaction_solve_cache = None
        # Per-run bulk load of the Je-Typ DB reads (owned BPO, stock, jobs,
        # volumes, BPC costs) when an entry point opened planner_reads().
        self.priced_type_ids = priced_type_ids
        _prefetch_planner_reads(priced_type_ids, cfg)

    @property
    def job_costs_reliable(self) -> bool:
        """True when both adjusted prices and cost indices are usable for
        freezing planned costs / dynamic targets. Stale-but-served values
        from ESIClient still count as available."""
        return self.adjusted_prices_available and self.cost_indices_available


def _missing_adjusted_prices(type_ids: Iterable[int], adjusted_prices: dict) -> list[int]:
    """Sorted material type ids of the Manufacturing/Reaction recipes of
    `type_ids` that have no adjusted price. Recipe lookups come from the
    cached recipe index (no per-type query for ids the closure already
    prefetched)."""
    missing: set[int] = set()
    try:
        for type_id in type_ids:
            recipe = storage.get_blueprint_for_product(type_id)
            if recipe is None:
                continue
            for material_id, _qty in storage.get_blueprint_materials(recipe[0], recipe[1]):
                if material_id not in adjusted_prices:
                    missing.add(int(material_id))
    except Exception:  # noqa: BLE001 - an informational hint must never fail a plan
        log.warning("Could not check recipe materials against adjusted prices", exc_info=True)
        return []
    return sorted(missing)


def _reliability_fields(ctx) -> dict:
    """Shared keys every plan_* return dict exposes for the UI warnings.
    getattr defaults keep test doubles that only set adjusted_prices_available
    working (older shape = everything fine)."""
    return {
        "adjusted_prices_available": getattr(ctx, "adjusted_prices_available", True),
        "cost_indices_available": getattr(ctx, "cost_indices_available", True),
        "prices_available": getattr(ctx, "prices_available", True),
        "price_data_stale_hours": getattr(ctx, "price_data_stale_hours", None),
        "home_book_slow": getattr(ctx, "home_book_slow", False),
        "adjusted_prices_missing": list(getattr(ctx, "adjusted_prices_missing", None) or []),
    }


def _build_buy_list(buy_totals: dict[int, float], gross_demand: dict[int, float],
                     cfg: ProductionConfig, home: dict, jita: dict,
                     capacity_reason: Optional[dict[int, str]] = None,
                     isk_given_up: Optional[dict[int, Optional[float]]] = None,
                     ) -> list[BuyListEntry]:
    """Turns buy_totals into BuyListEntry rows, sorted by total price desc.
    plan_production's buy_totals are _expand_all's manufacturing and reaction
    leaves plus the invention inputs merged afterwards; plan_special_order
    passes only its own _expand_all result. Factored out so both can build
    the same row shape without duplicating this loop."""
    # Prefer job_category (the "which structure/rig do I build this in"
    # bucket - "Capital Components", "Advanced Components", ship sizes, ...)
    # whenever it's set, falling back to the real SDE item category name
    # (Ship/Module/Material/...) otherwise. A buildable component's true SDE
    # category is "Commodity" (CCP files every construction component there),
    # which reads misleadingly for something you actually build - so a row we
    # can classify by its build/rig bucket shows that instead (user request).
    # job_category is None for anything without a blueprint (raw minerals,
    # datacores, PI materials, ... - most of a Buy List), and those correctly
    # keep their SDE category rather than an empty cell. Both lookups are
    # @lru_cache'd (job_category via classify_activity's cached SDE reads,
    # get_type_category directly); category_names is loaded once per call.
    category_names = storage.load_sde_category_names()
    buy_list = []
    for type_id, quantity in buy_totals.items():
        sde_type = storage.get_sde_type(type_id)
        name = sde_type[2] if sde_type else str(type_id)
        volume = _haul_volume(type_id, cfg)
        unit_price = pricing.buy_price(type_id, home, jita, volume, cfg)
        gross = gross_demand.get(type_id, quantity)
        on_hand_pct = max(0.0, min(100.0, (gross - quantity) / gross * 100)) if gross > 0 else 0.0
        buy_from = pricing.buy_source(type_id, home, jita, volume, cfg)
        hub_id, hub_nm = pricing.quote_hub(jita.get(type_id)) if buy_from == "Jita" else (None, None)
        buy_list.append(BuyListEntry(
            type_id=type_id, type_name=name, quantity=quantity, unit_price=unit_price,
            hub_region_id=hub_id, hub_name=hub_nm,
            on_hand_pct=on_hand_pct,
            total_price=(unit_price * quantity) if unit_price is not None else None,
            buy_from=buy_from,
            category=job_category(type_id) or category_names.get(storage.get_type_category(type_id)),
            capacity_reason=(capacity_reason or {}).get(type_id),
            isk_given_up=(isk_given_up or {}).get(type_id),
        ))
    buy_list.sort(key=lambda e: e.total_price or 0, reverse=True)
    return buy_list


def _build_build_list(build_runs: dict[tuple[int, int, int], int], cost_memo: dict[int, Optional[float]],
                       t2_memo: dict[int, tuple[float, float, Optional[str]]],
                       cfg: ProductionConfig, home: dict,
                       cost_indices: CostIndices, adjusted_prices: dict[int, float],
                       reaction_meta: Optional[dict[tuple[int, int, int], dict]] = None,
                       ) -> list[BuildJobEntry]:
    """Turns _expand_all's build_runs into BuildJobEntry rows, sorted by job
    time desc - factored out of plan_production, same reasoning as
    _build_buy_list above.

    job_cost (per unit) is computed the same way as _unit_cost's own local
    job_cost var - EIV (sum of each direct material's *base* qty times its
    adjusted_price, not the ME-reduced qty/real price used for material
    cost) times job_cost_rate, divided by product_qty - rather than reusing
    unit_build_cost (which is materials+job combined and doesn't retain the
    job-cost slice separately once cost_memo is populated).

    An alchemy-sourced row (recipe_source "alchemy", see BuildJobEntry) is
    already keyed by the "Unrefined X" intermediate and its own formula
    blueprint - that's the job actually queued in EVE - so most fields below
    read off the intermediate. unit_build_cost is the exception: cost_memo
    only holds the *target* Reaction product (the id _unit_cost priced), so
    an alchemy row derives its per-Unrefined-X unit cost from that target's
    alchemy unit cost times the reprocess yield of one Unrefined batch
    (docs/REACTION_CAPACITY_PLAN.md gap 4). Margin still uses the row's own
    type_id against that unit cost, same as every other row."""
    alchemy_keys = _alchemy_build_run_keys(cost_indices) if cfg.alchemy_reactions_enabled else {}
    build_list = []
    for (blueprint_id, activity_id, product_type_id), runs in build_runs.items():
        sde_type = storage.get_sde_type(product_type_id)
        name = sde_type[2] if sde_type else str(product_type_id)
        activity_label = "Reaction" if activity_id == ACTIVITY_REACTION else "Manufacturing"
        base_time = storage.get_blueprint_time(blueprint_id, activity_id) or 0
        bp = storage.get_blueprint_for_product(product_type_id)
        product_qty = bp[2] if bp else 1
        product_activity = classify_activity(product_type_id)[0]
        invention_per_unit = None
        if product_activity == "Tech II" and product_type_id in t2_memo:
            material_mult, time_mult, decryptor_name, chosen = t2_memo[product_type_id]
            job_cost_rate = _job_cost_rate("Tech II", product_type_id, cfg, cost_indices)
            invention_per_unit = _invention_cost_per_unit(product_type_id, product_qty, chosen)
        else:
            material_mult, time_mult, job_cost_rate = _activity_mods(
                product_activity, product_type_id, cfg, cost_indices, blueprint_id)
            decryptor_name = None
        job_time = base_time * time_mult * runs
        alchemy_entry = alchemy_keys.get((blueprint_id, activity_id, product_type_id))
        if alchemy_entry is not None:
            # Per Unrefined X: alchemy's per-target-unit cost x how many
            # target units one Unrefined batch recovers, divided by how many
            # Unrefined X one run produces (almost always 1).
            target_type_id, reprocessed = alchemy_entry
            target_unit_cost = cost_memo.get(target_type_id)
            target_yield = reprocessed.get(target_type_id, 0)
            if target_unit_cost is not None and target_yield > 0 and product_qty:
                unit_cost = target_unit_cost * target_yield / product_qty
            else:
                unit_cost = None
        else:
            unit_cost = cost_memo.get(product_type_id)
        materials = storage.get_blueprint_materials(blueprint_id, activity_id)
        eiv = sum(base_qty * adjusted_prices.get(material_id, 0.0) for material_id, base_qty in materials)
        job_cost = (eiv * job_cost_rate) / product_qty if product_qty else None
        meta = (reaction_meta or {}).get((blueprint_id, activity_id, product_type_id)) or {}
        home_sell, profit_per_unit = home_sell_and_profit(product_type_id, unit_cost, home, cfg)
        build_list.append(BuildJobEntry(
            type_id=product_type_id, type_name=name, blueprint_type_id=blueprint_id,
            activity=activity_label, quantity=runs * product_qty, job_runs=runs,
            job_time_seconds=job_time, unit_build_cost=unit_cost, decryptor=decryptor_name,
            tech_level=product_activity,
            reaction_jobs=meta.get("reaction_jobs"),
            reaction_runs_per_job=meta.get("reaction_runs_per_job"),
            formulas_owned=meta.get("formulas_owned"),
            formulas_needed=meta.get("formulas_needed"),
            formulas_needed_next_window=meta.get("formulas_needed_next_window"),
            formulas_to_buy=meta.get("formulas_to_buy"),
            job_category=job_category(product_type_id), job_cost=job_cost,
            invention_cost_per_unit=invention_per_unit,
            recipe_source="alchemy" if alchemy_entry is not None else None,
            # GitHub issue #38: margin_home, not margin_jita - Production
            # sells only at C-J, never Jita (see CLAUDE.md), so the
            # Bauliste's own margin must be the real C-J one, not the
            # informational Jita comparison the standalone Margin page also
            # shows.
            margin=margin_home(product_type_id, unit_cost, home, cfg),
            home_sell_price=home_sell,
            profit_per_unit=profit_per_unit,
            material_mult=material_mult,
        ))
    build_list.sort(key=lambda e: e.job_time_seconds, reverse=True)
    return build_list


def _claim_integrated_order_demand(
    manual_stock: dict[int, float], cfg: ProductionConfig,
    rows: Optional[list[tuple]] = None,
) -> tuple[dict[int, float], dict[int, str], dict[int, float], list[dict]]:
    """Top-level demand of integrated special orders (include_in_production
    and open, SPECIAL_ORDERS_INTEGRATION_PLAN.md D3/D13), netted against
    _current_stock (running jobs included) before any stock target sees it.
    Lines are claimed in storage.list_integrated_special_order_items order
    (oldest order first), each taking min(ordered, stock left after earlier
    claims).

    Returns (order_seed, type_names, reserved, claim_rows):
    - order_seed: {type_id: quantity still to plan}, only types with > 0.
    - type_names: {type_id: type_name} for every claimed type.
    - reserved: {type_id: units claimed from stock}; callers add this to
      their stock ledger so neither a stock target nor a deeper material
      reach counts the same units again.
    - claim_rows: one dict per line item (order_id, note, type_id,
      type_name, ordered, covered, remaining), for per-order progress.

    `rows` lets a caller that already read the integrated items pass them in.
    plan_special_order does not use this - its own preview keeps SF-1."""
    if rows is None:
        rows = storage.list_integrated_special_order_items()
    order_seed: dict[int, float] = {}
    type_names: dict[int, str] = {}
    reserved: dict[int, float] = {}
    claim_rows: list[dict] = []
    stock_by_type: dict[int, float] = {}
    for order_id, note, type_id, type_name, quantity in rows:
        ordered = float(quantity or 0.0)
        type_names[type_id] = type_name
        if type_id not in stock_by_type:
            _, bp = classify_activity(type_id)
            stock_by_type[type_id] = _current_stock(type_id, manual_stock, cfg, bp)
        left = max(0.0, stock_by_type[type_id] - reserved.get(type_id, 0.0))
        covered = min(max(0.0, ordered), left)
        remaining = max(0.0, ordered - covered)
        if covered > 0:
            reserved[type_id] = reserved.get(type_id, 0.0) + covered
        if remaining > 0:
            order_seed[type_id] = order_seed.get(type_id, 0.0) + remaining
        claim_rows.append({
            "order_id": str(order_id), "note": note, "type_id": type_id, "type_name": type_name,
            "ordered": ordered, "covered": covered, "remaining": remaining,
        })
    return order_seed, type_names, reserved, claim_rows


def _annotate_build_option(buy_list: list[BuyListEntry], cfg: ProductionConfig, home: dict, jita: dict,
                           manual_overrides: dict[int, str], cost_memo: dict[int, Optional[float]],
                           selected_decryptors: dict[int, str],
                           t2_memo: dict[int, tuple[float, float, Optional[str]]],
                           cost_indices: CostIndices, adjusted_prices: dict[int, float],
                           alchemy_memo: Optional[dict[int, bool]] = None) -> None:
    """Sets the "if built" fields on Buy List rows (row detail drawer): whether
    the item has a recipe, its raw build cost (unit_cost_detail - cost_memo
    only holds the cheaper of buy and build, which for a bought item is the
    buy price), the C-J margin on that cost, and why the plan buys it.

    Works on copies of cost_memo and alchemy_memo so the annotation can never
    change a figure the plan already used."""
    memo = dict(cost_memo)
    alchemy = dict(alchemy_memo) if alchemy_memo is not None else None
    for entry in buy_list:
        type_id = entry.type_id
        _activity, bp = classify_activity(type_id)
        build_cost = None
        if bp is not None:
            _best, build_cost, _buy = unit_cost_detail(
                type_id, cfg, home, jita, memo, selected_decryptors, t2_memo,
                cost_indices, adjusted_prices, alchemy_memo=alchemy)
        entry.buildable = bp is not None
        entry.unit_build_cost = build_cost
        entry.build_margin_home = margin_home(type_id, build_cost, home, cfg) if build_cost is not None else None
        if entry.capacity_reason:
            entry.buy_reason = "capacity"
        elif bp is None:
            entry.buy_reason = "no_blueprint"
        elif manual_overrides.get(type_id) == "Buy":
            entry.buy_reason = "manual"
        elif build_cost is None:
            entry.buy_reason = "no_build_cost"
        elif entry.unit_price is not None and build_cost >= entry.unit_price:
            entry.buy_reason = "cheaper_to_buy"
        else:
            entry.buy_reason = "other"


def _annotate_open_buy_orders(buy_list: list[BuyListEntry], cfg: ProductionConfig) -> None:
    """Sets on_order/to_buy on Buy List rows: what the tenant already has on
    open buy orders in Production's hub region (every trade hub region for
    All hubs) does not have to be bought again. Read from the realized-profit
    order archive (ledger_market_orders), limited to owners that share Market
    Orders with Production - the market_orders snapshot only keeps sell
    orders. total_price then prices to_buy. `quantity` stays the full demand,
    so Sorting's pot and the PI demand view are unchanged."""
    from ..realized import access as ledger_access
    from ..realized import db as ledger_db

    if not buy_list:
        return
    regions = set(hubs.TRADE_HUBS) if cfg.hub_region_id == hubs.ALL_HUBS else {cfg.hub_region_id}
    owners = ledger_access.shared_owners_for("market_orders", "production")
    volume = ledger_db.open_buy_order_volume(owners, regions)
    for entry in buy_list:
        on_order = min(entry.quantity, volume.get(entry.type_id, 0.0))
        entry.on_order = on_order
        entry.to_buy = entry.quantity - on_order
        if entry.unit_price is not None:
            entry.total_price = entry.unit_price * entry.to_buy
    buy_list.sort(key=lambda e: e.total_price or 0, reverse=True)


def _whole_order_runs(order_runs: float, runs: int) -> int:
    """A solver recipe's fractional order share as whole runs, capped at the
    job's runs (reaction_capacity.order_runs_from_plan)."""
    if order_runs <= 1e-9 or runs <= 0:
        return 0
    return min(runs, int(math.ceil(order_runs - 1e-6)))


def _annotate_special_order_quantities(buy_list: list[BuyListEntry], build_list: list[BuildJobEntry],
                                        order_buy: dict[int, float],
                                        order_runs: dict[tuple[int, int, int], int]) -> None:
    """Sets special_order_quantity on Build/Buy List rows from the order
    pass's own totals (SPECIAL_ORDERS_INTEGRATION_PLAN.md D8), capped at the
    row's quantity."""
    for entry in buy_list:
        share = order_buy.get(entry.type_id, 0.0)
        if share > 0:
            entry.special_order_quantity = min(entry.quantity, share)
    runs_by_job: dict[tuple[int, int], int] = {}
    for (blueprint_id, _activity_id, product_type_id), runs in order_runs.items():
        runs_by_job[(blueprint_id, product_type_id)] = runs_by_job.get((blueprint_id, product_type_id), 0) + runs
    for entry in build_list:
        runs = runs_by_job.get((entry.blueprint_type_id, entry.type_id), 0)
        if runs > 0 and entry.job_runs > 0:
            product_qty = entry.quantity / entry.job_runs
            entry.special_order_quantity = min(entry.quantity, runs * product_qty)


@storage.with_batch_session()
@with_planner_reads
def plan_production(cfg: ProductionConfig = PRODUCTION_CONFIG) -> dict:
    """Runs the full Stock Targets -> Inventory -> Buy/Build pipeline. Returns
    dict with 'inventory' (InventoryRow list), 'buy_list' (BuyListEntry list,
    sorted by total price desc), 'build_list' (BuildJobEntry list),
    'invention_list' (InventionNeedRow list, sorted by recommended invention
    runs desc - one row per *configured Tech II stock target* that's actually
    invention-sourced (has a decryptor), regardless of whether it's currently
    missing or would be bought instead of built right now - a fully stocked
    target still keeps a BPC-on-hand buffer of cfg.bpc_inventory x the
    stock-target quantity, and runs_needed is that buffer net of owned T2
    BPC runs), and 'adjusted_prices_
    available' (bool - False means ESI's adjusted-price fetch failed this
    run, so every BuildJobEntry.job_cost in this same response silently
    reads 0 rather than its real value - T2-02, business-logic audit,
    2026-09-25/26; see _PlanContext's own comment).

    buy_list includes invention inputs as well as manufacturing and reaction
    materials. Datacores, decryptors and Tech III relics are merged in after
    _expand_all. Gross demand (needed) is the same figure invention_logistics
    shows: the full buffered demand (recommended_invention_runs, sized from
    cfg.bpc_inventory x the stock target). The Buy List nets that demand
    against stock at every location (_current_stock, manual stock included),
    so a stack already in the home hangar is not bought again. The Logistics
    Invention table still nets only against the invention station, because
    that view answers what still has to be hauled there. The two missing
    figures can differ on purpose. Every Tech II stock target on
    invention_list contributes, including targets the margin gate dropped
    from the build chain. Confirmed with the user 2026-10-08. Real T1
    blueprint runs stay off this list: they are copied from owned BPOs, and
    Logistics' T1 BPC table already covers them. See
    _merge_invention_inputs_into_buy_totals.

    Integrated special orders (include_in_production and open,
    docs/SPECIAL_ORDERS_INTEGRATION_PLAN.md D3-D6, D8, D10, D12, D13) are
    planned next to the stock targets:
    - Their top-level quantity is netted against _current_stock first,
      oldest order first (_claim_integrated_order_demand); a stock target for
      the same item sees only what is left (InventoryRow.current_stock) and
      reports the claim as reserved_for_orders.
    - Demand runs through two _expand_all passes sharing one stock ledger:
      the order pass first with base_runs={} (no overbuild buffer anywhere
      below order demand), then the stock-target pass with today's buffer.
      Runs are rounded up per pass, so an item both need can get one extra
      run.
    - Order demand skips the min_margin gate.
    - A Tech II item gets one invention row; order runs are added to the
      buffered stock-target BPC target unbuffered (special_order_runs).
    - Build/Buy List rows carry special_order_quantity from the order pass;
      'order_progress' lists each line item's claim (order_id, note,
      type_id, type_name, ordered, covered, remaining).
    With no integrated order everything above is a no-op.

    Track B (2026-09-11): HTTP entry is do_refresh_production — see that
    docstring for the live timing and why this was not moved onto
    pipeline_runner. Do not hang a progress_callback on _PlanContext /
    _expand_all; those are shared with other callers."""
    integrated_rows = storage.list_integrated_special_order_items()
    ctx = _PlanContext(cfg, extra_type_ids=[row[2] for row in integrated_rows])
    stock_targets, manual_stock, manual_overrides, selected_decryptors = (
        ctx.stock_targets, ctx.manual_stock, ctx.manual_overrides, ctx.selected_decryptors)
    home, jita, cost_indices, adjusted_prices = ctx.home, ctx.jita, ctx.cost_indices, ctx.adjusted_prices

    cost_memo: dict[int, Optional[float]] = {}
    t2_memo: dict[int, tuple[float, float, Optional[str]]] = {}
    # Which Reaction products _unit_cost found cheaper to source via their
    # "Unrefined X" alchemy formula than via the normal recipe - see
    # _unit_cost/_expand_all's own docstrings.
    alchemy_memo: dict[int, bool] = {}
    # Dynamic stock targets (docs/DYNAMIC_STOCK_TARGETS_PLAN.md section 8): swap
    # in today's frozen effective home-market values *before* _base_runs, so
    # the overbuild buffer and the shortfall below size from the same numbers
    # (P-06). Uses the memos created just above so nothing is priced twice
    # (P-07). With the switch off, or no dynamic row, this is a no-op.
    stock_targets = ctx.stock_targets = dynamic_targets.apply_dynamic_targets(
        cfg, ctx, cost_memo, t2_memo, alchemy_memo)
    inventory: list[InventoryRow] = []
    invention_list: list[InventionNeedRow] = []
    # Ledger of how much of each type_id's *own* current stock has already
    # been counted toward some demand this run - threaded through _expand_all
    # (see its docstring) so a component needed by two different branches
    # doesn't have the same physical stock counted against both. Also seeded
    # below for top-level stock targets (their own missing-vs-target math
    # doesn't go through _expand_all, but they can *also* be a shared
    # material elsewhere in the tree).
    stock_used: dict[int, float] = {}
    # Stock-oblivious sizing baseline for _expand_all's overbuild buffer (see
    # _base_runs/_expand_all docstrings) - computed once, up front, over
    # *every* stock target's full backup+home+Jita total, not just what's
    # currently missing (the buffer must reflect the steady-state target, not
    # today's snapshot).
    base_runs = _base_runs(cfg, home, jita, manual_overrides, cost_memo, selected_decryptors, t2_memo,
                            cost_indices, adjusted_prices, stock_targets, alchemy_memo)
    target_seed: dict[int, float] = {}
    # {type_id: total pre-stock/pre-listing target}, for the Buy List's "on
    # hand %" column (see _expand_all's gross_demand param) - seeded here
    # with each top-level stock target's own raw backup+home+Jita target
    # (missing's ancestor, before _total_missing's netting), since
    # _expand_all only tracks this for materials reached via recursion, not
    # for the initial seed entries themselves.
    gross_demand: dict[int, float] = {}

    # Integrated orders claim finished units first (D3/D13); the claimed
    # units go into stock_used so no later reach of the same type_id counts
    # them again.
    order_seed, order_type_names, reserved, order_progress = _claim_integrated_order_demand(
        manual_stock, cfg, integrated_rows)
    for type_id, qty in reserved.items():
        stock_used[type_id] = stock_used.get(type_id, 0.0) + qty
    for row in order_progress:
        gross_demand[row["type_id"]] = gross_demand.get(row["type_id"], 0.0) + row["ordered"]
    # Order quantity not yet folded into a stock target's invention row.
    invention_order_qty = dict(order_seed)

    for type_id, type_name, backup_stock, home_market_stock, jita_market_stock in stock_targets:
        activity, bp = classify_activity(type_id)
        current_stock = _current_stock(type_id, manual_stock, cfg, bp)
        reserved_here = reserved.get(type_id, 0.0)
        available = max(0.0, current_stock - reserved_here)
        missing, target_reserve = _stock_allocation(
            type_id, backup_stock, home_market_stock, jita_market_stock, available, cfg)
        # Stock committed to this target (backup plus what covers its home/Jita
        # listing shortfall) is not also handed to other jobs as a material.
        stock_used[type_id] = stock_used.get(type_id, 0.0) + target_reserve
        inventory.append(InventoryRow(
            type_id=type_id, type_name=type_name, activity=activity,
            backup_stock=backup_stock, current_stock=available, total_missing=missing,
            reserved_for_orders=reserved_here,
        ))

        # Every configured Tech II stock target gets an invention-needs row,
        # independent of whether it's currently missing or whether the
        # buy-vs-build gate below would pick "Buy" for it right now - the
        # point of this list is forward planning ("what would it take to
        # invent enough BPCs for this stock target"), not just today's
        # Bauliste (see plan_production docstring). Stockpile % is against
        # backup+home+Jita (not backup_stock alone) - see _invention_need_row.
        # An integrated order for the same item joins this row (D10).
        invention_row = _invention_need_row(
            type_id, type_name, activity, bp, missing,
            backup_stock + (home_market_stock or 0) + (jita_market_stock or 0),
            cfg, home, jita, selected_decryptors, t2_memo,
            bpc_buffer_multiplier=cfg.bpc_inventory,
            extra_target_quantity=invention_order_qty.pop(type_id, 0.0),
        )
        if invention_row is not None:
            invention_list.append(invention_row)

        if missing > 0:
            _unit_cost(type_id, cfg, home, jita, cost_memo, selected_decryptors, t2_memo, cost_indices,
                        adjusted_prices, 0, alchemy_memo)

            # Gate: a stock target's demand only feeds the Bauliste at all if
            # building it clears cfg.min_margin - confirmed with the user
            # (2026-08-01): if building isn't profitable, buying isn't
            # assumed to be either (both paths ultimately compete on the
            # same C-J sell price), so an unprofitable item's demand is
            # dropped entirely rather than falling back to "buy it anyway" -
            # it simply isn't fulfilled until margin recovers. This used to
            # force a "Buy" override instead (margin_forced_buy) - real bug
            # reported live: Ishtar/Golem (margin 2.5%/10.7%, both below the
            # 15% default) showed up as Buy List entries costing ~10B ISK
            # each purely because building wasn't profitable enough, which
            # made no sense to the user ("wenn es sich nicht lohnt sie zu
            # bauen, wieso sollte ich sie kaufen?"). total_missing (above,
            # InventoryRow) still reports the real shortfall regardless of
            # margin - this gate only controls whether that shortfall turns
            # into an actual buy/build recommendation.
            skip_due_to_margin = False
            if bp is not None and type_id not in manual_overrides:
                margin = _build_margin(type_id, cost_memo.get(type_id), jita_market_stock, home, jita, cfg)
                if margin is not None and margin < cfg.min_margin:
                    skip_due_to_margin = True

            if not skip_due_to_margin:
                # Capacity mode: Reaction stock targets seed the pre-stock
                # shortfall so the solver nets on_hand/incoming once.
                if cfg.reaction_capacity_enabled and activity == "Reaction":
                    target_seed[type_id] = _reaction_capacity_gross_demand(
                        type_id, backup_stock, home_market_stock, jita_market_stock, missing, cfg)
                else:
                    target_seed[type_id] = missing
                gross_demand[type_id] = gross_demand.get(type_id, 0.0) + (
                    backup_stock + (home_market_stock or 0.0) + (jita_market_stock or 0.0))

    # Order-only Tech II items: their invention row invents exactly the
    # ordered quantity (D6).
    for type_id, qty in invention_order_qty.items():
        activity, bp = classify_activity(type_id)
        invention_row = _invention_need_row(
            type_id, order_type_names.get(type_id, str(type_id)), activity, bp, 0.0, 0.0,
            cfg, home, jita, selected_decryptors, t2_memo,
            bpc_buffer_multiplier=1.0, extra_target_quantity=qty,
        )
        if invention_row is not None:
            invention_list.append(invention_row)
    # No margin gate on order demand (D5): an order is delivered either way.
    for type_id in order_seed:
        _unit_cost(type_id, cfg, home, jita, cost_memo, selected_decryptors, t2_memo, cost_indices,
                    adjusted_prices, 0, alchemy_memo)

    # Byproduct discovery pass: alchemy jobs drop a second material out of
    # their reprocess step (Mercury, Hafnium, ...) that really does offset
    # demand elsewhere in this same plan - but _expand_all resolves demand
    # breadth-first from stock targets downward, and a Reaction product sits
    # near the bottom of that walk, so a credit generated while resolving it
    # would arrive after the shallower rounds that needed the byproduct were
    # already netted and locked in. Running the walk once with no overlay
    # first, then feeding the byproducts it found into the real walk as
    # static stock, makes that ordering irrelevant. Same "stock-oblivious
    # pre-pass feeding the real pass" shape _base_runs above already uses.
    # One pass, not an iterated fixed point - a deliberate approximation
    # (the overlay can only shrink demand, so a second round would at most
    # shave a little more off). Runs on the combined order + stock-target
    # seed.
    #
    # When reaction_capacity_enabled (docs/REACTION_CAPACITY_PLAN.md phase 3)
    # the overlay comes from the solver's alchemy runs instead - the
    # provisional expand would still build every reaction without a slot cap.
    capacity_on = bool(cfg.reaction_capacity_enabled)
    byproduct_stock: dict[int, float] = {}
    reaction_demand: dict[int, float] = {}
    capacity_reason: dict[int, str] = {}
    isk_given_up: dict[int, Optional[float]] = {}
    reaction_meta: dict[tuple[int, int, int], dict] = {}
    reaction_block: Optional[dict] = None

    if capacity_on:
        # Collect demand at the reaction boundary (stock netting above it
        # unchanged). Solve once; byproduct overlay from the solution feeds
        # the input walk so fuel/moon materials still plan as manufacturing.
        order_buy, order_runs = _expand_all(
            order_seed, cfg, home, jita, manual_overrides, cost_memo,
            selected_decryptors, t2_memo, manual_stock, stock_used, {},
            gross_demand, cost_indices=cost_indices, alchemy_memo=alchemy_memo,
            stop_at_reactions=True, reaction_demand=reaction_demand)
        # The order pass's own reaction demand, before the stock targets add
        # theirs: the solver pools both (order share: order_runs_from_plan).
        order_reaction_demand = dict(reaction_demand)
        reaction_buffer: dict[int, float] = {}
        buy_totals, build_runs = _expand_all(
            target_seed, cfg, home, jita, manual_overrides, cost_memo,
            selected_decryptors, t2_memo, manual_stock, stock_used, base_runs,
            gross_demand, cost_indices=cost_indices, alchemy_memo=alchemy_memo,
            stop_at_reactions=True, reaction_demand=reaction_demand,
            reaction_buffer=reaction_buffer)
        for type_id, qty in order_buy.items():
            buy_totals[type_id] = buy_totals.get(type_id, 0.0) + qty
        for key, runs in order_runs.items():
            build_runs[key] = build_runs.get(key, 0) + runs

        chain_choice = _load_reaction_chain_choices()
        cycle_demand, cycle_info = _reaction_cycle_demand(
            cfg, stock_targets, target_seed, home, jita, manual_overrides, cost_memo,
            selected_decryptors, t2_memo, manual_stock, cost_indices, adjusted_prices, alchemy_memo)
        value_seed = dict(target_seed)
        for type_id, qty in order_seed.items():
            value_seed[type_id] = value_seed.get(type_id, 0.0) + qty
        layer, window, state, rplan = reaction_capacity.solve_cached(
            ctx, cfg, reaction_demand, cost_memo, chain_choice=chain_choice,
            cycle_demand=cycle_demand, buffer=reaction_buffer,
            value_per_unit=_reaction_unit_values(
                value_seed, cfg, home, jita, manual_overrides, cost_memo, t2_memo, cost_indices))
        byproduct_stock = _alchemy_byproduct_stock(
            reaction_capacity.alchemy_build_runs_from_plan(layer, rplan), cost_indices)

        r_builds, r_buys, capacity_reason, isk_given_up, recipe_by_key = (
            reaction_capacity.apply_plan_to_build_buy(
                layer, rplan, cost_memo=cost_memo, home=home, jita=jita, cfg=cfg))
        reaction_order_runs, _reaction_order_ids = reaction_capacity.order_runs_from_plan(
            layer, window, rplan, order_reaction_demand)
        for key, runs in r_builds.items():
            build_runs[key] = build_runs.get(key, 0) + runs
            recipe = recipe_by_key.get(key)
            if recipe is None:
                continue
            alloc = next((a for a in rplan.recipes if a.recipe_key == recipe.key), None)
            reaction_meta[key] = {
                "reaction_jobs": alloc.jobs if alloc else None,
                "reaction_runs_per_job": alloc.runs_per_job if alloc else None,
                "formulas_owned": recipe.owned_formulas,
                "formulas_needed": (alloc.jobs if alloc else None),
                "formulas_needed_next_window": (alloc.formulas_needed_next_window if alloc else None),
                "formulas_to_buy": (alloc.formulas_to_buy if alloc else None),
            }
            order_share = _whole_order_runs(reaction_order_runs.get(recipe.key, 0.0), runs)
            if order_share > 0:
                order_runs[key] = order_runs.get(key, 0) + order_share
        for type_id, qty in r_buys.items():
            buy_totals[type_id] = buy_totals.get(type_id, 0.0) + qty
        # The walk records only the direct demand of a reaction product; what
        # W1 reaction jobs consume of it as an input (Ferrofluid in Ferrogel)
        # belongs to its gross need too, or the Buy List's on-hand column
        # reads 0 % although most of it is in the hangar.
        for type_id, qty in reaction_capacity.layer_input_demand_from_plan(layer, rplan).items():
            gross_demand[type_id] = gross_demand.get(type_id, 0.0) + qty

        # Moon materials / fuel blocks consumed by W1 runs → normal walk.
        # _expand_all never nets its seed against stock (stock-target seeds
        # arrive pre-netted), so net the consumption here first.
        reaction_inputs = reaction_capacity.input_demand_from_plan(layer, rplan)
        input_seed = _net_seed_against_stock(
            reaction_inputs, manual_stock, cfg, stock_used,
            _byproduct_stock_for_reaction_inputs(byproduct_stock, reaction_inputs), gross_demand)
        if input_seed:
            input_buy, input_runs = _expand_all(
                input_seed, cfg, home, jita, manual_overrides, cost_memo,
                selected_decryptors, t2_memo, manual_stock, stock_used, base_runs,
                gross_demand, cost_indices=cost_indices, alchemy_memo=alchemy_memo,
                byproduct_stock=byproduct_stock)
            for type_id, qty in input_buy.items():
                buy_totals[type_id] = buy_totals.get(type_id, 0.0) + qty
            for key, runs in input_runs.items():
                build_runs[key] = build_runs.get(key, 0) + runs
    else:
        if any(alchemy_memo.values()):
            combined_seed = dict(target_seed)
            for type_id, qty in order_seed.items():
                combined_seed[type_id] = combined_seed.get(type_id, 0.0) + qty
            _, provisional_runs = _expand_all(combined_seed, cfg, home, jita, manual_overrides, cost_memo,
                                               selected_decryptors, t2_memo, manual_stock, dict(stock_used), base_runs,
                                               cost_indices=cost_indices, alchemy_memo=alchemy_memo)
            byproduct_stock = _alchemy_byproduct_stock(provisional_runs, cost_indices)

        # Two passes over one stock ledger (D4): orders first with an empty
        # base_runs, so nothing below order demand gets an overbuild buffer, then
        # the stock targets with today's buffer against whatever stock is left.
        order_buy, order_runs = _expand_all(order_seed, cfg, home, jita, manual_overrides, cost_memo,
                                            selected_decryptors, t2_memo, manual_stock, stock_used, {},
                                            gross_demand, cost_indices=cost_indices, alchemy_memo=alchemy_memo,
                                            byproduct_stock=byproduct_stock)
        buy_totals, build_runs = _expand_all(target_seed, cfg, home, jita, manual_overrides, cost_memo,
                                              selected_decryptors, t2_memo, manual_stock, stock_used, base_runs,
                                              gross_demand, cost_indices=cost_indices, alchemy_memo=alchemy_memo,
                                              byproduct_stock=byproduct_stock)
        for type_id, qty in order_buy.items():
            buy_totals[type_id] = buy_totals.get(type_id, 0.0) + qty
        for key, runs in order_runs.items():
            build_runs[key] = build_runs.get(key, 0) + runs

    # After _expand_all so stock_used already records manufacturing
    # consumption, and before _build_buy_list so Sorting's persisted pot
    # (save_latest_buy_list below) includes these rows. Stocked relics of a
    # less profitable grade are used before the best grade is bought.
    invention_list = _use_stocked_relics(invention_list, cfg, home, jita, selected_decryptors, manual_stock)
    _merge_invention_inputs_into_buy_totals(
        invention_list, buy_totals, gross_demand, stock_used, manual_stock, cfg)

    buy_list = _build_buy_list(
        buy_totals, gross_demand, cfg, home, jita,
        capacity_reason=capacity_reason or None,
        isk_given_up=isk_given_up or None)
    _annotate_build_option(buy_list, cfg, home, jita, manual_overrides, cost_memo, selected_decryptors,
                           t2_memo, cost_indices, adjusted_prices, alchemy_memo=alchemy_memo)
    _annotate_open_buy_orders(buy_list, cfg)
    build_list = _build_build_list(
        build_runs, cost_memo, t2_memo, cfg, home, cost_indices, adjusted_prices,
        reaction_meta=reaction_meta or None)
    _annotate_special_order_quantities(buy_list, build_list, order_buy, order_runs)

    if capacity_on and reaction_block is None:
        component_slot_days = sum(
            (e.job_time_seconds / 86400.0)
            for e in build_list
            if e.job_category in ("Advanced Components", "Capital Components")
        )
        reaction_block = reaction_capacity.plan_payload(
            rplan, state, cfg, component_slot_days=component_slot_days,
            w2_demand=cycle_info)

    invention_list.sort(key=lambda e: e.recommended_invention_runs, reverse=True)

    # Persist the current buy list for Sorting's material pot
    # (sorting/engine._material_wanted_by_type reads storage.load_latest_buy_list
    # instead of recomputing plan_production - no fresh ESI/Goonmetrics from
    # that read path). Only this function, not plan_asset_optimized / 
    # plan_special_order: those are a different shape, and "the buy list" the
    # Sorting tool means is specifically plan_production / do_refresh_production.
    # Skip the write when quotes or job-cost inputs are missing so a price
    # outage cannot replace a good pot with zero-ISK finished goods.
    if getattr(ctx, "prices_available", True) and getattr(ctx, "job_costs_reliable", True):
        storage.save_latest_buy_list([(e.type_id, e.quantity) for e in buy_list])
    else:
        log.warning(
            "Skipping save_latest_buy_list (prices_available=%s, job_costs_reliable=%s)",
            getattr(ctx, "prices_available", True),
            getattr(ctx, "job_costs_reliable", True),
        )

    result = {"inventory": inventory, "buy_list": buy_list, "build_list": build_list, "invention_list": invention_list,
              **_reliability_fields(ctx),
              "order_progress": order_progress}
    if reaction_block is not None:
        result["reaction_capacity"] = reaction_block
    return result


def _load_reaction_chain_choices() -> dict[int, str]:
    """Per-product buy/wait choices (D10). Missing = buy."""
    return storage.load_reaction_chain_choices()


@storage.with_batch_session()
@with_planner_reads
def plan_special_order(items: list[tuple[int, str, float]], cfg: ProductionConfig,
                        net_against_stock: bool) -> dict:
    """One-off order variant of plan_production - seeded from `items`
    ((type_id, type_name, quantity) tuples, a Special Order's own line
    items) instead of storage.load_stock_targets(). Reuses the exact same
    buy-vs-build/pricing/invention engine (_PlanContext, _base_runs,
    _expand_all, _build_buy_list/_build_build_list) so the two Baulisten
    can never drift apart on *how* they price or decide build-vs-buy - only
    on *what* demand they start from and how stock is (or isn't) netted.

    Three deliberate differences from plan_production, confirmed with the
    user:
    - No component_overbuild buffer: _expand_all is called with
      component_overbuild=0.0 (confirmed 2026-09-16, found while diagnosing
      a cost mismatch against an external reference tool for a Leviathan
      order - the ~70% stock-cushion buffer applied to every build-chain
      level, see _expand_all's own docstring, was silently inflating a
      one-off order's material/job quantities by roughly (1 +
      component_overbuild) per buffered level). That cushion exists so a
      *standing* Bauliste doesn't get built down to exactly zero run after
      run - a one-off order has no ongoing replenishment to cushion, so it
      should reflect exactly what this order needs, no more. plan_
      production/plan_asset_optimized are unaffected (still read cfg.
      component_overbuild as before) - this is scoped to plan_special_
      order's own _expand_all call only.
    - No margin gate: an order must be fulfilled regardless of whether
      building clears cfg.min_margin - margin is still visible on each
      BuildJobEntry, just never used to drop an item from the result.
    - `net_against_stock` (per order, not per line item) picks between two
      whole-order modes: False (default) plans "from scratch", entirely
      ignoring current stock (_expand_all's ignore_current_stock=True);
      True nets *component/material* demand against real ESI-synced stock
      the same way plan_production does - but never the line items'
      own top-level quantity itself (confirmed with the user, 2026-09-02:
      "wenn der current stock mit in Betracht gezogen wird, soll trotzdem
      die gewünschte Menge produziert werden, nicht das Endprodukt mit aus
      den Assets ziehen" - the customer ordered N units, so N units get
      built/bought fresh regardless of how many finished units happen to
      already be sitting in the hangar; those existing units aren't
      reserved/claimed by this order at all). True also triggers a
      stock_overlap_warning: every item that's both reachable from this
      order's own material tree AND from the configured stock_targets' own
      tree AND currently has stock on hand right now - a heads-up that the
      same physical stock might get "claimed" by both this order and a
      separately-computed regular Bauliste, which don't otherwise know
      about each other. This is a structural/currently-in-stock signal,
      not a precise "did the regular plan actually consume it" check (that
      would need re-running plan_production itself)."""
    ctx = _PlanContext(cfg, extra_type_ids=[type_id for type_id, _name, _qty in items])
    manual_stock, manual_overrides, selected_decryptors = ctx.manual_stock, ctx.manual_overrides, ctx.selected_decryptors
    home, jita, cost_indices, adjusted_prices = ctx.home, ctx.jita, ctx.cost_indices, ctx.adjusted_prices

    cost_memo: dict[int, Optional[float]] = {}
    t2_memo: dict[int, tuple[float, float, Optional[str]]] = {}
    invention_list: list[InventionNeedRow] = []
    line_items: list[SpecialOrderLineItem] = []
    # Nothing seeded here for the order's own top-level items (unlike
    # plan_production's equivalent ledger) - their own current stock is
    # deliberately never consulted at all (see docstring above), so there's
    # no risk of double-claiming it against a downstream material's own
    # netting. _expand_all still threads this through/mutates it normally
    # for materials *below* the seed level.
    stock_used: dict[int, float] = {}

    synthetic_stock_targets = [(type_id, type_name, quantity, 0, 0) for type_id, type_name, quantity in items]
    base_runs = _base_runs(cfg, home, jita, manual_overrides, cost_memo, selected_decryptors, t2_memo,
                            cost_indices, adjusted_prices, synthetic_stock_targets)

    seed_missing: dict[int, float] = {}
    gross_demand: dict[int, float] = {}

    for type_id, type_name, quantity in items:
        activity, bp = classify_activity(type_id)
        # Always the full ordered quantity - see docstring's "never the line
        # items' own top-level quantity" note. `missing` is kept as its own
        # name (matching plan_production's equivalent local var) purely for
        # symmetry with the invention-row math below, which is written in
        # terms of "how much is missing" - here that's simply "all of it".
        missing = quantity
        line_items.append(SpecialOrderLineItem(type_id=type_id, type_name=type_name, quantity=quantity))

        # Tech II/III line item: same InventionNeedRow constructor as
        # plan_production (_invention_need_row). Stockpile % is against this
        # order's own quantity - there is no backup+home+Jita standing target.
        # bpc_buffer_multiplier stays at the default 1.0: a one-off order
        # invents exactly the ordered quantity, regardless of cfg.bpc_inventory.
        invention_row = _invention_need_row(
            type_id, type_name, activity, bp, missing, missing,
            cfg, home, jita, selected_decryptors, t2_memo,
        )
        if invention_row is not None:
            invention_list.append(invention_row)

        if missing > 0:
            _unit_cost(type_id, cfg, home, jita, cost_memo, selected_decryptors, t2_memo, cost_indices, adjusted_prices)
            # No margin gate here (see docstring) - every missing quantity
            # feeds the Buy/Build result regardless of cfg.min_margin.
            seed_missing[type_id] = missing
            gross_demand[type_id] = gross_demand.get(type_id, 0.0) + quantity

    buy_totals, build_runs = _expand_all(seed_missing, cfg, home, jita, manual_overrides, cost_memo,
                                          selected_decryptors, t2_memo, manual_stock, stock_used, base_runs,
                                          gross_demand, ignore_current_stock=not net_against_stock,
                                          component_overbuild=0.0, cost_indices=cost_indices)

    # Confirmed with the user (2026-09-02): a material fully covered by
    # current stock (net_needed <= 0, so _expand_all never queues it into a
    # further round - no buy-vs-build decision is ever made for it, it just
    # silently never reaches buy_totals/build_runs at all) must still be
    # visible on the Buy List at quantity 0/100% on-hand, not simply
    # omitted - "what does this order need" should stay a complete picture
    # even when everything's already on hand. Only meaningful when
    # net_against_stock is actually netting anything at all; in "from
    # scratch" mode nothing is ever fully covered by definition
    # (ignore_current_stock=True above). gross_demand already has a real,
    # pre-netting entry for every material _expand_all ever pooled a target
    # for (mutated unconditionally, before the stock check) - so the
    # "touched but never sourced" set is exactly the fully-covered ones.
    # Classified via the same _buy_or_build_decision every other material
    # goes through (unit economics don't depend on quantity, so this is the
    # same decision a nonzero net_needed would have produced) - a material
    # that would've been Built, not Bought, is left out here, matching the
    # Build List's own unchanged "nothing to build" omission for those.
    if net_against_stock:
        build_product_ids = {product_type_id for _bp_id, _act_id, product_type_id in build_runs}
        for type_id, gross in gross_demand.items():
            if gross <= 0 or type_id in buy_totals or type_id in build_product_ids:
                continue
            _, m_bp = classify_activity(type_id)
            if _buy_or_build_decision(type_id, cfg, home, jita, manual_overrides, cost_memo, m_bp, 0) == "Buy":
                buy_totals[type_id] = 0.0

    buy_list = _build_buy_list(buy_totals, gross_demand, cfg, home, jita)
    _annotate_build_option(buy_list, cfg, home, jita, manual_overrides, cost_memo, selected_decryptors,
                           t2_memo, cost_indices, adjusted_prices)
    build_list = _build_build_list(build_runs, cost_memo, t2_memo, cfg, home, cost_indices, adjusted_prices)
    invention_list.sort(key=lambda e: e.recommended_invention_runs, reverse=True)

    stock_overlap_warning: list[StockOverlapWarningRow] = []
    if net_against_stock:
        order_closure = _structural_material_closure(type_id for type_id, _n, _q in items)
        targets_closure = _structural_material_closure(t[0] for t in storage.load_stock_targets())
        for type_id in sorted(order_closure & targets_closure):
            _, m_bp = classify_activity(type_id)
            stock = _current_stock(type_id, manual_stock, cfg, m_bp)
            if stock > 0:
                sde_type = storage.get_sde_type(type_id)
                name = sde_type[2] if sde_type else str(type_id)
                stock_overlap_warning.append(StockOverlapWarningRow(type_id=type_id, type_name=name, current_stock=stock))

    return {
        "line_items": line_items, "buy_list": buy_list, "build_list": build_list,
        "invention_list": invention_list, "stock_overlap_warning": stock_overlap_warning,
        # T2-02 (business-logic audit, 2026-09-25/26): False means ESI's
        # adjusted-price fetch failed this run, so every build_list row's
        # job_cost - and this page's own "Total Job Cost"/"Gesamt" sum -
        # silently reads 0 rather than its real value. See _PlanContext.
        **_reliability_fields(ctx),
    }


# Job categories eligible for a slot-split recommendation (user request
# 2026-08-15: "only for components and reactions") - Equipment/Ships/Drones
# aren't included even though they're also Manufacturing-activity jobs.
_SLOT_RECOMMENDATION_CATEGORIES = frozenset({"Reactions", "Advanced Components", "Capital Components"})


def _free_slots_by_category() -> dict[str, int]:
    """Total free (total - currently used) industry job slots right now,
    summed across every registered producer character, keyed by
    constants.SLOT_CATEGORY_LABELS value ("Manufacturing"/"Reactions"/
    "Science") - feeds AssetPlanJob.recommended_slots below. A shared, finite
    pool across every job in that category - this only computes the pool
    size, doesn't partition it between competing jobs (see
    recommended_slots' own docstring for that simplification).

    GitHub issue #39: skips any character flagged excluded_from_planning
    (e.g. an alt kept registered for ESI sync/asset visibility but not
    actually meant to run production jobs) - their slots never enter this
    pool or the asset-optimized split below."""
    totals: dict[str, int] = {}
    for row in character_slot_overview():
        if row.excluded_from_planning:
            continue
        totals[row.job_type] = totals.get(row.job_type, 0) + row.free_slots
    return totals


def _stock_on_hand_at(type_id: int, location_id: int, cfg: ProductionConfig) -> float:
    """Physically on-hand stock at one structure: ESI assets there (same
    hangar-flag and intake filters as _stock_on_hand), manual stock entered
    for that location or without one (location_id 0 - where it lies is
    unknown, so it may serve any location; the readiness ledger's total cap
    keeps it from being used twice), plus the asset-lag correction for jobs
    at that structure."""
    esi = _stock_at_location(
        type_id, location_id, allowed_flags=cfg.stock_hangar_flags,
        exclude_intake_at_location_id=cfg.home_location_id)
    return (max(0.0, esi + _asset_lag_delta(type_id, location_id))
            + _manual_stock_at(type_id, 0))


class _ReadinessLedger:
    """On-hand units already promised to a "Ready Now" run during one
    plan_asset_optimized call.

    Without location mode every claim is location-less and this is exactly
    the old per-type dict against _stock_on_hand. With location mode
    (ProductionConfig.asset_plan_ready_at_build_location) a claim names the
    build structure of the claiming job's category; it may only use stock
    at that structure and is also bounded by the type's total, so a unit
    is never promised twice (a location-less claim - a category without a
    configured structure - draws from the total)."""

    def __init__(self, manual_stock: dict[int, float], cfg: ProductionConfig,
                 initial_used: Optional[dict[int, float]] = None):
        self._manual_stock = manual_stock
        self._cfg = cfg
        self._total_used: dict[int, float] = dict(initial_used or {})
        self._loc_used: dict[tuple[int, int], float] = {}
        self._total_on_hand: dict[int, float] = {}
        self._loc_on_hand: dict[tuple[int, int], float] = {}

    def _total(self, type_id: int) -> float:
        if type_id not in self._total_on_hand:
            self._total_on_hand[type_id] = _stock_on_hand(type_id, self._manual_stock, self._cfg)
        return self._total_on_hand[type_id]

    def free_total(self, type_id: int) -> float:
        return max(0.0, self._total(type_id) - self._total_used.get(type_id, 0.0))

    def available(self, type_id: int, location_id: Optional[int]) -> float:
        free = self.free_total(type_id)
        if location_id is None:
            return free
        key = (type_id, location_id)
        if key not in self._loc_on_hand:
            self._loc_on_hand[key] = _stock_on_hand_at(type_id, location_id, self._cfg)
        return min(free, max(0.0, self._loc_on_hand[key] - self._loc_used.get(key, 0.0)))

    def claim(self, type_id: int, location_id: Optional[int], qty: float) -> None:
        if qty <= 0:
            return
        self._total_used[type_id] = self._total_used.get(type_id, 0.0) + qty
        if location_id is not None:
            key = (type_id, location_id)
            self._loc_used[key] = self._loc_used.get(key, 0.0) + qty

    def elsewhere(self, type_id: int, location_id: Optional[int], shortfall: float) -> float:
        """Of `shortfall`, how much lies free outside `location_id` (0 for a
        location-less claim - it already sees every location)."""
        if location_id is None or shortfall <= 0:
            return 0.0
        return min(shortfall, max(0.0, self.free_total(type_id) - self.available(type_id, location_id)))


# Readiness order by job category (user decision 2026-11-07): reactions,
# then Advanced Components, then Capital Components, then everything else
# (end products and uncategorized intermediates).
_READINESS_TIERS = {"Reactions": 0, "Advanced Components": 1, "Capital Components": 2}


def _readiness_tier(type_id: int) -> int:
    return _READINESS_TIERS.get(job_category(type_id), len(_READINESS_TIERS))


def _allocate_ready_runs(
    requests: list[tuple],
    coverage_by_id: dict[int, Optional[float]],
    ledger: "_ReadinessLedger",
    build_location: Callable[[int], Optional[int]],
    tier: Callable[[int], int] = _readiness_tier,
    extra_pool: Optional[dict[int, float]] = None,
    pool_out: Optional[dict] = None,
) -> tuple[dict, dict]:
    """Hands physically on-hand stock to jobs as ready runs.

    `requests` are (key, type_id, runs, [(material_id, bare qty)]); the key
    tells apart one type that is a job at two tree depths. Jobs go by
    category tier first (_readiness_tier: reactions, Advanced Components,
    Capital Components, the rest), then by how far behind they are: lowest
    stock_coverage first (None counts as covered), then fewer runs, then
    type id. Each job takes, from every one of its direct materials, only
    what its scarcest material lets it start (floor of runs x the smallest
    covered fraction); the rest stays for the next job. Decided with the
    user 2026-11-07: the old smallest-claim-first split per material and
    per round starved the biggest backlog every time (Scalar Capacitor Unit
    got no Fullerides at all), let end products take an intermediate before
    the components that need it, and parked a material on a job another
    material blocked anyway. A partly covered job still starts its covered
    runs, so filling whole claims first gained nothing.

    Jobs without a claim are fully ready. Claims go through `ledger` at the
    job's build location (location mode), so no unit is promised twice.
    Returns ({key: ready runs}, {key: blockers}); a blocker's `covered` is
    what was free for that job at its turn, so a material that was
    available stays off the list even when the job took less of it.

    `extra_pool` ({type_id: units}, consumed in place) is stock that is not
    in the hangar yet but will be before the runs start: capacity-mode
    reactions pass the output of reaction jobs ending before the window
    (reaction_capacity.WindowState.on_hand_from_jobs, user decision
    2026-12-18). A job takes hangar stock first and the pool only for the
    rest. The returned ready runs stay "startable now" (hangar only);
    `pool_out[key]` = (runs that become ready once the pool arrives,
    [AssetPlanBlocker of materials the pool covers, `from_jobs` set]).
    A blocker's `from_jobs` is the part of its shortfall the pool covers."""
    def _priority(request: tuple) -> tuple:
        key, type_id, runs, _claims = request
        coverage = coverage_by_id.get(type_id)
        return (tier(type_id), 1.0 if coverage is None else coverage, runs, type_id, str(key))

    ready_by_key: dict = {}
    blockers_by_key: dict = {}
    for key, type_id, runs, claims in sorted(requests, key=_priority):
        needs: dict[int, float] = {}
        for material_id, qty in claims:
            if qty > 0:
                needs[material_id] = needs.get(material_id, 0.0) + qty
        location_id = build_location(type_id)
        reachable: dict[int, float] = {}
        from_pool: dict[int, float] = {}
        fraction = 1.0
        fraction_total = 1.0
        for material_id, qty in needs.items():
            reachable[material_id] = min(qty, ledger.available(material_id, location_id))
            fraction = min(fraction, reachable[material_id] / qty)
            if extra_pool is not None:
                from_pool[material_id] = min(
                    qty - reachable[material_id], max(0.0, extra_pool.get(material_id, 0.0)))
                fraction_total = min(
                    fraction_total, (reachable[material_id] + from_pool[material_id]) / qty)
        ready = math.floor(runs * fraction + 1e-9) if runs > 0 else 0
        ready_total = ready
        if extra_pool is not None and runs > 0:
            ready_total = max(ready, math.floor(runs * fraction_total + 1e-9))
        ready_by_key[key] = ready
        pool_covered: list[AssetPlanBlocker] = []
        for material_id, qty in needs.items():
            want = math.ceil(qty * ready_total / runs - 1e-9) if runs > 0 else 0.0
            take = min(reachable[material_id], want)
            ledger.claim(material_id, location_id, take)
            if extra_pool is not None:
                pool_take = min(from_pool[material_id], max(0.0, want - take))
                if pool_take > 0:
                    extra_pool[material_id] = extra_pool.get(material_id, 0.0) - pool_take
        blockers: list[AssetPlanBlocker] = []
        for material_id, qty in needs.items():
            covered = reachable[material_id]
            if covered + 1e-9 >= qty:
                continue
            sde_material = storage.get_sde_type(material_id)
            row = AssetPlanBlocker(
                type_id=material_id,
                type_name=sde_material[2] if sde_material else str(material_id),
                needed=qty, covered=covered,
                elsewhere=ledger.elsewhere(material_id, location_id, qty - covered),
                from_jobs=from_pool.get(material_id, 0.0),
            )
            if covered + row.from_jobs + 1e-9 >= qty:
                pool_covered.append(row)
            else:
                blockers.append(row)
        blockers_by_key[key] = blockers
        if pool_out is not None:
            pool_out[key] = (ready_total - ready, pool_covered)
    return ready_by_key, blockers_by_key


def _unlock_time_by_type(jobs: dict[int, AssetPlanJob]) -> dict[int, float]:
    """For each type_id, how much currently-blocked job time (seconds) other
    jobs in the plan would newly become workable if this job's own product
    became available - user request 2026-09-22, feeding _allocate_slots_min_makespan's
    primary priority key.

    A parent job P credits its *sole remaining same-category blocker* only -
    grouping P.blockers by whatever engine.job_category() returns for the
    blocking material (Reactions/Advanced Components/Capital Components/
    Equipment/a ship-size bucket/etc. - job_category's own full bucket list,
    not narrowed to the three slot-recommendation categories here) and
    crediting a category group only when exactly one blocker remains in it.
    Blockers with no job_category at all (a pure buy material, PI output, a
    skillbook - nothing with a blueprint) are dropped before grouping and
    never credited - user-confirmed: only *buildable* blockers count, and
    only within their own category, so a Reaction can unlock a Component
    (cross-category between P and its blocker, matches the "Reactions for
    Components" example that prompted this) but a raw-mineral shortage on
    the same job never blocks the credit, and a second unresolved Reaction
    blocker on the same job prevents crediting either one until only one is
    left. (A credited job outside Reactions/Advanced/Capital Components -
    e.g. Equipment - is harmless today: _allocate_slots_min_makespan is only
    ever consulted for jobs in _SLOT_RECOMMENDATION_CATEGORIES, so the
    credit just sits unused on that job's own unlock_time_seconds.) The
    credited amount is P's own *blocked* job time - job_time_seconds scaled
    down to just the (job_runs - runs_ready_now) portion - not P's full
    build time, since only the newly-workable portion should count toward
    "how much gets unlocked", not time that was already startable
    regardless.

    A single job can accumulate credit from multiple parents (summed) -
    e.g. one Reaction feeding into three different Component jobs that are
    each otherwise-ready credits all three amounts to that one Reaction."""
    credit: dict[int, float] = {}
    for parent in jobs.values():
        if parent.job_runs <= 0:
            continue
        by_category: dict[str, list] = {}
        for blocker in parent.blockers:
            cat = job_category(blocker.type_id)
            if cat is None:
                continue
            by_category.setdefault(cat, []).append(blocker)
        for blockers in by_category.values():
            if len(blockers) != 1:
                continue
            sole_type_id = blockers[0].type_id
            blocked_runs = parent.job_runs - parent.runs_ready_now
            if blocked_runs <= 0:
                continue
            blocked_seconds = parent.job_time_seconds * (blocked_runs / parent.job_runs)
            credit[sole_type_id] = credit.get(sole_type_id, 0.0) + blocked_seconds
    return credit


def _allocate_slots_min_makespan(
    claims: list[tuple], available: int, target_seconds: float = 0.0,
) -> dict[int, int]:
    """Splits `available` job slots (one shared pool - see
    _free_slots_by_category) across competing claims (job_type_id,
    ready_seconds, runs_ready_now, unlock_time_seconds, stock_coverage[,
    order_ready_runs]) so the whole pool finishes its ready work as early as
    possible (user request 2026-10-10, superseding the 2026-09-22 "highest
    priority job claims its whole need first" rule, which let one 2.5 h job
    take all 163 free slots while every other job waited).

    order_ready_runs (optional sixth element, default 0) is the share of
    runs_ready_now that serves integrated special orders
    (AssetPlanJob.special_order_ready_runs, SPECIAL_ORDERS_INTEGRATION_PLAN.md
    D7). A job with order runs is an "order job".

    doctrine_ready_runs (optional seventh element, default 0) is the share
    that serves stock targets in an active doctrine fitting
    (AssetPlanJob.doctrine_ready_runs). A job with doctrine runs and no
    order runs is a "doctrine job".

    1. Every job gets one slot, order jobs first, then doctrine jobs. If the
       pool is smaller than the job count, only the first `available` jobs
       in priority order start now (one slot each) and the rest wait for a
       slot to free up. Priority: order jobs, then doctrine jobs, then all
       others; within each group unlock_time_seconds
       descending (see _unlock_time_by_type - what unblocks downstream work
       starts first), then ready_seconds descending (longest first - the
       classic makespan heuristic), then stock_coverage ascending (None
       last).
    2. With target_seconds > 0 (ProductionConfig.asset_plan_slot_days_target),
       each started order job is topped up - before any other job gets its
       first slot - to the slots it needs to queue all of its order runs
       within the target (ceil(order_ready_runs / runs that fit one slot)).
       The runs over the cap that have to wait are then always stock-target
       runs, never order runs (as far as the pool allows). Doctrine jobs
       then get their first slot and the same top-up for their order +
       doctrine runs, before any other job gets its first slot. Without a
       target the top-ups are skipped.
    3. Each remaining slot goes to the started job with the longest
       per-slot time (ready_seconds / slots), never past its own
       runs_ready_now (one run per slot at most). Greedily shortening the
       current longest job is optimal for the makespan of a one-job-per-slot
       split, so no job runs longer per slot than it has to.

    Every free slot is used (as far as ready runs allow).
    target_seconds is a maximum per slot, not a reason to leave slots free
    (user request 2026-10-10): apart from step 2 it does not change this
    split (which already keeps the longest slot as short as possible), only
    how many runs go on each slot - see _slot_split.

    Returns {job_type_id: slots}, one entry per input claim, summing to at
    most `available`."""
    allocated = {type_id: 0 for type_id, *_ in claims}
    if available <= 0 or not claims:
        return allocated

    def _order_runs(claim: tuple) -> int:
        return min(claim[5], claim[2]) if len(claim) > 5 else 0

    def _doctrine_runs(claim: tuple) -> int:
        return min(claim[6], claim[2]) if len(claim) > 6 else 0

    def _tier(claim: tuple) -> int:
        if _order_runs(claim) > 0:
            return 0
        return 1 if _doctrine_runs(claim) > 0 else 2

    order = sorted(
        claims,
        key=lambda c: (_tier(c), -c[3], -c[1], c[4] is None, c[4] if c[4] is not None else 0.0),
    )
    remaining = available
    started: list[tuple] = []
    # Priority runs per tier are cumulative: the doctrine top-up also covers
    # the doctrine runs of a job that already started as an order job.
    tier_runs = (
        _order_runs,
        lambda c: min(c[2], _order_runs(c) + _doctrine_runs(c)),
    )
    for tier, priority_runs in enumerate(tier_runs):
        tier_jobs = [c for c in order if _tier(c) == tier][:remaining]
        for claim in tier_jobs:
            allocated[claim[0]] = 1
            started.append(claim)
        remaining -= len(tier_jobs)
        if target_seconds <= 0:
            continue
        for claim in list(started):
            if remaining <= 0:
                break
            type_id, ready_seconds, runs = claim[0], claim[1], claim[2]
            # Slightly inflated so float noise can never make this cap one run
            # larger than the one _slot_split later applies.
            seconds_per_run = ready_seconds / runs * (1 + 1e-9)
            fits = max(1, int(target_seconds // seconds_per_run)) if seconds_per_run > 0 else runs
            needed = min(runs, math.ceil(priority_runs(claim) / fits))
            extra = min(remaining, needed - allocated[type_id])
            if extra > 0:
                allocated[type_id] += extra
                remaining -= extra
    others_started = [c for c in order if _tier(c) == 2][:remaining]
    for claim in others_started:
        allocated[claim[0]] = 1
    remaining -= len(others_started)
    started.extend(others_started)

    heap: list[tuple[float, int, int, float, int]] = []
    for rank, claim in enumerate(started):
        type_id, ready_seconds, runs = claim[0], claim[1], claim[2]
        heap.append((-ready_seconds / allocated[type_id], rank, type_id, ready_seconds, runs))
    heapq.heapify(heap)
    while remaining > 0 and heap:
        neg_per_slot, rank, type_id, ready_seconds, runs = heapq.heappop(heap)
        if allocated[type_id] >= runs:
            continue
        allocated[type_id] += 1
        remaining -= 1
        heapq.heappush(heap, (-ready_seconds / allocated[type_id], rank, type_id, ready_seconds, runs))
    return allocated


def _slot_split(runs_ready_now: int, slots: int, seconds_per_run: float,
                target_seconds: float, max_runs: Optional[int] = None) -> tuple[int, int]:
    """(runs_per_slot, slots_at_runs_per_slot) for a job's recommended slots.

    The split adds up to exactly runs_ready_now: slots_at_runs_per_slot
    slots run runs_per_slot, the other slots one run less. A plain
    ceil(ready / slots) on every slot asked for up to slots - 1 runs more
    than the inputs cover, and capacity-mode reactions queued the solver's
    full job size on every slot (up to runs_per_job - 1 runs too many). On
    2026-12-05 the last job of many reactions could not start for lack of
    inputs because of that.

    Caps: target_seconds (ProductionConfig.asset_plan_slot_days_target, a
    hard maximum per slot, user request 2026-10-10) and max_runs (the
    reaction solver's job size). When a cap binds, every slot runs the cap
    and the runs over it wait for the next round. At least one run, even
    if a single run is longer than the target (nothing smaller can be
    queued). target_seconds <= 0 = no time cap."""
    even = math.ceil(runs_ready_now / slots)
    cap: Optional[int] = None
    if target_seconds > 0 and seconds_per_run > 0:
        cap = max(1, int(target_seconds // seconds_per_run))
    if max_runs is not None and max_runs > 0:
        cap = max_runs if cap is None else min(cap, max_runs)
    if cap is not None and even > cap:
        return cap, slots
    return even, runs_ready_now - (even - 1) * slots


def _solver_job_size(runs: int, jobs: int, fit: int) -> tuple[int, int]:
    """(jobs, runs per job) of one solved reaction recipe for the slot split.

    Runs per job is the solver's largest job, ceil(runs / jobs), capped at
    the runs that fit into one cycle. The solver reports the average
    (runs_per_job), and rounding it down made ceil(ready / runs_per_job) ask
    for one slot more than the solver has jobs (live 2026-12-18: Silicon
    Diborite 3881 runs in 9 jobs, average 431.2 -> 431 -> 10 slots)."""
    jobs = max(1, int(jobs))
    runs_per_job = max(1, int(math.ceil(runs / jobs - 1e-7)))
    if fit > 0 and runs_per_job > fit:
        runs_per_job = int(fit)
        jobs = int(math.ceil(runs / runs_per_job - 1e-7))
    return jobs, runs_per_job


def _runs_per_slot(runs_ready_now: int, slots: int, seconds_per_run: float,
                   target_seconds: float) -> int:
    """Largest run count on any of the job's slots - see _slot_split."""
    return _slot_split(runs_ready_now, slots, seconds_per_run, target_seconds)[0]


def _merge_asset_plan_blockers(
        left: list[AssetPlanBlocker], right: list[AssetPlanBlocker]) -> list[AssetPlanBlocker]:
    """Sums needed/covered for the same material across rounds when one
    type_id is a job at two tree depths (plan_asset_optimized's merge path).
    Sorted scarcest-shortfall first so the tooltip's top line is the actual
    bottleneck, then by name for a stable remainder."""
    combined: dict[int, AssetPlanBlocker] = {}
    for blocker in (*left, *right):
        prev = combined.get(blocker.type_id)
        if prev is None:
            combined[blocker.type_id] = AssetPlanBlocker(
                type_id=blocker.type_id, type_name=blocker.type_name,
                needed=blocker.needed, covered=blocker.covered, elsewhere=blocker.elsewhere,
                from_jobs=blocker.from_jobs,
            )
        else:
            prev.needed += blocker.needed
            prev.covered += blocker.covered
            prev.elsewhere = min(prev.elsewhere + blocker.elsewhere, max(0.0, prev.needed - prev.covered))
            prev.from_jobs = min(prev.from_jobs + blocker.from_jobs, max(0.0, prev.needed - prev.covered))
    return sorted(combined.values(),
                  key=lambda b: (-(b.needed - b.covered - b.from_jobs), b.type_name))


def _split_order_claims_on_hand(claim_rows: list[dict], manual_stock: dict[int, float],
                                cfg: ProductionConfig) -> dict[int, float]:
    """Splits each _claim_integrated_order_demand row's `covered` into
    hangar_covered (physically on hand, _stock_on_hand) and job_covered
    (the rest of _current_stock - running industry jobs and manual incoming
    units), mutating the rows (SPECIAL_ORDERS_INTEGRATION_PLAN.md D16).
    Rows are taken in their order (oldest order first, D13), each taking
    hangar units first. Returns {type_id: hangar units claimed}, the
    readiness-ledger counterpart of the claim's `reserved`."""
    on_hand_by_type: dict[int, float] = {}
    reserved_on_hand: dict[int, float] = {}
    for row in claim_rows:
        type_id = row["type_id"]
        if type_id not in on_hand_by_type:
            on_hand_by_type[type_id] = _stock_on_hand(type_id, manual_stock, cfg)
        left = max(0.0, on_hand_by_type[type_id] - reserved_on_hand.get(type_id, 0.0))
        hangar = min(row["covered"], left)
        row["hangar_covered"] = hangar
        row["job_covered"] = row["covered"] - hangar
        if hangar > 0:
            reserved_on_hand[type_id] = reserved_on_hand.get(type_id, 0.0) + hangar
    return reserved_on_hand


def _merge_asset_plan_passes(order_jobs: dict[int, AssetPlanJob],
                             target_jobs: dict[int, AssetPlanJob],
                             doctrine_jobs: Optional[dict[int, AssetPlanJob]] = None,
                             ) -> dict[int, AssetPlanJob]:
    """Merges plan_asset_optimized's order-pass, doctrine-pass and
    stock-target-pass jobs by job key (D4): runs, quantity, ready runs, job
    time and blockers add up; special_order_runs / special_order_ready_runs
    keep the order pass's share and doctrine_runs / doctrine_ready_runs the
    doctrine pass's. Mutates and returns the passes' job objects."""
    jobs: dict[int, AssetPlanJob] = {}
    for key, job in order_jobs.items():
        job.special_order_runs = job.job_runs
        job.special_order_ready_runs = job.runs_ready_now
        jobs[key] = job
    for job in (doctrine_jobs or {}).values():
        job.doctrine_runs = job.job_runs
        job.doctrine_ready_runs = job.runs_ready_now
    for source in (doctrine_jobs or {}, target_jobs):
        for key, job in source.items():
            existing = jobs.get(key)
            if existing is None:
                jobs[key] = job
                continue
            existing.job_runs += job.job_runs
            existing.quantity += job.quantity
            existing.runs_ready_now += job.runs_ready_now
            existing.job_time_seconds += job.job_time_seconds
            existing.blockers = _merge_asset_plan_blockers(existing.blockers, job.blockers)
            existing.doctrine_runs += job.doctrine_runs
            existing.doctrine_ready_runs += job.doctrine_ready_runs
    return jobs


def production_needs_by_type() -> dict[int, float]:
    """{type_id: units} Production still has to buy, from the last saved
    Build List's buy list (storage.load_latest_buy_list - the same "wanted
    by Production" signal Sorting uses, no plan is recomputed). The Trading
    and Production Unlisted Stock checks badge these so stock Production
    needs is not listed for sale (user request 2026-10-30). Empty while the
    tenant does not hold the `production` grant or never refreshed a plan,
    and on any failure - the badge is a hint and must never break the
    caller's check."""
    try:
        tenant_id = storage.get_current_tenant()
        if tenant_id is not None and not tenant_eligibility.may_use(
                "production", tenant_eligibility.granted_tools(str(tenant_id))):
            return {}
        return storage.load_latest_buy_list()
    except Exception:
        log.warning("buy list for the unlisted-stock badge failed", exc_info=True)
        return {}


def _doctrine_type_ids() -> set[int]:
    """Hull and every fitted item (all EFT sections, fuel and ship maintenance
    bays included) of each active fitting in an active doctrine - the items
    plan_asset_optimized's doctrine pass puts ahead of the other stock
    targets (user request 2026-10-30). Read through storage, never the
    doctrine package; empty while the tenant does not hold the `doctrine`
    grant (same cross-tool rule as the Doctrine skill check)."""
    tenant_id = storage.get_current_tenant()
    if tenant_id is not None and not tenant_eligibility.may_use(
            "doctrine", tenant_eligibility.granted_tools(str(tenant_id))):
        return set()
    type_ids: set[int] = set()
    for fitting in storage.list_active_fittings():
        type_ids.add(int(fitting[4]))
        for _line_no, _section, type_id, _qty, _offline in storage.load_fitting_items(fitting[0]):
            if type_id:
                type_ids.add(int(type_id))
    return type_ids


def _asset_plan_order_progress(claim_rows: list[dict],
                               top_level: dict[int, tuple[int, int, float]]) -> list[dict]:
    """Per integrated order line item (D16), from the claim rows (already
    split by _split_order_claims_on_hand) and the order pass's round-0 jobs
    (top_level: {type_id: (runs, ready runs, units per run)}). Each row:

        order_id, note, type_id, type_name,
        ordered, covered, remaining     - the D3 claim, as in plan_production
        hangar_covered, job_covered     - covered split: in the hangar now /
                                          in running jobs
        ready_runs                      - runs of this line's own job that can
                                          start now
        missing                         - units neither in the hangar, nor in a
                                          job, nor covered by ready runs
                                          (needs materials first, or buying)
        ready_to_deliver                - order level, same on every line of
                                          the order: every line is fully in
                                          the hangar

    Several lines for one type_id (several orders) share its job oldest
    first: each line takes ceil(remaining / units per run) of its runs and
    of its ready runs while they last."""
    runs_left = {type_id: runs for type_id, (runs, _ready, _per_run) in top_level.items()}
    ready_left = {type_id: ready for type_id, (_runs, ready, _per_run) in top_level.items()}
    rows: list[dict] = []
    for claim in claim_rows:
        type_id = claim["type_id"]
        per_run = top_level.get(type_id, (0, 0, 0.0))[2]
        line_runs = 0
        if per_run > 0 and claim["remaining"] > 0:
            line_runs = min(runs_left.get(type_id, 0), math.ceil(claim["remaining"] / per_run))
            runs_left[type_id] = runs_left.get(type_id, 0) - line_runs
        ready_runs = min(line_runs, ready_left.get(type_id, 0))
        if ready_runs:
            ready_left[type_id] -= ready_runs
        hangar = claim.get("hangar_covered", 0.0)
        rows.append({
            "order_id": claim["order_id"], "note": claim["note"],
            "type_id": type_id, "type_name": claim["type_name"],
            "ordered": claim["ordered"], "covered": claim["covered"], "remaining": claim["remaining"],
            "hangar_covered": hangar, "job_covered": claim.get("job_covered", 0.0),
            "ready_runs": ready_runs,
            "missing": max(0.0, claim["remaining"] - ready_runs * per_run),
            "ready_to_deliver": False,
        })
    all_in_hangar: dict[str, bool] = {}
    for row in rows:
        in_hangar = row["hangar_covered"] + 1e-9 >= row["ordered"]
        all_in_hangar[row["order_id"]] = all_in_hangar.get(row["order_id"], True) and in_hangar
    for row in rows:
        row["ready_to_deliver"] = all_in_hangar[row["order_id"]]
    return rows


@storage.with_batch_session()
@with_planner_reads
def plan_asset_optimized(cfg: ProductionConfig = PRODUCTION_CONFIG) -> dict:
    """Asset-aware Bauliste: same buy-vs-build calls as plan_production (see
    _buy_or_build_decision - the two Baulisten never disagree on *whether* to
    build something), but nets real owned stock (_current_stock - ESI assets
    + manual stock + incoming jobs) against demand at *every* level of the
    recursive bill of materials, not just the top-level stock target the way
    plan_production's 'missing' does.

    Processed breadth-first, level by level (a "round" per depth), because a
    level's material demand is only known once the level above it has been
    netted against stock - a node's post-stock shortfall is what actually
    drives how much of *its* materials are needed, so materials can't be
    claimed before their parent's own shortfall is resolved.

    When several jobs need the same scarce on-hand material, ready runs are
    allocated once per pass after its walk, not per round: reactions first,
    then Advanced Components, then Capital Components, then the rest; within
    a tier the job furthest behind (lowest stock_coverage) first; each job
    takes only what its scarcest material lets it start
    (_allocate_ready_runs; replaced per-round smallest-claim-first on
    2026-11-07, which starved the biggest backlog every time). Stock consumption is tracked in a running ledger across rounds
    (stock_used) so a component needed at two different tree depths (a
    genuinely common EVE BOM shape - e.g. a capital component used both
    directly and inside a sub-assembly) doesn't get the same physical stock
    counted twice.

    Readiness (runs_ready_now) specifically uses _stock_on_hand, not
    _current_stock, with its own parallel ledger (stock_used_on_hand) - see
    _stock_on_hand's docstring for the real bug this fixes: _current_stock
    counts an in-progress industry job's eventual output as available (so
    job *sizing* doesn't over-plan against something already queued), but
    that output doesn't physically exist yet, so it can't make a *different*
    job "Ready Now" - confirmed live (2026-08-15) via Sylramic Fibers: with
    a batch already cooking, every job needing it showed ready, but only one
    could actually be started in EVE.

    Dual role: if the same type_id is *both* a directly-configured stock
    target *and* a shared material of another job, the stock filling its own
    backup_stock - plus the stock that covers its home/Jita listing targets
    - is reserved in the sizing ledger up front (the same
    `_stock_allocation` reserve plan_production records), so another
    job's claim only sees the rest - before 2026-10-11 the stock was netted
    in both roles and this list built fewer of the item than the regular
    Bauliste. Readiness is not reserved this way: the units physically exist
    and can start a job.

    Each material's per-parent claim also carries the same overbuild buffer
    _expand_all applies (component_overbuild x base_qty x material_mult x
    that parent's whole-tree base_runs, via the shared
    _parent_base_runs_for_buffer helper - same buffered-once-per-parent
    guard against double-counting) - confirmed real gap (2026-08-01): this
    used to compute bare gross demand only, no buffer, which only became
    visible once stock was finally counted correctly everywhere: it showed
    far fewer Reaction jobs than plan_production for the same underlying
    data, since plan_production was still trying to grow cfg.
    component_overbuild's stock cushion and this wasn't accounting for that
    goal at all - the two Baulisten must agree on *how much* to build, not
    just *whether*.

    Returns {'jobs': list[AssetPlanJob]} sorted by job_runs desc, plus
    'order_progress' (integrated special orders, see the end of this
    docstring). A job's
    runs_ready_now is bottlenecked by whichever of its own direct materials is
    scarcest right now (the rest of job_runs still needs something upstream
    built or bought first). For Reactions/Advanced Components/Capital
    Components jobs specifically (user request 2026-08-15), also fills in
    recommended_slots - your currently-free character job slots
    (_free_slots_by_category), split so the pool's ready work finishes as
    early as possible (_allocate_slots_min_makespan; capped per job by
    runs_ready_now), plus runs_per_slot (capped so no slot runs longer than
    cfg.asset_plan_slot_days_target, see _slot_split). Also always fills
    days_to_complete_at_recommended_slots whenever recommended_slots is set
    and > 0, in both modes.

    A Reaction product whose "Unrefined X" alchemy formula won _unit_cost's
    own cost comparison (alchemy_memo) is queued as that formula's job
    instead - same substitution _expand_all makes for plan_production, and
    the same two-pass byproduct overlay - see _run_rounds below. The
    byproduct overlay deliberately reaches only the *sizing* ledger, never
    the readiness one (see this docstring's _current_stock/_stock_on_hand
    split above).

    Integrated special orders (include_in_production and open,
    docs/SPECIAL_ORDERS_INTEGRATION_PLAN.md D3-D5, D7, D13, D16) are planned
    next to the stock targets, same rules as plan_production:
    - Their top-level quantity is claimed from _current_stock first, oldest
      order first (_claim_integrated_order_demand), and that claim is split
      into hangar units (_stock_on_hand first) and running-job units
      (_split_order_claims_on_hand). Both ledgers start from those claims,
      so neither a stock target nor a deeper material reach counts the
      claimed units again, and claimed hangar units never make another job
      Ready Now.
    - Two _run_rounds passes share both ledgers: the order pass first
      (base_runs={} - no overbuild below order demand - and no margin gate),
      then the stock-target pass with today's buffer and margin gate. The
      order pass therefore gets stock and readiness first. Jobs are merged
      by job key; special_order_runs / special_order_ready_runs are the
      order pass's share, special_order_ids the orders whose demand reaches
      the job. Runs are rounded up per pass (up to one extra run for an
      item both passes need).
    - Slots: order jobs start first, and with a days target their order
      runs are fully queued before stock-target runs (see
      _allocate_slots_min_makespan).
    - Doctrine pass (user request 2026-10-30): stock targets that are the
      hull or a fitted item of an active doctrine fitting (_doctrine_type_ids)
      run as a third pass between the order pass and the other targets, on
      the same ledgers and with one shared overbuild-buffer set, so their
      whole tree gets stock and readiness before the rest; their jobs then
      start right after order jobs (doctrine_runs / doctrine_ready_runs).
      Without such a target this pass is empty.
    - 'order_progress' (see _asset_plan_order_progress) reports per line
      item what is in the hangar, in running jobs, ready to start and still
      missing.
    With no integrated order everything above is a no-op."""
    integrated_rows = storage.list_integrated_special_order_items()
    ctx = _PlanContext(cfg, extra_type_ids=[row[2] for row in integrated_rows])
    manual_stock, manual_overrides, selected_decryptors = ctx.manual_stock, ctx.manual_overrides, ctx.selected_decryptors
    home, jita, cost_indices, adjusted_prices = ctx.home, ctx.jita, ctx.cost_indices, ctx.adjusted_prices

    cost_memo: dict[int, Optional[float]] = {}
    t2_memo: dict[int, tuple[float, float, Optional[str]]] = {}
    # Which Reaction products _unit_cost found cheaper to source via their
    # "Unrefined X" alchemy formula than via the normal recipe - see
    # _unit_cost/_expand_all's own docstrings.
    alchemy_memo: dict[int, bool] = {}
    # Same effective-target swap as plan_production (P-06): before _base_runs.
    ctx.stock_targets = dynamic_targets.apply_dynamic_targets(cfg, ctx, cost_memo, t2_memo, alchemy_memo)
    # Stock-oblivious sizing baseline for the overbuild buffer (see
    # _base_runs/_parent_base_runs_for_buffer docstrings) - same call
    # plan_production makes, over the same stock_targets, so the two
    # Baulisten's buffers can never disagree.
    base_runs = _base_runs(cfg, home, jita, manual_overrides, cost_memo, selected_decryptors, t2_memo,
                            cost_indices, adjusted_prices, ctx.stock_targets, alchemy_memo)

    # Same margin gate as plan_production (see its skip_due_to_margin): a
    # stock target's demand is dropped entirely - no job here, and (in
    # plan_production) no Buy List entry either - if building it doesn't
    # clear cfg.min_margin, rather than falling back to "build it anyway" or
    # "buy it instead" (confirmed with the user 2026-08-01: an item not
    # worth building isn't assumed worth buying either). Accumulated across
    # *all* top-level targets first, then reused for the Phase B per-material
    # decision further down - confirmed real bug: this used to build a
    # throwaway per-item override only consulted for that item's own
    # top-level decision, never reaching the recursive material-sourcing
    # decision, so a low-margin stock target that's *also* a raw material of
    # another job (common - e.g. a T1 hull that's both a sell target and a
    # component of its T2 variant's blueprint) could be excluded in
    # plan_production but still "Build" here for the same type_id,
    # contradicting this function's own "never disagree" docstring.
    margin_excluded: set[int] = set()

    # Integrated orders claim finished units first (D3/D13). reserved goes
    # into the sizing ledger, reserved_on_hand into the readiness ledger.
    order_seed, _order_type_names, reserved, order_claims = _claim_integrated_order_demand(
        manual_stock, cfg, integrated_rows)
    reserved_on_hand = _split_order_claims_on_hand(order_claims, manual_stock, cfg)
    order_rank: dict[str, int] = {}
    order_notes: dict[str, str] = {}
    order_ids_by_type: dict[int, set[str]] = {}
    ordered_by_type: dict[int, float] = {}
    covered_by_type: dict[int, float] = {}
    for row in order_claims:
        order_rank.setdefault(row["order_id"], len(order_rank))
        order_notes[row["order_id"]] = row["note"] or ""
        ordered_by_type[row["type_id"]] = ordered_by_type.get(row["type_id"], 0.0) + row["ordered"]
        covered_by_type[row["type_id"]] = covered_by_type.get(row["type_id"], 0.0) + row["covered"]
        if row["remaining"] > 0:
            order_ids_by_type.setdefault(row["type_id"], set()).add(row["order_id"])

    # Round 0's demand per pass and the seed half of stock_coverage_by_id,
    # all resolved once up front - _plan_passes below copies them rather
    # than rebuilding them, since none depends on the byproduct overlay
    # that differs between its two calls.
    seed_stock_coverage: dict[int, Optional[float]] = {}
    # Order demand: no margin gate (D5), the same Build/Buy call _expand_all
    # makes for a top-level seed. Coverage = claimed / ordered.
    order_seed_jobs: dict[int, float] = {}
    for type_id, quantity in order_seed.items():
        activity, bp = classify_activity(type_id)
        if bp is None:
            continue
        _unit_cost(type_id, cfg, home, jita, cost_memo, selected_decryptors, t2_memo, cost_indices,
                    adjusted_prices, 0, alchemy_memo)
        capacity_reaction = (
            bool(cfg.reaction_capacity_enabled)
            and activity == "Reaction"
            and manual_overrides.get(type_id) != "Buy"
        )
        if not capacity_reaction and _buy_or_build_decision(
                type_id, cfg, home, jita, manual_overrides, cost_memo, bp) != "Build":
            continue
        order_seed_jobs[type_id] = quantity
        ordered = ordered_by_type.get(type_id, 0.0)
        seed_stock_coverage[type_id] = covered_by_type.get(type_id, 0.0) / ordered if ordered > 0 else None

    seed_jobs: dict[int, float] = {}
    # How much of type_id's own current demand is already covered by owned
    # stock (0-1, None if there's nothing to compare against) - purely a
    # display signal (AssetPlanJob.stock_coverage, "how urgent is this one"),
    # not used anywhere in the sourcing/queueing math above - confirmed with
    # the user this should stay opt-in/sortable, not drive the jobs list's
    # own sort order (see plan_asset_optimized's docstring). Two different
    # denominators feed the same field, deliberately - both answer "how much
    # of what's wanted is already here", just relative to a different goal:
    # - stock targets (filled below, before the round loop): 1 - missing /
    #   configured backup+home+Jita target - a stable, user-set goal, netted
    #   the same way the job itself is sized (_total_missing), so units
    #   already listed on the market count as covered. Owned stock alone
    #   (the original numerator) ignored listings: a target of 30 with 29
    #   listed and none in the hangar showed 0% next to a 1-unit job
    #   (confirmed live 2026-10-03, Moa) and claimed slots as if empty.
    # - pure intermediate components (filled in Phase B below, the first
    #   time each material_id turns into a job): available / buffered_total
    #   for the round it was queued in - there's no user-set target for a
    #   component only reached as another job's material, so its own
    #   current-round demand is the only meaningful "goal" to net against.
    #   Never overwrites a stock target's entry (see the dual-role case in
    #   this function's docstring) - the configured target is the more
    #   stable, meaningful number when both exist for the same type_id.
    # - integrated order items (filled above): claimed / ordered; a stock
    #   target for the same type_id overwrites it below.
    target_reserved: dict[int, float] = {}
    for type_id, type_name, backup_stock, home_market_stock, jita_market_stock in ctx.stock_targets:
        activity, bp = classify_activity(type_id)
        if bp is None:
            continue
        # D3: the stock target sees only what the orders left.
        current_stock = max(0.0, _current_stock(type_id, manual_stock, cfg, bp) - reserved.get(type_id, 0.0))
        # Same top-level reservation plan_production makes: stock that fills
        # this item's own backup_stock is not also handed to another job
        # that needs it as a material (sizing ledger only - readiness still
        # sees the physical units).
        missing, target_reserve = _stock_allocation(
            type_id, backup_stock, home_market_stock, jita_market_stock, current_stock, cfg)
        target_reserved[type_id] = target_reserved.get(type_id, 0.0) + target_reserve
        if missing <= 0:
            continue
        _unit_cost(type_id, cfg, home, jita, cost_memo, selected_decryptors, t2_memo, cost_indices,
                    adjusted_prices, 0, alchemy_memo)

        if type_id not in manual_overrides:
            margin = _build_margin(type_id, cost_memo.get(type_id), jita_market_stock, home, jita, cfg)
            if margin is not None and margin < cfg.min_margin:
                margin_excluded.add(type_id)

        if type_id in margin_excluded:
            continue
        # Capacity mode: Reaction stock targets go to the solver even when
        # unit-cost buy would win (D4); only a manual Buy stays out.
        capacity_reaction = (
            bool(cfg.reaction_capacity_enabled)
            and activity == "Reaction"
            and manual_overrides.get(type_id) != "Buy"
        )
        if not capacity_reaction and _buy_or_build_decision(
                type_id, cfg, home, jita, manual_overrides, cost_memo, bp) != "Build":
            continue
        seed_qty = (
            _reaction_capacity_gross_demand(
                type_id, backup_stock, home_market_stock, jita_market_stock, missing, cfg)
            if capacity_reaction else missing
        )
        seed_jobs[type_id] = seed_jobs.get(type_id, 0.0) + seed_qty
        total_target = backup_stock + (home_market_stock or 0.0) + (jita_market_stock or 0.0)
        seed_stock_coverage[type_id] = max(0.0, 1.0 - missing / total_target) if total_target > 0 else None

    # Stock targets that are part of an active doctrine fitting get their own
    # pass right after the orders: their whole tree claims stock and
    # readiness before every other target (user request 2026-10-30 - the
    # then smallest-claim-first rule had left a doctrine hull blocked).
    doctrine_ids = _doctrine_type_ids() if seed_jobs else set()
    doctrine_seed_jobs = {t: q for t, q in seed_jobs.items() if t in doctrine_ids}
    other_seed_jobs = {t: q for t, q in seed_jobs.items() if t not in doctrine_ids}

    capacity_on = bool(cfg.reaction_capacity_enabled)
    reaction_demand: dict[int, float] = {}

    # Location mode: readiness only from stock at the structure set for the
    # job's category (Logistics page); None = every location, also for a
    # category without a structure (decided with the user 2026-11-04).
    ready_at_location = bool(cfg.asset_plan_ready_at_build_location)
    category_locations = storage.load_category_locations() if ready_at_location else {}

    def _build_location(type_id: int) -> Optional[int]:
        if not ready_at_location:
            return None
        category = job_category(type_id)
        return category_locations.get(category) if category else None

    def _run_rounds(
        seed: dict[int, float], pass_base_runs: dict[int, float], excluded: set[int],
        byproduct_stock: dict[int, float], stock_used: dict[int, float],
        stock_coverage_by_id: dict[int, Optional[float]],
        origins: Optional[dict[int, set[str]]] = None,
        buffered_parents: Optional[set[int]] = None,
    ) -> tuple[dict[int, AssetPlanJob], dict[int, tuple[int, int, float]], list[tuple]]:
        """The whole breadth-first Phase A/B/C walk for one pass, from `seed`
        down to MAX_DEPTH. _plan_passes below runs it once for the order pass
        and once for the stock-target pass over the same ledgers (D4).

        A nested closure rather than a module-level helper on purpose: it
        reads a dozen already-resolved values off the enclosing scope
        (cfg/home/jita/cost_memo/t2_memo/alchemy_memo/...) that would
        otherwise all have to become explicit parameters, for one caller.

        Readiness is not decided here: every job's on-hand claims come back
        as requests, and the caller hands them to _apply_ready (one
        allocation per pass, so category tier and backlog decide, not tree
        depth). Jobs come back with runs_ready_now 0 and no blockers.

        Shared with the other pass (mutated here): stock_used and
        stock_coverage_by_id. Per pass: jobs, buffered_parents (unless the
        caller shares one set - the doctrine and stock-target passes split
        one demand, so a parent is buffered once across both), the
        overbuild baseline (pass_base_runs) and the margin-excluded set
        (excluded).

        `origins` ({demand type_id: order ids}, order pass only) is spread
        to every material a parent's demand reaches, and recorded on each
        job's special_order_ids.

        Returns (jobs, top_level, requests): top_level is {seed type_id:
        (runs, ready runs, units of type_id per run)} for round 0 (ready
        runs filled by _apply_ready); requests are ((depth, type_id),
        type_id, runs, claims, job_key, units per run)."""
        jobs: dict[int, AssetPlanJob] = {}
        if buffered_parents is None:
            buffered_parents = set()
        ready_requests: list[tuple] = []
        top_level: dict[int, tuple[int, int, float]] = {}
        units_per_run: dict[int, float] = {}
        jobs_this_level: dict[int, float] = {t: q for t, q in seed.items() if q > 0}

        depth = 0
        while jobs_this_level and depth < MAX_DEPTH:
            # Phase A: this round's net production quantity -> runs + raw
            # material claims (not yet netted against stock). Two parallel
            # totals per material, deliberately kept separate: next_level_claims
            # (bare, per-parent, unbuffered) drives runs_ready_now below - a
            # job's *readiness to start* should reflect whether its actual
            # material needs are covered, not whether there's also enough spare
            # stock to grow cfg.component_overbuild's cushion on top. buffered_demand
            # (bare + overbuild buffer, pooled) is what actually determines the
            # shortfall queued for the next round - the same total plan_production's
            # _expand_all would compute for the same material.
            runs_this_round: dict[int, int] = {}
            job_meta: dict[int, tuple] = {}
            next_level_claims: dict[int, list[tuple[int, float]]] = {}
            buffered_demand: dict[int, float] = {}

            for type_id, quantity in jobs_this_level.items():
                activity, bp = classify_activity(type_id)
                if bp is None:
                    continue
                # Capacity solver owns Reaction products (same rule as
                # _expand_all's stop_at_reactions); pool demand and skip.
                if capacity_on and activity == "Reaction":
                    if manual_overrides.get(type_id) != "Buy":
                        reaction_demand[type_id] = reaction_demand.get(type_id, 0.0) + quantity
                    continue
                # Same recipe substitution _expand_all makes (see its
                # alchemy_memo docstring): classify_activity always returns the
                # *normal* recipe, so a won alchemy path can only be swapped in
                # here. `type_id` stays the demand identity for the whole round
                # - only the queued job's own identity (job_key) changes.
                alchemy = _alchemy_yield(type_id, cost_indices) if alchemy_memo.get(type_id) else None
                if alchemy is not None:
                    (blueprint_id, activity_id, product_qty), job_key, reprocessed = alchemy
                    units_per_run[type_id] = reprocessed[type_id]
                else:
                    blueprint_id, activity_id, product_qty = bp
                    job_key = type_id
                    units_per_run[type_id] = product_qty
                runs = math.ceil(quantity / units_per_run[type_id])
                runs_this_round[type_id] = runs

                if alchemy is not None:
                    material_mult, time_mult, _ = _activity_mods("Reaction", job_key, cfg, cost_indices, blueprint_id)
                    decryptor_name = None
                elif activity == "Tech II" and type_id in t2_memo:
                    material_mult, time_mult, decryptor_name, _ = t2_memo[type_id]
                else:
                    # cost_indices (the real ctx.cost_indices in scope here, not {}) so a manual
                    # ME/TE override affects this Bauliste's material quantities too - see
                    # _expand_all's own docstring for the same fix/reasoning.
                    material_mult, time_mult, _ = _activity_mods(activity, type_id, cfg, cost_indices, blueprint_id)
                    decryptor_name = None
                activity_label = "Reaction" if activity_id == ACTIVITY_REACTION else "Manufacturing"
                job_meta[type_id] = (job_key, blueprint_id, activity_id, product_qty, activity_label,
                                      decryptor_name, time_mult, material_mult)

                parent_base_runs = _parent_base_runs_for_buffer(type_id, pass_base_runs, buffered_parents)
                for material_id, base_qty in storage.get_blueprint_materials(blueprint_id, activity_id):
                    bare_needed = _material_qty(base_qty, material_mult, runs)
                    if bare_needed <= 0:
                        continue
                    next_level_claims.setdefault(material_id, []).append((type_id, bare_needed))
                    overbuild = 0.0 if material_id in manual_overrides else cfg.component_overbuild
                    buffer = overbuild * base_qty * material_mult * parent_base_runs
                    buffered_demand[material_id] = buffered_demand.get(material_id, 0.0) + bare_needed + buffer

            # Phase B1: readiness requests. Every job's *bare* claims are
            # collected here and handed out against physically on-hand stock
            # only after the whole pass (_apply_ready), so priority does not
            # depend on tree depth - purely informational, doesn't drive how
            # much stock gets marked consumed for sizing (Phase B2 below).
            claims_by_parent: dict[int, list[tuple[int, float]]] = {}
            for material_id, claims in next_level_claims.items():
                for parent_type_id, qty in claims:
                    claims_by_parent.setdefault(parent_type_id, []).append((material_id, qty))
            for type_id, runs in runs_this_round.items():
                ready_requests.append((
                    (depth, type_id), type_id, runs, claims_by_parent.get(type_id, []),
                    job_meta[type_id][0], units_per_run[type_id]))

            # Phase B2: sizing. Consumption/shortfall uses the *buffered* pooled
            # total against _current_stock's incoming-inclusive availability
            # (a legitimate "don't plan to build even more of something
            # already queued" question, distinct from "can I click start now").
            jobs_this_level = {}
            for material_id, claims in next_level_claims.items():
                _, m_bp = classify_activity(material_id)
                # byproduct_stock joins the *sizing* side only, exactly like
                # _expand_all's own overlay. It must never reach
                # available_on_hand below: an alchemy byproduct this plan is
                # merely proposing to produce is no more physically in the
                # hangar than an in-progress job's output is (the Sylramic
                # Fibers distinction in this function's docstring) - crediting
                # it there would mark jobs "Ready Now" against stock that does
                # not exist.
                available = max(0.0, _current_stock(material_id, manual_stock, cfg, m_bp)
                                 + byproduct_stock.get(material_id, 0.0)
                                 - stock_used.get(material_id, 0.0))

                buffered_total = buffered_demand.get(material_id, 0.0)
                m_activity = classify_activity(material_id)[0]
                # Capacity boundary: pass the gross buffered target to the
                # solver and skip stock_used (solver nets on_hand/incoming).
                if (capacity_on and m_activity == "Reaction" and m_bp is not None
                        and manual_overrides.get(material_id) != "Buy"):
                    if material_id not in excluded and buffered_total > 0:
                        reaction_demand[material_id] = (
                            reaction_demand.get(material_id, 0.0) + buffered_total)
                        if material_id not in stock_coverage_by_id:
                            stock_coverage_by_id[material_id] = (
                                available / buffered_total if buffered_total > 0 else None)
                        if origins is not None:
                            for parent_type_id, _qty in claims:
                                if parent_type_id in origins:
                                    origins.setdefault(material_id, set()).update(origins[parent_type_id])
                    continue
                consumed = min(buffered_total, available)
                stock_used[material_id] = stock_used.get(material_id, 0.0) + consumed
                shortfall = buffered_total - consumed
                if shortfall <= 0 or m_bp is None:
                    continue
                if material_id not in excluded and _buy_or_build_decision(
                        material_id, cfg, home, jita, manual_overrides, cost_memo, m_bp, depth + 1) == "Build":
                    jobs_this_level[material_id] = jobs_this_level.get(material_id, 0.0) + shortfall
                    if material_id not in stock_coverage_by_id:
                        stock_coverage_by_id[material_id] = available / buffered_total if buffered_total > 0 else None
                    if origins is not None:
                        for parent_type_id, _qty in claims:
                            if parent_type_id in origins:
                                origins.setdefault(material_id, set()).update(origins[parent_type_id])

            # Phase C: materialize/merge this round's AssetPlanJob entries now
            # that readiness is known. An alchemy-sourced round is keyed and
            # named by its "Unrefined X" intermediate - that's the job actually
            # queued in EVE - the same swap _build_build_list makes for
            # plan_production's rows. The mapping is one-to-one, so two rounds
            # needing the same target still merge into that one row.
            for type_id, runs in runs_this_round.items():
                (job_key, blueprint_id, activity_id, product_qty, activity_label,
                 decryptor_name, time_mult, material_mult) = job_meta[type_id]
                sde_type = storage.get_sde_type(job_key)
                name = sde_type[2] if sde_type else str(job_key)
                base_time = storage.get_blueprint_time(blueprint_id, activity_id) or 0
                job_time = base_time * time_mult * runs
                ready_increment = 0  # set by _apply_ready after the pass
                round_blockers: list[AssetPlanBlocker] = []

                existing = jobs.get(job_key)
                if existing is None:
                    jobs[job_key] = AssetPlanJob(
                        type_id=job_key, type_name=name, blueprint_type_id=blueprint_id,
                        activity=activity_label, quantity=runs * product_qty, job_runs=runs,
                        runs_ready_now=ready_increment, job_time_seconds=job_time,
                        unit_build_cost=cost_memo.get(type_id), decryptor=decryptor_name,
                        tech_level=classify_activity(job_key)[0],
                        job_category=job_category(type_id),
                        invention_cost_per_unit=(
                            _t2_invention_per_unit(type_id, t2_memo) if job_key == type_id else None),
                        stock_coverage=stock_coverage_by_id.get(type_id),
                        # GitHub issue #38: margin_home, not margin_jita - see
                        # plan_production's BuildJobEntry construction for why.
                        margin=margin_home(type_id, cost_memo.get(type_id), home, cfg),
                        recipe_source="alchemy" if job_key != type_id else None,
                        blockers=round_blockers,
                        material_mult=material_mult,
                    )
                    (jobs[job_key].home_sell_price,
                     jobs[job_key].profit_per_unit) = home_sell_and_profit(
                        type_id, cost_memo.get(type_id), home, cfg)
                else:
                    # Same item is a job in more than one round (needed at two
                    # different tree depths) - merge rather than overwrite, so an
                    # earlier round's already-netted readiness isn't lost.
                    existing.job_runs += runs
                    existing.quantity += runs * product_qty
                    existing.runs_ready_now += ready_increment
                    existing.job_time_seconds += job_time
                    existing.blockers = _merge_asset_plan_blockers(existing.blockers, round_blockers)
                if origins is not None and type_id in origins:
                    job = jobs[job_key]
                    job.special_order_ids = list(set(job.special_order_ids) | origins[type_id])
                if depth == 0:
                    top_level[type_id] = (runs, ready_increment, units_per_run[type_id])

            depth += 1

        return jobs, top_level, ready_requests

    def _apply_ready(jobs: dict[int, AssetPlanJob], top_level: dict[int, tuple[int, int, float]],
                     requests: list[tuple], ledger: "_ReadinessLedger",
                     coverage: dict[int, Optional[float]]) -> None:
        """One pass's readiness: allocates its requests on `ledger`
        (_allocate_ready_runs) and adds ready runs and blockers to the jobs
        (one type at two depths adds up) and to round 0's top_level."""
        ready, blockers = _allocate_ready_runs(
            [(key, type_id, runs, claims) for key, type_id, runs, claims, _jk, _u in requests],
            coverage, ledger, _build_location)
        for key, type_id, runs, _claims, job_key, units in requests:
            job = jobs[job_key]
            job.runs_ready_now += ready[key]
            job.blockers = _merge_asset_plan_blockers(job.blockers, blockers[key])
            if key[0] == 0:
                top_level[type_id] = (runs, ready[key], units)

    order_origins: dict[int, set[str]] = {}

    def _plan_passes(byproduct_stock: dict[int, float],
                     ready_first: Optional[Callable[["_ReadinessLedger", dict[int, Optional[float]]], None]] = None,
                     ) -> tuple[dict[int, AssetPlanJob], dict[int, tuple[int, int, float]],
                                dict[int, Optional[float]], dict[int, float], "_ReadinessLedger"]:
        """Order pass, then doctrine pass, then the remaining stock-target
        pass, over one fresh set of ledgers started from the order claims
        (D3/D4), merged by job key (see _merge_asset_plan_passes). Readiness
        is allocated after all three walks, pass by pass in the same order;
        `ready_first(ledger, coverage)` runs before that (capacity mode:
        the solver's reaction jobs take their on-hand inputs first). Returns
        (jobs, the order pass's top_level, stock coverage by type id - the
        latter also holds reactions the capacity solver sizes, GH #383 -
        and the sizing ledger `stock_used` plus the readiness ledger
        `stock_used_on_hand` the passes left behind, so the capacity-mode
        reaction inputs continue from them instead of starting over)."""
        stock_used = dict(reserved)
        for type_id, qty in target_reserved.items():
            stock_used[type_id] = stock_used.get(type_id, 0.0) + qty
        stock_used_on_hand = _ReadinessLedger(manual_stock, cfg, reserved_on_hand)
        stock_coverage_by_id = dict(seed_stock_coverage)
        origins = {type_id: set(ids) for type_id, ids in order_ids_by_type.items()}
        order_jobs, order_top_level, order_requests = _run_rounds(
            order_seed_jobs, {}, set(), byproduct_stock, stock_used,
            stock_coverage_by_id, origins)
        # Capacity mode: the reaction products the order walk reached, for
        # the solver jobs' special_order_ids.
        order_origins.clear()
        order_origins.update(origins)
        target_buffered: set[int] = set()
        doctrine_jobs, doctrine_top_level, doctrine_requests = _run_rounds(
            doctrine_seed_jobs, base_runs, margin_excluded, byproduct_stock, stock_used,
            stock_coverage_by_id, buffered_parents=target_buffered)
        target_jobs, target_top_level, target_requests = _run_rounds(
            other_seed_jobs, base_runs, margin_excluded, byproduct_stock, stock_used,
            stock_coverage_by_id, buffered_parents=target_buffered)
        if ready_first is not None:
            ready_first(stock_used_on_hand, stock_coverage_by_id)
        _apply_ready(order_jobs, order_top_level, order_requests, stock_used_on_hand, stock_coverage_by_id)
        _apply_ready(doctrine_jobs, doctrine_top_level, doctrine_requests, stock_used_on_hand,
                     stock_coverage_by_id)
        _apply_ready(target_jobs, target_top_level, target_requests, stock_used_on_hand,
                     stock_coverage_by_id)
        return (_merge_asset_plan_passes(order_jobs, target_jobs, doctrine_jobs), order_top_level,
                stock_coverage_by_id, stock_used, stock_used_on_hand)

    # Byproduct discovery pass, same shape and same reasoning as
    # plan_production's own two-pass _expand_all call (see the comment
    # there): the walk resolves demand from stock targets downward, so a
    # byproduct discovered while sizing a Reaction near the bottom would
    # arrive after the shallower rounds that could have used it were already
    # netted. Skipped entirely unless some alchemy recipe actually won a cost
    # comparison - these rounds are not cheap (one stock read per material),
    # and an ordinary plan must still walk them exactly once. The
    # provisional run covers both the order and the stock-target pass.
    #
    # Capacity mode: byproducts come from the solver's alchemy runs instead
    # (docs/REACTION_CAPACITY_PLAN.md phase 3) - the provisional walk would
    # still queue uncapped reaction jobs.
    byproduct_stock: dict[int, float] = {}
    reaction_block: Optional[dict] = None

    if capacity_on:
        # Collect reaction demand the same way plan_production does so both
        # lists share one solve (jobs + purchases agree).
        collect_demand: dict[int, float] = {}
        collect_used = dict(reserved)
        for type_id, qty in target_reserved.items():
            collect_used[type_id] = collect_used.get(type_id, 0.0) + qty
        # All post-margin missing qty (not only Build decisions) - matches
        # plan_production's target_seed so the solver sees the same demand.
        target_seed_collect: dict[int, float] = {}
        for type_id, _n, backup_stock, home_market_stock, jita_market_stock in ctx.stock_targets:
            activity, bp = classify_activity(type_id)
            if bp is None or type_id in margin_excluded:
                continue
            current_stock = max(0.0, _current_stock(type_id, manual_stock, cfg, bp) - reserved.get(type_id, 0.0))
            missing = _total_missing(
                type_id, backup_stock, home_market_stock, jita_market_stock, current_stock, cfg)
            if missing <= 0:
                continue
            if activity == "Reaction" and manual_overrides.get(type_id) != "Buy":
                target_seed_collect[type_id] = _reaction_capacity_gross_demand(
                    type_id, backup_stock, home_market_stock, jita_market_stock, missing, cfg)
            else:
                target_seed_collect[type_id] = missing
        _expand_all(
            order_seed, cfg, home, jita, manual_overrides, cost_memo,
            selected_decryptors, t2_memo, manual_stock, collect_used, {},
            cost_indices=cost_indices, alchemy_memo=alchemy_memo,
            stop_at_reactions=True, reaction_demand=collect_demand)
        # The order pass's own reaction demand (order_runs_from_plan).
        order_reaction_demand = dict(collect_demand)
        collect_buffer: dict[int, float] = {}
        _expand_all(
            target_seed_collect, cfg, home, jita, manual_overrides, cost_memo,
            selected_decryptors, t2_memo, manual_stock, collect_used, base_runs,
            cost_indices=cost_indices, alchemy_memo=alchemy_memo,
            stop_at_reactions=True, reaction_demand=collect_demand,
            reaction_buffer=collect_buffer)
        reaction_demand.clear()
        reaction_demand.update(collect_demand)
        chain_choice = _load_reaction_chain_choices()
        cycle_demand, cycle_info = _reaction_cycle_demand(
            cfg, ctx.stock_targets, target_seed_collect, home, jita, manual_overrides, cost_memo,
            selected_decryptors, t2_memo, manual_stock, cost_indices, adjusted_prices, alchemy_memo)
        value_seed = dict(target_seed_collect)
        for type_id, qty in order_seed.items():
            value_seed[type_id] = value_seed.get(type_id, 0.0) + qty
        layer, reaction_window, state, rplan = reaction_capacity.solve_cached(
            ctx, cfg, reaction_demand, cost_memo, chain_choice=chain_choice,
            cycle_demand=cycle_demand, buffer=collect_buffer,
            value_per_unit=_reaction_unit_values(
                value_seed, cfg, home, jita, manual_overrides, cost_memo, t2_memo, cost_indices))
        solver_demand = dict(reaction_demand)
        byproduct_stock = _alchemy_byproduct_stock(
            reaction_capacity.alchemy_build_runs_from_plan(layer, rplan), cost_indices)
    elif any(alchemy_memo.values()):
        provisional_jobs = _plan_passes({})[0]
        # _alchemy_byproduct_stock takes _expand_all's own build_runs shape;
        # rebuild it from the provisional AssetPlanJobs rather than teaching
        # that helper a second one. Non-alchemy jobs simply miss its index.
        provisional_runs = {
            (job.blueprint_type_id,
             ACTIVITY_REACTION if job.activity == "Reaction" else ACTIVITY_MANUFACTURING,
             job.type_id): job.job_runs
            for job in provisional_jobs.values()
        }
        byproduct_stock = _alchemy_byproduct_stock(provisional_runs, cost_indices)

    # index -> (ready now, blockers, runs ready once running jobs deliver,
    # materials they deliver).
    reaction_ready: dict[int, tuple[int, list[AssetPlanBlocker], int, list[AssetPlanBlocker]]] = {}
    ready_first = None
    if capacity_on:
        by_key = {r.key: r for r in layer.recipes}
        reaction_location = category_locations.get("Reactions") if ready_at_location else None
        # The solver's W1 jobs, by index into rplan.recipes: (recipe, runs).
        reaction_jobs: dict[int, tuple] = {}
        for index, alloc in enumerate(rplan.recipes):
            recipe = by_key.get(alloc.recipe_key)
            if recipe is None or alloc.runs <= 1e-9:
                continue
            runs = int(math.ceil(alloc.runs - 1e-7))
            if runs > 0:
                reaction_jobs[index] = (recipe, runs)
        # Stock coverage (GH #383): the walk's own available / buffered
        # demand when it reached the product, else on-hand stock against the
        # solver's gross need - external demand plus what the plan's other
        # reactions consume (a composite's processed moon material never
        # reaches the walk at all).
        internal_use: dict[int, float] = {}
        for alloc in rplan.recipes:
            recipe = by_key.get(alloc.recipe_key)
            if recipe is None or alloc.runs <= 1e-9:
                continue
            for mid, per_run in recipe.inputs.items():
                internal_use[mid] = internal_use.get(mid, 0.0) + float(per_run) * alloc.runs

        def _reaction_coverage(product_id: int, walk_coverage: dict[int, Optional[float]]) -> Optional[float]:
            # Capped at 1: the walk records available / demand even when stock
            # already covers it (the solver may still queue runs for the
            # buffer or the next window), like a stock target's 1 - missing/target.
            if walk_coverage.get(product_id) is not None:
                return min(1.0, max(0.0, walk_coverage[product_id]))
            gross = solver_demand.get(product_id, 0.0) + internal_use.get(product_id, 0.0)
            if gross <= 1e-9:
                return None
            on_hand = max(0.0, _stock_on_hand(product_id, manual_stock, cfg))
            return min(1.0, on_hand / gross)

        def ready_first(ledger: "_ReadinessLedger", walk_coverage: dict[int, Optional[float]]) -> None:
            # Reactions take their on-hand inputs before any manufacturing job
            # (readiness tier 0, user decision 2026-11-07), furthest behind
            # first; two recipes sharing an input (platinum) never both claim
            # the same pile. Order claims stay reserved in the ledger already.
            coverage = {recipe.product_type_id: _reaction_coverage(recipe.product_type_id, walk_coverage)
                        for recipe, _runs in reaction_jobs.values()}
            requests = [
                (index, recipe.product_type_id, runs,
                 [(mid, float(per_run) * runs) for mid, per_run in recipe.inputs.items()])
                for index, (recipe, runs) in reaction_jobs.items()
            ]
            # Output of reaction jobs ending before the window (user decision
            # 2026-12-18): the solver counts it as on hand at the window
            # start (WindowState.on_hand_from_jobs), so runs it feeds get a
            # slot too, marked as waiting for delivery. Not yet in the
            # hangar (delivered output is already in _stock_on_hand through
            # the asset-lag correction), so nothing is counted twice. Drawn
            # location-less: a reaction job's output lands where it runs,
            # normally the Reactions structure.
            window_pool = {int(k): float(v) for k, v in state.on_hand_from_jobs.items() if v > 0}
            pool_ready: dict = {}
            ready, blockers = _allocate_ready_runs(
                requests, coverage, ledger, lambda _type_id: reaction_location, tier=lambda _type_id: 0,
                extra_pool=window_pool, pool_out=pool_ready)
            for index in reaction_jobs:
                at_window, awaiting = pool_ready.get(index, (0, []))
                reaction_ready[index] = (ready[index], blockers[index], at_window, awaiting)

    jobs, order_top_level, final_coverage, plan_stock_used, plan_ready_ledger = _plan_passes(
        byproduct_stock, ready_first)

    if capacity_on:
        # Inject W1 reaction jobs from the solution; their readiness was
        # allocated first in _plan_passes (inputs not on hand / not bought
        # are blockers).
        input_seed = reaction_capacity.input_demand_from_plan(layer, rplan)
        ready_claimed = plan_ready_ledger
        # job_key -> [solver jobs, largest runs per job] over the recipes
        # queued as that product; solver jobs is None for a row the walk
        # created first (its runs have no solver job count).
        slot_limits: dict[int, list] = {}

        def _set_reaction_split(job: AssetPlanJob, seconds_per_run: float) -> None:
            # Slots from the solver's job size, runs spread so the split adds
            # up to exactly the ready runs (_slot_split). Never more slots
            # than the solver has jobs: runs_per_job is the solver's largest
            # job (ceil of runs / jobs), not its rounded-down average, which
            # asked for one slot too many (live 2026-12-18: Silicon Diborite
            # 10 slots for 9 jobs).
            max_jobs, runs_per_job = slot_limits[job.type_id]
            ready_runs = job.runs_ready_now + (job.runs_ready_at_window or 0)
            slots = 0
            if ready_runs > 0 and runs_per_job > 0:
                slots = int(math.ceil(ready_runs / runs_per_job))
                if max_jobs is not None:
                    slots = min(slots, max_jobs)
            job.recommended_slots = slots
            if not slots:
                job.runs_per_slot = None
                job.slots_at_runs_per_slot = None
                job.days_to_complete_at_recommended_slots = None
                return
            job.runs_per_slot, job.slots_at_runs_per_slot = _slot_split(
                ready_runs, slots, seconds_per_run, 0.0, max_runs=runs_per_job)
            job.days_to_complete_at_recommended_slots = job.runs_per_slot * seconds_per_run / 86400

        # The solver pools order and stock-target demand; the order's share
        # of each job (orders first, like the walk's passes) and its ids.
        reaction_order_runs, reaction_order_ids = reaction_capacity.order_runs_from_plan(
            layer, reaction_window, rplan, order_reaction_demand, order_origins)
        for index, (recipe, runs) in reaction_jobs.items():
            alloc = rplan.recipes[index]
            job_key = recipe.queued_product_type_id
            sde_type = storage.get_sde_type(job_key)
            name = sde_type[2] if sde_type else str(job_key)
            base_time = storage.get_blueprint_time(recipe.blueprint_type_id, ACTIVITY_REACTION) or 0
            material_mult, time_mult, _ = _activity_mods(
                "Reaction", job_key, cfg, cost_indices, recipe.blueprint_type_id)
            job_time = base_time * time_mult * runs
            ready, blockers, at_window, awaiting = reaction_ready[index]
            blockers = _merge_asset_plan_blockers([], blockers)
            awaiting = _merge_asset_plan_blockers([], awaiting)
            out_qty = float(recipe.outputs.get(recipe.product_type_id, 0.0)) or 1.0
            # Recommend only as many jobs as can start at the window;
            # formulas_needed stays the full solved job count.
            solver_jobs, runs_per_job = _solver_job_size(runs, alloc.jobs, recipe.fit)

            existing = jobs.get(job_key)
            limits = slot_limits.get(job_key)
            if limits is None:
                # A row the walk created first has runs without a solver job count.
                slot_limits[job_key] = [solver_jobs if existing is None else None, runs_per_job]
            else:
                if limits[0] is not None:
                    limits[0] += solver_jobs
                limits[1] = max(limits[1], runs_per_job)
            if existing is None:
                jobs[job_key] = AssetPlanJob(
                    type_id=job_key, type_name=name,
                    blueprint_type_id=recipe.blueprint_type_id,
                    activity="Reaction", quantity=runs * out_qty, job_runs=runs,
                    runs_ready_now=ready, job_time_seconds=job_time,
                    unit_build_cost=cost_memo.get(recipe.product_type_id),
                    tech_level=classify_activity(job_key)[0],
                    job_category="Reactions",
                    stock_coverage=_reaction_coverage(recipe.product_type_id, final_coverage),
                    margin=margin_home(recipe.product_type_id, cost_memo.get(recipe.product_type_id), home, cfg),
                    recipe_source="alchemy" if alloc.recipe_key.startswith("alchemy:") else None,
                    blockers=blockers,
                    formulas_owned=recipe.owned_formulas,
                    formulas_needed=alloc.jobs,
                    formulas_needed_next_window=alloc.formulas_needed_next_window,
                    formulas_to_buy=alloc.formulas_to_buy,
                    material_mult=material_mult,
                    runs_ready_at_window=at_window,
                    awaiting_delivery=awaiting,
                )
                _set_reaction_split(jobs[job_key], base_time * time_mult)
                (jobs[job_key].home_sell_price,
                 jobs[job_key].profit_per_unit) = home_sell_and_profit(
                    recipe.product_type_id, cost_memo.get(recipe.product_type_id), home, cfg)
            else:
                existing.job_runs += runs
                existing.quantity += runs * out_qty
                existing.runs_ready_now += ready
                existing.runs_ready_at_window = (existing.runs_ready_at_window or 0) + at_window
                existing.awaiting_delivery = _merge_asset_plan_blockers(existing.awaiting_delivery, awaiting)
                existing.job_time_seconds += job_time
                existing.blockers = _merge_asset_plan_blockers(existing.blockers, blockers)
                existing.formulas_owned = recipe.owned_formulas
                existing.formulas_needed = alloc.jobs
                existing.formulas_needed_next_window = alloc.formulas_needed_next_window
                existing.formulas_to_buy = alloc.formulas_to_buy
                if existing.stock_coverage is None:
                    existing.stock_coverage = _reaction_coverage(recipe.product_type_id, final_coverage)
                _set_reaction_split(existing, base_time * time_mult)
            order_share = _whole_order_runs(reaction_order_runs.get(recipe.key, 0.0), runs)
            if order_share > 0:
                job = jobs[job_key]
                job.special_order_runs += order_share
                job.special_order_ready_runs += min(order_share, ready)
                job.special_order_ids = list(
                    set(job.special_order_ids) | reaction_order_ids.get(recipe.key, set()))

        if input_seed:
            # Manufacture / buy non-reaction inputs (fuel blocks, moon mats).
            # Same ledgers the plan and the reaction jobs above already drew
            # on: restarting them would hand the same stock out a second time.
            stock_used = plan_stock_used
            stock_used_on_hand = ready_claimed
            stock_coverage_by_id: dict[int, Optional[float]] = dict(seed_stock_coverage)
            # Same as plan_production: round-0 seeds are not netted inside.
            input_seed = _net_seed_against_stock(
                input_seed, manual_stock, cfg, stock_used,
                _byproduct_stock_for_reaction_inputs(byproduct_stock, input_seed))
            input_jobs, input_top_level, input_requests = _run_rounds(
                input_seed, base_runs, margin_excluded, byproduct_stock,
                stock_used, stock_coverage_by_id)
            _apply_ready(input_jobs, input_top_level, input_requests, stock_used_on_hand,
                         stock_coverage_by_id)
            for job_key, job in input_jobs.items():
                if job_key in jobs:
                    existing = jobs[job_key]
                    existing.job_runs += job.job_runs
                    existing.quantity += job.quantity
                    existing.runs_ready_now += job.runs_ready_now
                    existing.job_time_seconds += job.job_time_seconds
                    existing.blockers = _merge_asset_plan_blockers(existing.blockers, job.blockers)
                else:
                    jobs[job_key] = job

        component_slot_days = sum(
            (j.job_time_seconds / 86400.0)
            for j in jobs.values()
            if j.job_category in ("Advanced Components", "Capital Components")
        )
        reaction_block = reaction_capacity.plan_payload(
            rplan, state, cfg, component_slot_days=component_slot_days,
            w2_demand=cycle_info)

    for job in jobs.values():
        ids = sorted(job.special_order_ids, key=lambda order_id: order_rank.get(order_id, len(order_rank)))
        job.special_order_ids = ids
        job.special_order_notes = [order_notes.get(order_id, "") for order_id in ids]

    free_slots = _free_slots_by_category()
    unlock_time_by_type = _unlock_time_by_type(jobs)
    for job in jobs.values():
        job.unlock_time_seconds = unlock_time_by_type.get(job.type_id, 0.0)
    eligible_by_pool: dict[str, list[AssetPlanJob]] = {}
    for job in jobs.values():
        if job.job_category not in _SLOT_RECOMMENDATION_CATEGORIES or job.runs_ready_now <= 0:
            continue
        # Capacity mode already set recommended_slots on reaction jobs.
        if capacity_on and job.activity == "Reaction" and job.recommended_slots is not None:
            continue
        pool_label = "Reactions" if job.activity == "Reaction" else "Manufacturing"
        eligible_by_pool.setdefault(pool_label, []).append(job)
    target_days = cfg.asset_plan_slot_days_target
    target_seconds = target_days * 86400 if target_days else 0.0
    for pool_label, pool_jobs in eligible_by_pool.items():
        # job_runs is always >=1 here (job.runs_ready_now <= job.job_runs,
        # and the loop above already skipped runs_ready_now <= 0), so
        # per-run time is safe to divide out. See _allocate_slots_min_makespan
        # for how the pool is split.
        claims = [
            (j.type_id, j.runs_ready_now * (j.job_time_seconds / j.job_runs), j.runs_ready_now,
             j.unlock_time_seconds, j.stock_coverage, j.special_order_ready_runs, j.doctrine_ready_runs)
            for j in pool_jobs
        ]
        allocation = _allocate_slots_min_makespan(claims, free_slots.get(pool_label, 0), target_seconds)
        for j in pool_jobs:
            j.recommended_slots = allocation[j.type_id]
            if not j.recommended_slots:
                continue
            j.runs_per_slot, j.slots_at_runs_per_slot = _slot_split(
                j.runs_ready_now, j.recommended_slots, j.job_time_seconds / j.job_runs, target_seconds)
            j.days_to_complete_at_recommended_slots = (
                j.runs_per_slot * (j.job_time_seconds / j.job_runs) / 86400)

    result = {"jobs": sorted(jobs.values(), key=lambda j: j.job_runs, reverse=True),
              "order_progress": _asset_plan_order_progress(order_claims, order_top_level),
              "ready_at_build_location": ready_at_location,
              **_reliability_fields(ctx)}
    if reaction_block is not None:
        result["reaction_capacity"] = reaction_block
    return result


@with_planner_reads
def market_status(cfg: ProductionConfig = PRODUCTION_CONFIG) -> list[MarketStatusRow]:
    """Personal stock vs. backup target, and home/Jita market-listed stock
    (open sell order volume) vs. their own targets - see storage.stock_targets'
    home_market_stock/jita_market_stock columns and character_sell_orders.

    GitHub issue #33: a stock target with neither a home nor a Jita market
    target configured (both NULL/0 - pure backup/component stock, never
    meant to be listed anywhere) isn't a market-status concern at all and is
    skipped here, rather than showing up with two permanently-empty target
    columns. Treats 0 the same as NULL (confirmed live: Griffin had
    home_market_stock=0, jita_market_stock=NULL and still showed up when
    only NULL was checked - a 0 target is never a real, deliberately-set
    market target in practice)."""
    manual_stock = storage.load_manual_stock(**production_excluded_kwargs())
    rows = []
    # Dynamic rows stay listed even at an effective 0 (E-09): the #33 rule
    # below would otherwise make a row vanish exactly when the page should
    # explain why it is 0. Empty set with the switch off.
    dynamic_ids = dynamic_targets.dynamic_type_ids(cfg)
    targets = [t for t in dynamic_targets.effective_stock_targets(cfg) if t[3] or t[4] or t[0] in dynamic_ids]
    _prefetch_planner_reads([t[0] for t in targets], cfg)
    for type_id, type_name, backup_target, home_target, jita_target in targets:
        _, bp = classify_activity(type_id)
        backup_current = _current_stock(type_id, manual_stock, cfg, bp)
        home_listed = (
            _sell_order_qty_at_location(type_id, cfg.home_location_id)
            if cfg.home_location_id is not None else 0.0
        ) + _manual_listed_qty(type_id, "home")
        jita_listed = (_sell_order_qty_in_region(type_id, _listing_region_id(cfg))
                       + _manual_listed_qty(type_id, "jita"))
        rows.append(MarketStatusRow(
            type_id=type_id, type_name=type_name,
            backup_target=backup_target, backup_current=backup_current,
            home_target=home_target, home_listed=home_listed,
            jita_target=jita_target, jita_listed=jita_listed,
        ))
    return rows


@with_planner_reads
def stock_value(cfg: ProductionConfig = PRODUCTION_CONFIG) -> dict:
    """Total ISK value of current stock (manual + ESI assets + incoming jobs,
    same _current_stock every stock target uses), priced by the Portfolio
    rule (portfolio._priced, the one valuation shared with Total Wealth):
    the manual item price if set, else the cheaper of the home sell quote and
    the Jita sell quote plus freight (haul_cost_per_m3 x packaged m3), without
    the buy broker fee. Returns {'total_value': ISK, 'priced_items': N,
    'unpriced_items': N} - unpriced items (no quote anywhere) are excluded
    from total_value rather than counted as 0, so a temporary market-data gap
    doesn't silently understate the total."""
    # Lazy import: portfolio imports this module.
    from .. import portfolio
    manual_stock = storage.load_manual_stock(**production_excluded_kwargs())
    stock_targets = storage.load_stock_targets()
    # Only the stock targets' own type_ids need pricing here (this KPI never
    # recurses into materials).
    type_ids = [t[0] for t in stock_targets]
    prices = portfolio._priced(set(type_ids))
    _prefetch_planner_reads(type_ids, cfg)

    total_value = 0.0
    priced_items = 0
    unpriced_items = 0
    for type_id, _type_name, _backup_target, _home_target, _jita_target in stock_targets:
        _, bp = classify_activity(type_id)
        current = _current_stock(type_id, manual_stock, cfg, bp)
        if current <= 0:
            continue
        price = prices.get(type_id)
        if not price or price <= 0:
            unpriced_items += 1
            continue
        total_value += current * price
        priced_items += 1
    return {"total_value": total_value, "priced_items": priced_items, "unpriced_items": unpriced_items}


# Confirmed real CCP SDE / market data quirks (found via live
# discover_build_candidates output - see the two cases below), both of which
# produce a nonsensically huge margin that would otherwise sort straight to
# the top of every scan and mislead the user:
#
# 1. Reward/event ships (Gnosis, Praxis, Sunesis, Metamorphosis) DO have a
#    real, *published* blueprint entry in the SDE (e.g. "Praxis Blueprint",
#    type_id 47716), but its material list is a vestigial placeholder -
#    exactly one line, 1x Tritanium - since CCP never intended it to be
#    manufactured through normal industry.
# 2. Faction Warfare LP-store ships (e.g. Marshal) go further: home AND Jita
#    independently agreed on a real, mutually-consistent ~9.5B ISK sell
#    price (confirmed live, not a stale/troll order) for a "build cost" of
#    ~828M from a real, substantial (17-material) blueprint entry - but a
#    Marshal isn't actually obtained by manufacturing one from base
#    minerals, it's redeemed via Loyalty Points at an NPC corp store. The
#    SDE blueprint entry exists (presumably modeling the LP conversion
#    formula) but doesn't reflect a real, ISK-only industry path - this
#    tool has no LP-cost data at all, so it can't tell "genuinely
#    manufacturable" apart from "SDE has a formula for it anyway".
#
# No genuine, correctly-costed opportunity in this app's own data has ever
# approached these margins (cfg.min_margin defaults to 15%; a real excellent
# opportunity rarely clears a few hundred percent) - reject anything above
# this as almost certainly bad/inapplicable upstream data rather than a
# real find. Deliberately conservative (300%, not 1000%) after confirming
# a "real" blueprint with real, cross-market-consistent prices (Marshal)
# still produced ~990% - a looser cap wouldn't have caught it.
MAX_PLAUSIBLE_BUILD_MARGIN = 3.0  # 300%

# The scan below walks every published, market-listed SDE item (~19,400 rows)
# and prices each one - tens of seconds even on a fast connection, dominated by
# the per-candidate cost/margin computation, not I/O. Cached the same way
# esi_client.py already caches its own less-volatile ESI calls (adjusted
# prices/cost indices): a plain time.time()-based TTL, no key-based
# invalidation against every individual cfg field, since home/Jita prices
# themselves drift continuously regardless of cfg and a short TTL already
# bounds that staleness. What DOES make an already-cached scan wrong - a
# stock target added/removed (changes existing_target_ids), a Settings save
# (changes min_margin/min_daily_profit/build costs), a fresh SDE refresh - is
# invalidated explicitly (invalidate_discover_cache, called from actions.py)
# rather than left to expire on its own.
_DISCOVER_CACHE_TTL = 600  # seconds
# GitHub issue #54 (confirmed real cross-tenant data leak, found in a
# full-codebase audit 2026-08-21): this used to be a single scalar
# (Optional[list[dict]]) shared by every tenant in the process, even though
# every input that feeds the scan (ProductionConfig, stock targets, selected
# decryptors) is tenant-scoped. The first tenant to call this within the TTL
# window got their scan served to every other tenant hitting the same
# process afterwards - wrong build costs/margins, and a wrong "not already
# tracked" exclusion set. Now keyed by tenant_id (storage.get_current_tenant())
# so each tenant gets their own cache entry; a call with no ambient tenant
# set (shouldn't normally happen - see storage.py's own "fail closed on no
# tenant" philosophy) just skips caching entirely rather than risk sharing
# across an unknown boundary.
_discover_cache: dict[str, list[dict]] = {}
_discover_cache_at: dict[str, float] = {}
# Guards both the cache dict itself and the scan that fills it (see
# discover_build_candidates) - held for the whole scan, not just the cache
# read/write, so two callers racing on a cold cache (e.g. the background
# scheduler and a user's own browser request both landing at once) serialize
# instead of one thread's slow, redundant scan clobbering the other's -
# whichever thread loses the race just waits, then gets the winner's
# now-cached result for free instead of independently re-scanning ~19,400
# SDE items a second time. One lock shared across all tenants' entries is
# fine here (the scan itself, not lock contention, dominates cost) - two
# different tenants scanning concurrently just serialize on this lock too,
# not ideal but simple and correct; revisit only if that's ever a measured
# problem.
_discover_cache_lock = threading.Lock()


def get_cached_discover_results(top_n: int = 200) -> Optional[list[dict]]:
    """Read-only: the current tenant's last-computed discover_build_candidates
    result, ignoring _DISCOVER_CACHE_TTL (unlike discover_build_candidates
    itself, whose TTL only governs whether a *write* - a fresh scan - is
    needed). Same "serve the last computed result until explicitly
    refreshed" semantics as plan_production/plan_asset_optimized's own
    _last_plan/_last_asset_plan caches - the background-job version of
    Discover Build Candidates (pipeline_runner.start_discover_build_
    candidates) computes into the same _discover_cache dict on a worker
    thread; this is how the frontend's separate GET then reads that result
    back out once the job finishes, since the POST that started the job
    only ever returns {run_id, status}, never the rows themselves. None if
    this tenant has never completed a scan (or the process restarted since)."""
    tenant_id = storage.get_current_tenant()
    with _discover_cache_lock:
        if tenant_id is None or tenant_id not in _discover_cache:
            return None
        return _discover_cache[tenant_id][:top_n]


def invalidate_discover_cache(all_tenants: bool = False) -> None:
    """Forces the next discover_build_candidates call to re-scan instead of
    reusing a cached result. Defaults to the *current* tenant only (see the
    cache's own comment) - call after anything that changes just that
    tenant's own result set (stock target add/remove, Settings save,
    decryptor change). `all_tenants=True` clears every tenant's entry - the
    only correct choice for a genuinely global change, e.g. admin.
    do_refresh_sde()'s SDE refresh (blueprint/material data every tenant's
    cache was built from, not just the calling admin's own). Confirmed real
    gap (GitHub issue #54's own cross-tenant-cache-key fix): a per-tenant-
    only invalidation left every *other* tenant serving stale discover/
    margin results for up to the full TTL after a global SDE refresh, since
    only the calling tenant's own entry was ever cleared."""
    global _discover_cache, _discover_cache_at
    with _discover_cache_lock:
        if all_tenants:
            _discover_cache.clear()
            _discover_cache_at.clear()
            return
        tenant_id = storage.get_current_tenant()
        _discover_cache.pop(tenant_id, None)
        _discover_cache_at.pop(tenant_id, None)


def discover_build_candidates(cfg: ProductionConfig = PRODUCTION_CONFIG, top_n: int = 200,
                               client: Optional["GoonmetricsClient"] = None,
                               progress_callback: Optional[Callable[[dict], None]] = None) -> list[dict]:
    """Production's equivalent of Trading's candidate discovery (candidate_
    discovery.py): scans every published, market-listed SDE item that has a
    real Manufacturing/Reaction/Invention recipe (classify_activity) and
    ISN'T already a configured stock target, and flags the ones where
    building clearly beats buying right now - reuses the exact same
    buy-vs-build margin gate (_unit_cost + _build_margin, cfg.min_margin)
    already used to decide whether a *configured* stock target is worth
    building (see plan_production), just run against everything you haven't
    added yet instead of only what you already track. Prices at the C-J
    (home) sell quote net of cfg.market_fees, same as a stock target with no
    Jita market target - "build it and sell it locally" is the default
    framing here, matching this tool's own C-J-centric design.

    Every candidate shares one _PlanContext (one home/Jita price fetch, one
    cost-index/adjusted-price fetch) and one cost_memo/t2_memo pair across the
    whole scan, same as plan_production's own single-pass walk - a shared
    material (e.g. a common mineral) is only ever priced once no matter how
    many candidates use it, not once per candidate.

    Confirmed with the user: margin alone isn't a useful ranking - a huge
    margin on an item nobody actually buys is worthless, same "profitability
    alone isn't enough" reasoning Trading's own min_avg_movement gate already
    encodes (see config.py). So every margin-qualifying candidate gets a
    batched Goonmetrics history lookup (TRADING_CONFIG.reference_region_id -
    the C-J structure's own region, already reused as-is elsewhere in this
    file for the same "Production borrows Trading's region constants for
    market-wide lookups" reason, see market_status) for its recent daily
    "movement" - confirmed live (2026-07-15) against ESI's own public
    /markets/{region_id}/history/ endpoint (two separate items, every field
    checked day-by-day) that this is literally ESI's raw `volume` figure -
    units traded that day, not an ISK value - Goonmetrics is evidently just
    re-serving ESI's own daily history verbatim under a differently-named
    field. (This corrects an earlier, wrong assumption in this codebase that
    "movement" was an ISK-value-traded liquidity proxy - see config.py's
    min_avg_movement, which predates this feature and inherited the same
    mislabeling; Trading's own history_backtest.py scoring only ever feeds
    movement through log(1+x) as a soft liquidity weight, so it was never
    literally treated as an ISK figure there and isn't affected the same
    way.) potential_daily_profit = daily_movement (units/day) x
    profit_per_unit, where profit_per_unit = margin x build_cost (both
    follow directly from margin's own definition: margin =
    profit_per_unit/build_cost). Results are ranked by this, not raw margin -
    a modest-margin, liquid item now correctly outranks a huge-margin item
    nobody's actually trading.

    potential_daily_profit is a theoretical ceiling - "if this item's entire
    day of C-J market turnover were captured", the same "(theoretical)"
    framing Trading's own Shortlist "Profit / Day" column already uses
    (profit_per_unit x total sell_volume, not a claim about what one seller
    could realistically move) - confirmed deliberate with the user
    (2026-07-15) after live-testing surfaced very large figures for rare,
    expensive items (capital hulls, faction modules) that trade only a
    handful of units/day: a tiny unit count times a huge per-unit profit is
    still mathematically the correct answer to "what's the total market
    worth", it's just a ceiling nobody could fully capture alone - not a bug
    to cap or filter out.

    Deliberately C-J (home) only, not Jita - confirmed with the user
    (2026-07-15): production here is for the local C-J market, freighting
    finished goods to Jita to sell isn't part of this tool's business model.
    A T2 module can legitimately show a low potential_daily_profit if C-J's
    own market simply doesn't move much of it, even though the same item
    turns over heavily in Jita - that's accurate for this tool's actual sales
    channel, not a bug to "fix" by pricing at Jita instead.

    Cached for _DISCOVER_CACHE_TTL seconds (see that constant's comment) -
    `top_n` only slices the cached, already-ranked list, so repeat calls with
    a different `top_n` (e.g. the Build Candidates page's "Results to fetch"
    field) reuse the same scan instead of re-triggering it. The scan itself
    runs under _discover_cache_lock (see its comment) - two callers racing on
    a cold cache serialize instead of redundantly scanning twice. Cached per
    tenant (GitHub issue #54) - see the cache's own module-level comment.

    `progress_callback` (see actions._emit_progress) is only ever invoked
    on a real scan, never on a cache hit - the HTTP background-job path
    (pipeline_runner.start_discover_build_candidates) passes one so the
    frontend can show batch progress on this tool's own genuinely slow
    (~19,400-item) first-scan-after-cache-expiry case; the plain in-process
    caller (the synchronous router path, still supported for compatibility)
    omits it and gets the exact same result either way."""
    global _discover_cache, _discover_cache_at
    tenant_id = storage.get_current_tenant()
    with _discover_cache_lock:
        cached_at = _discover_cache_at.get(tenant_id, 0.0)
        if tenant_id is not None and tenant_id in _discover_cache \
                and (time.time() - cached_at) < _DISCOVER_CACHE_TTL:
            return _discover_cache[tenant_id][:top_n]
        results, cacheable = _scan_build_candidates(cfg, client, progress_callback)
        # Still return the scan when job costs / quotes are unreliable, but
        # do not freeze it into the TTL cache (would outlast the outage).
        if tenant_id is not None and cacheable:
            _discover_cache[tenant_id] = results
            _discover_cache_at[tenant_id] = time.time()
        return results[:top_n]


@storage.with_batch_session()
@with_planner_reads
def _scan_build_candidates(cfg: ProductionConfig, client: Optional["GoonmetricsClient"],
                            progress_callback: Optional[Callable[[dict], None]] = None,
                            ) -> tuple[list[dict], bool]:
    """The actual (slow - walks every SDE item) scan behind
    discover_build_candidates - split out so the public function can hold
    _discover_cache_lock across the whole scan without an awkwardly deep
    `with` indentation over this entire body. Wrapped in one shared DB
    connection (storage.batch_session) for the same reason plan_production/
    plan_asset_optimized are - this walks up to ~19,400 SDE items, each
    triggering several storage calls.

    Returns ``(results, cacheable)``. ``cacheable`` is False when the plan
    context's job costs or market quotes are unreliable, so the caller can
    still return the rows without writing the process-wide TTL cache.

    classify_activity is run for every scanned item in a first pass, *before*
    `_PlanContext` is built, so every real candidate (anything with a
    blueprint at all, not just what happens to already be a stock target's
    own sub-material) can be passed to it as `extra_type_ids` - without this,
    `_PlanContext` only ever priced stock_targets' own material closure, so a
    genuinely new, untracked candidate (unrelated to anything you already
    build) could never get a home/Jita quote here at all, the exact same
    root cause fixed for the Margin page's single-item search (see
    item_margin_detail's docstring) - Discover Build Candidates could in
    practice only ever surface candidates that doubled as an existing stock
    target's own sub-material, defeating this scan's whole point of finding
    something new. Scoped to *manufacturable* items only (not literally
    every SDE row) to keep this a bounded widening rather than "price
    everything" - Jita has no bulk-region endpoint (see pricing.jita_prices'
    own docstring), so this does mean more individual ESI calls than before
    on a cold cache; accepted deliberately, since this scan is already the
    slow, ~19,400-item, progress-reported, TTL-cached path, not something on
    a hot request path."""
    all_types = storage.load_sde_types_with_market_group()
    # Batch size chosen so a ~19,400-item scan reports ~20 progress updates -
    # frequent enough that "Batch X/Y" visibly moves (see useBackgroundJob.ts's
    # own generic batch/total_batches rendering, already shared with Doctrine
    # sync/Admin SDE refresh, no new frontend format needed), infrequent
    # enough that the progress writes themselves don't meaningfully slow the
    # scan down. Attached to this classification pass, not the pricing pass
    # below - classify_activity's own invention-recipe lookups are the
    # genuinely slow, per-item part of this scan; the second pass below is
    # just dict lookups/arithmetic over the same already-classified list.
    batch_size = 1000
    total_batches = max(1, math.ceil(len(all_types) / batch_size))

    classified = []  # (type_id, type_name, meta_level, activity, bp)
    for i, (type_id, type_name, _volume, _market_group_id, meta_level, _category_id) in enumerate(all_types):
        if progress_callback is not None and i % batch_size == 0:
            _emit_progress(progress_callback, {"batch": i // batch_size + 1, "total_batches": total_batches})
        activity, bp = classify_activity(type_id)
        classified.append((type_id, type_name, meta_level, activity, bp))

    ctx = _PlanContext(cfg, extra_type_ids=[c[0] for c in classified if c[4] is not None])
    existing_target_ids = {t[0] for t in ctx.stock_targets}
    cost_memo: dict[int, Optional[float]] = {}
    t2_memo: dict[int, tuple[float, float, Optional[str]]] = {}

    results = []
    for type_id, type_name, meta_level, activity, bp in classified:
        if type_id in existing_target_ids or bp is None:
            continue
        home_quote = ctx.home.get(type_id)
        if home_quote is None or home_quote.buy <= 0 or home_quote.buy == home_quote.sell:
            # buy == sell (exactly) is the signature of a market with no real
            # order book on one side - a synthetic/fallback price, not a
            # genuine live quote (confirmed live: 'Racket' Light Neutron
            # Blaster I showed buy=sell=689083.36 to the ISK, which a real
            # independent buy-side and sell-side order book essentially never
            # produces by coincidence).
            continue
        build_cost = _unit_cost(type_id, cfg, ctx.home, ctx.jita, cost_memo, ctx.selected_decryptors,
                                 t2_memo, ctx.cost_indices, ctx.adjusted_prices)
        margin = _build_margin(type_id, build_cost, None, ctx.home, ctx.jita, cfg)
        if margin is None or margin < cfg.min_margin or margin > MAX_PLAUSIBLE_BUILD_MARGIN:
            continue
        results.append({
            "type_id": type_id, "type_name": type_name, "activity": activity,
            "build_cost": build_cost, "margin": margin, "meta_level": meta_level,
            "invention_cost_per_unit": _t2_invention_per_unit(type_id, t2_memo),
        })

    if results:
        if client is None:
            # Lazy import, same "keeps this dependency lazy" reasoning as
            # _PlanContext/stock_value above - GoonmetricsClient is only ever
            # a type-hint (never evaluated at runtime, this file has `from
            # __future__ import annotations`) until we actually get here.
            from ..goonmetrics_client import GoonmetricsClient
            client = GoonmetricsClient()
        movement_by_type: dict[int, list[float]] = {}
        for point in client.price_history_chunked(TRADING_CONFIG.reference_region_id,
                                                    [r["type_id"] for r in results]):
            movement_by_type.setdefault(point.type_id, []).append(point.movement)
        for r in results:
            days = movement_by_type.get(r["type_id"])
            daily_movement = sum(days) / len(days) if days else 0.0
            r["daily_movement"] = daily_movement
            r["potential_daily_profit"] = daily_movement * r["margin"] * r["build_cost"]
        results = [r for r in results if r["potential_daily_profit"] >= cfg.min_daily_profit]

    results.sort(key=lambda r: r.get("potential_daily_profit", 0.0), reverse=True)
    # This column stays a display-only sell-price ISK/hour comparison and is
    # not required to agree with the build/buy engine's own alchemy pick
    # (_unit_cost values the byproduct at what it would cost to source, not
    # at what it would sell for - two different questions, see
    # _alchemy_unit_cost). compare_alchemy_profitability already no-ops to
    # None when alchemy_reactions_enabled is False, so this does not look up
    # alchemy formulas unless the operator opted in. Note the *scan* above
    # is alchemy-aware for real now (build_cost/margin come from
    # _unit_cost), which is why refining's own settings save has to
    # invalidate _discover_cache - see refining/actions.do_update_settings.
    if results:
        _attach_alchemy_comparisons(results, cfg, ctx)
    if progress_callback is not None:
        _emit_progress(progress_callback, {"batch": total_batches, "total_batches": total_batches})
    cacheable = (
        getattr(ctx, "job_costs_reliable", True)
        and getattr(ctx, "prices_available", True)
    )
    return results, cacheable


def _attach_alchemy_comparisons(results: list[dict], cfg: ProductionConfig, ctx: "_PlanContext") -> None:
    """Populate `alchemy_comparison` on Reaction rows of a discover scan.

    When the feature is on, missing quotes for alchemy inputs/outputs are
    fetched once for the whole result set (home_prices downloads the full
    structure book per call - repeating that per row would be wasteful).
    When the feature is off, compare_alchemy_profitability returns None
    without any alchemy lookup, and the result dicts stay identical to
    before this feature existed (no `alchemy_comparison` key).
    """
    reaction_rows = [r for r in results if r.get("activity") == "Reaction"]
    if not reaction_rows:
        return
    home = dict(ctx.home)
    jita = dict(ctx.jita)
    if cfg.alchemy_reactions_enabled:
        needed: set[int] = set()
        for r in reaction_rows:
            needed.add(r["type_id"])
            alt = find_alchemy_alternative(r["type_id"])
            if alt is None:
                continue
            alchemy_recipe, unrefined_type_id, reprocess_materials = alt
            needed.add(unrefined_type_id)
            needed.update(tid for tid, _ in reprocess_materials)
            needed.update(tid for tid, _ in storage.get_blueprint_materials(
                alchemy_recipe[0], alchemy_recipe[1]))
            normal = storage.get_blueprint_for_product(r["type_id"])
            if normal is not None:
                needed.update(tid for tid, _ in storage.get_blueprint_materials(normal[0], normal[1]))
        missing = [tid for tid in needed if tid not in home and tid not in jita]
        if missing:
            home.update(pricing.home_prices(cfg, missing))
            jita.update(pricing.jita_prices(missing))
    for r in reaction_rows:
        comparison = compare_alchemy_profitability(
            r["type_id"], cfg, home=home, jita=jita,
            cost_indices=ctx.cost_indices, adjusted_prices=ctx.adjusted_prices,
        )
        if comparison is not None:
            r["alchemy_comparison"] = comparison


# Separate cache from _discover_cache above, same TTL/lock shape - a
# different result set (every ship, not just margin-qualifying non-tracked
# candidates) computed from the same underlying inputs, so it needs its own
# staleness window rather than sharing one cache key for two different
# questions. Invalidated at the exact same call sites as
# invalidate_discover_cache (see production/actions.py) - anything that
# changes build_cost/margin inputs invalidates both. Keyed per tenant, same
# GitHub issue #54 fix and same reasoning as _discover_cache above.
_SHIP_MARGIN_CACHE_TTL = 600  # seconds
_ship_margin_cache: dict[str, list[dict]] = {}
_ship_margin_cache_at: dict[str, float] = {}
_ship_margin_cache_lock = threading.Lock()


def get_cached_ship_margins() -> Optional[list[dict]]:
    """Read-only: this tenant's last discover_ship_margins result, ignoring
    the TTL. None when this process has never computed it. Does not scan
    and does not call the network."""
    tenant_id = storage.get_current_tenant()
    with _ship_margin_cache_lock:
        if tenant_id is None or tenant_id not in _ship_margin_cache:
            return None
        return list(_ship_margin_cache[tenant_id])


def invalidate_ship_margin_cache(all_tenants: bool = False) -> None:
    """Forces the next discover_ship_margins call to re-scan - call alongside
    invalidate_discover_cache (see that function's own call sites in
    production/actions.py and its own `all_tenants` docstring for when to
    pass it here too)."""
    global _ship_margin_cache, _ship_margin_cache_at
    with _ship_margin_cache_lock:
        if all_tenants:
            _ship_margin_cache.clear()
            _ship_margin_cache_at.clear()
            return
        tenant_id = storage.get_current_tenant()
        _ship_margin_cache.pop(tenant_id, None)
        _ship_margin_cache_at.pop(tenant_id, None)


def discover_ship_margins(cfg: ProductionConfig = PRODUCTION_CONFIG,
                           client: Optional["GoonmetricsClient"] = None) -> list[dict]:
    """Production's Margin page (list view): every ship with a real
    Manufacturing/Reaction/Invention recipe (classify_activity), with its
    current home/Jita sell price, build cost, and both margin_home/
    margin_jita (see those functions' own docstrings) - deliberately an
    information browser, not a candidate filter like discover_build_
    candidates: no existing_target_ids exclusion, no min_margin/
    min_daily_profit gate, no history/movement lookup. A ship with no real
    order book on one or both sides still appears, with None for whichever
    price/margin couldn't be computed (matches Doctrine Stockpile's own
    "gray = no data yet" convention rather than silently hiding rows).

    Cached the same way discover_build_candidates is (_SHIP_MARGIN_CACHE_TTL,
    _ship_margin_cache_lock), per tenant (GitHub issue #54) - `client` param
    only exists for tests to inject a fake Goonmetrics client the same way
    discover_build_candidates accepts one, though this function never
    actually calls it (no movement lookup needed here)."""
    global _ship_margin_cache, _ship_margin_cache_at
    tenant_id = storage.get_current_tenant()
    with _ship_margin_cache_lock:
        cached_at = _ship_margin_cache_at.get(tenant_id, 0.0)
        if tenant_id is not None and tenant_id in _ship_margin_cache \
                and (time.time() - cached_at) < _SHIP_MARGIN_CACHE_TTL:
            return _ship_margin_cache[tenant_id]
        results, cacheable = _scan_ship_margins(cfg)
        if tenant_id is not None and cacheable:
            _ship_margin_cache[tenant_id] = results
            _ship_margin_cache_at[tenant_id] = time.time()
        return results


def _descendant_market_group_ids(root_id: int) -> set[int]:
    """`root_id` plus every market_group_id nested under it (any depth) in
    sde_market_groups' parent_group_id tree - lets a caller exclude a whole
    named market-group subtree (e.g. "Special Edition Ships", GitHub issue
    #7) instead of an ad-hoc type_id/name list that would miss anything CCP
    adds to that subtree later."""
    children: dict[Optional[int], list[int]] = {}
    for market_group_id, parent_group_id, _name in storage.load_sde_market_groups():
        children.setdefault(parent_group_id, []).append(market_group_id)
    result = {root_id}
    frontier = [root_id]
    while frontier:
        frontier = [child for parent in frontier for child in children.get(parent, [])]
        result.update(frontier)
    return result


@storage.with_batch_session()
@with_planner_reads
def _scan_ship_margins(cfg: ProductionConfig) -> tuple[list[dict], bool]:
    """The actual scan behind discover_ship_margins - split out for the same
    reason _scan_build_candidates is (holds the cache lock across the whole
    scan, not just the read/write). Ships are a much smaller SDE slice than
    discover_build_candidates' full scan (~19,400 items), so this is cheap
    by comparison even though it's not gated by margin/daily-profit at all.

    Collects every manufacturable ship's own type_id *before* building
    `ctx`, and passes it as `extra_type_ids` - without this, `_PlanContext`
    only prices stock_targets' own material closure, so any ship whose BOM
    shares nothing with a tracked stock target (every Titan/Supercarrier
    being the standing real-world case - their capital-specific materials
    essentially never appear in another item's recipe) priced as
    build_cost=None here too, the exact same root cause fixed for the
    Margin page's single-item search (see item_margin_detail's docstring).
    Cheap to widen this way: ships are already a small, bounded SDE slice
    (see this function's own docstring above), unlike
    _scan_build_candidates' full ~19,400-item universe.

    Returns ``(results, cacheable)`` - see `_scan_build_candidates`."""
    excluded_market_groups = _descendant_market_group_ids(SPECIAL_EDITION_SHIPS_MARKET_GROUP_ID)
    ships = []  # (type_id, type_name, meta_level, activity)
    for type_id, type_name, _volume, market_group_id, meta_level, category_id in storage.load_sde_types_with_market_group():
        if category_id != SHIP_CATEGORY_ID:
            continue
        if market_group_id in excluded_market_groups:
            continue
        activity, bp = classify_activity(type_id)
        if bp is None:
            continue
        ships.append((type_id, type_name, meta_level, activity))

    ctx = _PlanContext(cfg, extra_type_ids=[s[0] for s in ships])
    cost_memo: dict[int, Optional[float]] = {}
    t2_memo: dict[int, tuple[float, float, Optional[str]]] = {}

    results = []
    for type_id, type_name, meta_level, activity in ships:
        build_cost = _unit_cost(type_id, cfg, ctx.home, ctx.jita, cost_memo, ctx.selected_decryptors,
                                 t2_memo, ctx.cost_indices, ctx.adjusted_prices)
        home_quote = ctx.home.get(type_id)
        jita_quote = pricing.reference_quote(ctx.jita.get(type_id))
        results.append({
            "type_id": type_id, "type_name": type_name, "activity": activity,
            "home_price": home_quote.sell if home_quote and home_quote.sell > 0 else None,
            "jita_price": jita_quote.sell if jita_quote and jita_quote.sell > 0 else None,
            "build_cost": build_cost,
            "invention_cost_per_unit": _t2_invention_per_unit(type_id, t2_memo),
            "margin_home": margin_home(type_id, build_cost, ctx.home, cfg),
            "margin_jita": margin_jita(type_id, build_cost, ctx.jita, cfg),
            "meta_level": meta_level,
        })

    results.sort(key=lambda r: r.get("margin_home") or 0.0, reverse=True)
    cacheable = (
        getattr(ctx, "job_costs_reliable", True)
        and getattr(ctx, "prices_available", True)
    )
    return results, cacheable


def _item_margin_detail_with_context(
    type_id: int, type_name: str, cfg: ProductionConfig, ctx: _PlanContext,
    cost_memo: dict[int, Optional[float]],
    t2_memo: dict[int, tuple[float, float, Optional[str]]],
) -> dict:
    """Same row shape as item_margin_detail, but reuses an already-built
    _PlanContext and cost memos. The public item_margin_detail stays the
    Margin-page single-item lookup (fresh context per call, cheap for one
    item). do_unlisted_stock is the one caller with many rows and must not
    rebuild the BOM/price context per type_id - that is the same one-
    context-for-the-whole-scan pattern discover_build_candidates already
    uses."""
    activity, _bp = classify_activity(type_id)
    build_cost = _unit_cost(type_id, cfg, ctx.home, ctx.jita, cost_memo, ctx.selected_decryptors,
                             t2_memo, ctx.cost_indices, ctx.adjusted_prices)
    home_quote = ctx.home.get(type_id)
    jita_quote = pricing.reference_quote(ctx.jita.get(type_id))
    return {
        "type_id": type_id, "type_name": type_name, "activity": activity,
        "home_price": home_quote.sell if home_quote and home_quote.sell > 0 else None,
        "jita_price": jita_quote.sell if jita_quote and jita_quote.sell > 0 else None,
        "build_cost": build_cost,
        "invention_cost_per_unit": _t2_invention_per_unit(type_id, t2_memo),
        "margin_home": margin_home(type_id, build_cost, ctx.home, cfg),
        "margin_jita": margin_jita(type_id, build_cost, ctx.jita, cfg),
    }


@storage.with_batch_session()
@with_planner_reads
def item_margin_detail(type_id: int, type_name: str, cfg: ProductionConfig = PRODUCTION_CONFIG) -> dict:
    """Production Margin page's search: the same row shape discover_ship_
    margins produces, for one arbitrary already-resolved item (any category,
    not just ships - see production/actions.py's do_get_item_margin, which
    resolves `type_name` -> `type_id` the same way do_build_material_tree
    does before calling this). No caching needed (one item per call, same
    cheap cost profile as the existing Material Tree feature) - a fresh
    _PlanContext every call, unlike discover_ship_margins' cached whole-
    catalog scan. Multi-item callers (do_unlisted_stock) must use
    _item_margin_detail_with_context with a shared context instead.

    Passes `type_id` itself as `extra_type_ids` (same pattern
    plan_special_order uses) so `_PlanContext`'s bulk price fetch covers
    *this* item's own material closure, not just whatever's already
    reachable from stock_targets - without it, searching an item whose BOM
    shares nothing with your tracked stock targets (any Titan/Supercarrier,
    whose capital-specific materials are essentially never part of another
    tracked item's recipe) left every one of its materials unpriced, so
    _unit_cost's buy-price fallback returned None all the way up and
    build_cost showed as empty - not because the item genuinely has no
    computable build cost, just because nothing had asked ESI/Goonmetrics
    for its materials' prices yet (confirmed live, GitHub issue Leviathan/
    capital-ship margin search 2026-09-16)."""
    ctx = _PlanContext(cfg, extra_type_ids=[type_id])
    cost_memo: dict[int, Optional[float]] = {}
    t2_memo: dict[int, tuple[float, float, Optional[str]]] = {}
    return _item_margin_detail_with_context(type_id, type_name, cfg, ctx, cost_memo, t2_memo)


def _prefetch_recipes(type_ids: Iterable[int]) -> None:
    """One bulk read of recipe, materials, times, invention sources and type
    rows for a whole level of the walk (storage.prefetch_recipes), so the
    per-item lookups that follow hit the cache. Only an optimisation: the
    lookups still work without it, so a failure is logged and ignored."""
    try:
        storage.prefetch_recipes(type_ids)
    except Exception:  # noqa: BLE001
        log.debug("recipe prefetch failed; falling back to per-item lookups", exc_info=True)


def _structural_material_closure(seed_type_ids: Iterable[int]) -> set[int]:
    """Every type_id reachable from `seed_type_ids` through blueprint
    materials, ignoring buy-vs-build economics entirely - pricing isn't
    known yet at this point, that's the whole reason this exists: a
    bounded, price-agnostic universe to bulk-price (see pricing.home_prices/
    jita_prices), rather than needing pricing for "everything" up front the
    way the old Goonmetrics-whole-market-dump approach did.

    Necessarily a superset of what the real priced _expand_all walk would
    visit (a node whose real price makes "Buy" cheaper still gets recursed
    into here) - that's correct, not wasteful: better to have a live price
    ready and unused than to hit an un-priced node mid-recursion. Capped at
    MAX_DEPTH, same as every other recursive walk in this file (build_
    material_tree's single-root version of this same walk). Visited-set
    de-duplication means a shared base material (T1 minerals, common
    components) is only ever expanded once regardless of how many parents
    reach it - the walk is breadth-first specifically so a type_id already
    visited at a shallower depth is never re-queued at a deeper one.

    An invented (Tech II/III) item also pulls in its invention inputs
    (_invention_input_type_ids): datacores, every decryptor and Tech III
    relics. They are not blueprint materials, so without this they were
    never priced and invention.estimate() saw all of them as unpriced
    (confirmed live 2026-10-12: Loki invention showed 0 ISK for datacores,
    decryptors and relics and no cost per run).

    A Reaction product also pulls in its formula blueprint and, when an
    Unrefined alchemy pair exists, that formula plus its inputs and
    reprocess yields. Those type ids are not materials of the normal
    recipe. Without them the capacity solver sees no formula price and no
    price on alchemy inputs, so it can neither buy a missing formula nor
    run alchemy, and free reaction slots stay empty (live Default tenant,
    2026-10-28: all 17 alchemy formulas unpriced, 0 alchemy jobs)."""
    visited: set[int] = set()
    frontier: set[int] = set(seed_type_ids)
    depth = 0
    while frontier and depth < MAX_DEPTH:
        visited |= frontier
        next_frontier: set[int] = set()
        _prefetch_recipes(frontier)
        for type_id in frontier:
            activity, bp = classify_activity(type_id)
            if bp is None:
                continue
            blueprint_id, activity_id, _product_qty = bp
            for material_id, _base_qty in storage.get_blueprint_materials(blueprint_id, activity_id):
                if material_id not in visited:
                    next_frontier.add(material_id)
            if activity == "Tech II":
                visited |= _invention_input_type_ids(blueprint_id)
            elif activity == "Reaction":
                visited.add(int(blueprint_id))
                alt = find_alchemy_alternative(type_id)
                if alt is None:
                    continue
                alchemy_recipe, unrefined_type_id, reprocess = alt
                visited.add(int(alchemy_recipe[0]))
                visited.add(int(unrefined_type_id))
                visited.update(int(material_id) for material_id, _qty in reprocess)
                for material_id, _base_qty in storage.get_blueprint_materials(
                        int(alchemy_recipe[0]), int(alchemy_recipe[1])):
                    if material_id not in visited:
                        next_frontier.add(material_id)
        frontier = next_frontier
        depth += 1
    return visited


def _invention_input_type_ids(product_blueprint_type_id: int) -> set[int]:
    """Bought inputs of every invention source for `product_blueprint_type_id`:
    datacores, all real decryptors, and the source itself when it is a Tech
    III relic (a real T1 blueprint is not bought - see invention.py)."""
    type_ids = {d.type_id for d in DECRYPTORS.values() if d.type_id}
    for source_id in storage.find_invention_recipe_candidates_by_product_type_id(product_blueprint_type_id):
        recipe = storage.get_invention_recipe(source_id, product_blueprint_type_id)
        type_ids.update(material_id for material_id, _qty in (recipe or {}).get("datacores", []))
        if storage.get_type_category(source_id) == ANCIENT_RELIC_CATEGORY_ID:
            type_ids.add(source_id)
    return type_ids


def build_material_tree(type_id: int, quantity: float, cfg: ProductionConfig, home: dict, jita: dict,
                         selected_decryptors: dict[int, str], t2_memo: dict[int, tuple[float, float, Optional[str]]],
                         depth: int = 0, cost_indices: Optional[CostIndices] = None) -> dict:
    """Recursive, hierarchical material tree for one root item - shows the
    FULL recipe (Invention -> Components -> ... -> base minerals) exactly as
    the blueprint defines it, unlike the flat Bauliste/Buy List (which pools
    demand across every stock target and only expands materials for items
    the buy-vs-build economics actually decided to build - see _expand_all's
    docstring for why pooling matters there). This is deliberately the
    opposite shape: one item, its own tree, regardless of whether building it
    would currently be economical - the point is *exploring* a recipe, not
    planning a shopping list.

    Same ME/decryptor logic as everywhere else (_activity_mods/_tech_ii_mods)
    so the quantities shown here can't drift from what the Bauliste itself
    would compute for the same item - including a manual ME/TE override
    (confirmed real bug, 2026-09-16: `cost_indices` defaults to None/{} here
    since this function doesn't build a real _PlanContext at all, but the
    caller can still pass the override-only slice of one - see
    do_build_material_tree). Stops at a bought (no blueprint) leaf,
    or at MAX_DEPTH (matches _unit_cost's own recursion cap - a real BOM
    never legitimately goes this deep, so hitting it means a bad blueprint
    reference, not a genuinely deeper tree)."""
    cost_indices = cost_indices or {}
    sde_type = storage.get_sde_type(type_id)
    type_name = sde_type[2] if sde_type else str(type_id)
    activity, bp = classify_activity(type_id)

    node = {
        "type_id": type_id, "type_name": type_name, "quantity": quantity,
        "activity": activity if bp else "Buy", "decryptor": None, "children": [],
    }
    if bp is None or depth >= MAX_DEPTH:
        return node

    blueprint_id, activity_id, product_qty = bp
    if activity == "Tech II":
        material_mult, _, decryptor_name, _ = _tech_ii_mods(type_id, blueprint_id, activity_id, cfg, home, jita,
                                                              selected_decryptors, t2_memo)
        node["decryptor"] = decryptor_name
    else:
        material_mult, _, _ = _activity_mods(activity, type_id, cfg, cost_indices, blueprint_id)

    materials = storage.get_blueprint_materials(blueprint_id, activity_id)
    runs = math.ceil(quantity / product_qty) if product_qty > 0 else 0
    for material_id, base_qty in materials:
        material_qty = _material_qty(base_qty, material_mult, runs)
        node["children"].append(
            build_material_tree(material_id, material_qty, cfg, home, jita, selected_decryptors, t2_memo,
                                 depth + 1, cost_indices)
        )
    return node


def _direct_material_mult(type_id: int, activity: str, decryptor_name: Optional[str],
                           cfg: ProductionConfig, blueprint_id: Optional[int] = None) -> float:
    """Material multiplier (ME) for `type_id`'s own blueprint, for logistics
    purposes - independent of live prices, unlike _tech_ii_mods (which also
    has to pick the best decryptor *economically*): here the decryptor is
    already decided (BuildJobEntry.decryptor, from the last computed
    Bauliste), so this just looks up its ME bonus directly
    (constants.DECRYPTORS) instead of re-running the pricing pipeline for a
    value that never actually depended on it. Falls back to the flat
    activity baseline (_activity_mods, which itself prefers your owned BPO's
    real ME if `blueprint_id` is given and you own it) for Tech I/Reaction,
    or Tech II with no decryptor decided (no invention recipe found - mirrors
    _tech_ii_mods' own fallback)."""
    if activity == "Tech II" and decryptor_name is not None and decryptor_name in DECRYPTORS:
        _, me_mult, _ = _facility_mults("Tech II", type_id, cfg)
        return (1 - DECRYPTORS[decryptor_name].me_bonus / 100) * me_mult
    material_mult, _, _ = _activity_mods(activity, type_id, cfg, {}, blueprint_id)
    return material_mult


def asset_plan_ready_jobs(jobs: list[AssetPlanJob]) -> list[AssetPlanJob]:
    """The Logistics tab's "Ready now (Asset-Optimized)" scope
    (docs/LOGISTICS_SCOPE_TOGGLE_PLAN.md): each asset-plan job with job_runs
    replaced by runs_ready_now, jobs with nothing ready dropped. Deliberately
    not capped to the free-slot recommendation (recommended_slots x
    runs_per_slot) - confirmed with the user 2026-10-24: every run whose
    materials are on hand counts, whether or not a slot is free for it."""
    return [replace(job, job_runs=job.runs_ready_now) for job in jobs if job.runs_ready_now > 0]


def _category_material_demand(build_list: list[BuildJobEntry] | list[AssetPlanJob],
                               category_locations: dict[str, int],
                               cfg: ProductionConfig) -> dict[tuple[str, int], float]:
    """Shared by logistics_status and distribution_recommendations: how much
    of each *direct* material (one level only, not the full recursive chain
    _expand_all walks) is needed for every currently-planned job in each
    category that has an assigned location. Accepts Build List entries or
    asset-plan jobs (asset_plan_ready_jobs). A job that carries
    material_mult (the factor the plan already applied, manual ME/TE
    override included) is costed with that factor. A job without one is
    recomputed via _direct_material_mult, which cannot see the override
    and falls back to ME 10. Categories with no assigned location are
    skipped entirely (nothing to net against either way)."""
    demand: dict[tuple[str, int], float] = {}
    for entry in build_list:
        category = entry.job_category
        if category is None or category not in category_locations:
            continue
        activity, bp = classify_activity(entry.type_id)
        if bp is None:
            continue
        blueprint_id, activity_id, _ = bp
        if entry.material_mult is not None:
            material_mult = entry.material_mult
        else:
            material_mult = _direct_material_mult(entry.type_id, activity, entry.decryptor, cfg, blueprint_id)
        for material_id, base_qty in storage.get_blueprint_materials(blueprint_id, activity_id):
            qty = _material_qty(base_qty, material_mult, entry.job_runs)
            if qty > 0:
                key = (category, material_id)
                demand[key] = demand.get(key, 0.0) + qty
    return demand


def _pull_from_chains(demand: dict[tuple[str, int], float],
                      missing_of: dict[tuple[str, int], float],
                      category_locations: dict[str, int],
                      stock_of,
                      warehouse_location_id: Optional[int],
                      orphaned_locations_by_category: dict[str, list[int]],
                      holders_of=None,
                      ) -> dict[tuple[str, int], list[PullFromStop]]:
    """For each short (category, material), the places to take it from.

    Order per row: warehouse stock, then other category stations' surplus
    (largest remaining first), then that category's former stations, then
    any other location that holds the material (`holders_of`, largest
    first): another category's former station, a structure that was never
    assigned, an office (user request 2026-12-19: 23 Gravimetric-FTL
    Interlink Communicators sat at a former Large Ships station and the
    Capital Ship row named no source). Each stop's quantity is the amount
    to move. The largest shortfall of a material is filled first, and what
    it takes is gone for the next row."""
    by_material: dict[int, list[tuple[str, float]]] = {}
    for (category, material_id), missing in missing_of.items():
        if missing > 0:
            by_material.setdefault(material_id, []).append((category, missing))

    warehouse_left: dict[int, float] = {}
    surplus_left: dict[tuple[int, int], float] = {}
    orphan_left: dict[tuple[int, int], float] = {}
    chains: dict[tuple[str, int], list[PullFromStop]] = {}

    def category_at(location_id: int) -> str:
        return next(category for category, loc in category_locations.items() if loc == location_id)

    for material_id, shortfalls in by_material.items():
        if warehouse_location_id is not None:
            warehouse_left[material_id] = stock_of(material_id, warehouse_location_id)
        for category, missing in sorted(shortfalls, key=lambda item: (-item[1], item[0])):
            own = category_locations[category]
            need = missing
            stops: list[PullFromStop] = []

            def take(location_id: int, available: float) -> float:
                nonlocal need
                qty = min(need, available)
                if qty <= 0:
                    return available
                stops.append(PullFromStop(location_id=location_id, quantity=qty))
                need -= qty
                return available - qty

            if warehouse_location_id is not None and warehouse_location_id != own:
                warehouse_left[material_id] = take(warehouse_location_id, warehouse_left[material_id])

            if need > 0:
                candidates: list[int] = []
                for other_location_id in {loc for cat, loc in category_locations.items() if cat != category}:
                    if other_location_id == warehouse_location_id:
                        continue
                    key = (material_id, other_location_id)
                    if key not in surplus_left:
                        other_demand = demand.get((category_at(other_location_id), material_id), 0.0)
                        surplus_left[key] = max(0.0, stock_of(material_id, other_location_id) - other_demand)
                    candidates.append(other_location_id)
                for loc_id in sorted(candidates, key=lambda loc: -surplus_left[(material_id, loc)]):
                    if need <= 0:
                        break
                    surplus_left[(material_id, loc_id)] = take(loc_id, surplus_left[(material_id, loc_id)])

            if need > 0:
                orphans = orphaned_locations_by_category.get(category, [])
                for loc_id in orphans:
                    key = (material_id, loc_id)
                    if key not in orphan_left:
                        orphan_left[key] = stock_of(material_id, loc_id)
                for loc_id in sorted(orphans, key=lambda loc: -orphan_left[(material_id, loc)]):
                    if need <= 0:
                        break
                    orphan_left[(material_id, loc_id)] = take(loc_id, orphan_left[(material_id, loc_id)])

            if need > 0 and holders_of is not None:
                # Shares orphan_left: one category's former station is
                # "anywhere else" for another, and its units go out once.
                skip = set(category_locations.values()) | set(orphaned_locations_by_category.get(category, []))
                if warehouse_location_id is not None:
                    skip.add(warehouse_location_id)
                elsewhere = [loc for loc in holders_of(material_id) if loc not in skip]
                for loc_id in elsewhere:
                    key = (material_id, loc_id)
                    if key not in orphan_left:
                        orphan_left[key] = stock_of(material_id, loc_id)
                for loc_id in sorted(elsewhere, key=lambda loc: (-orphan_left[(material_id, loc)], loc)):
                    if need <= 0:
                        break
                    orphan_left[(material_id, loc_id)] = take(loc_id, orphan_left[(material_id, loc_id)])

            chains[(category, material_id)] = stops
    return chains


def logistics_status(build_list: list[BuildJobEntry] | list[AssetPlanJob], cfg: ProductionConfig = PRODUCTION_CONFIG) -> list[LogisticsRow]:
    """Per job_category, how much of each direct material is needed for every
    currently-planned job in that category, netted against what's actually
    sitting at the structure the user assigned that category to (Logistik
    tab, storage.job_category_locations) - not stock *anywhere* the way
    _current_stock's corp-wide default works, since the whole point here is
    "is it at *this specific* structure". Reads `build_list` from an already-
    computed plan rather than recomputing one - the Logistik tab doesn't need
    its own ESI/pricing round-trip, just the already-synced asset snapshot
    (storage.esi_stock_at_location, a plain DB read) against whatever
    Bauliste is already on screen.

    A row with missing > 0 gets a pull chain (GitHub issue #4). Stops, in
    order, are the warehouse (cfg.distribution_source_location_id, falling
    back to home_location_id), then other category stations' surplus
    (stock beyond that station's own demand, largest first), then the
    category's former stations (category_location_options, minus locations
    still assigned to a category or used as the warehouse), then any other
    location holding the material (_stock_holders_lookup). Each stop's
    quantity is what to take there, and the chain stops once missing is
    covered. Several rows short of the same material share one pile: the
    largest shortfall is filled first, same as distribution_recommendations.
    A former station's whole stock counts, because nobody's demand is
    netted against it.

    Each row's volume_m3 (packaged for ships/capital modules, same
    engine._haul_volume the Build List's own haul-cost math uses) is the
    volume of `missing`, not the raw unit count - reactions in particular
    can involve large moon material batches, so knowing the m3 upfront
    matters as much as the raw quantity."""
    category_locations = storage.load_category_locations()
    category_options = storage.load_category_location_options()
    demand = _category_material_demand(build_list, category_locations, cfg)
    stock_of = _stock_lookup({material_id for _, material_id in demand}, cfg.home_location_id)
    warehouse_location_id = cfg.distribution_source_location_id or cfg.home_location_id
    active_locations = set(category_locations.values())
    orphaned_locations_by_category = {
        category: sorted({
            loc for loc in category_options.get(category, [])
            if loc != location_id and loc not in active_locations and loc != warehouse_location_id
        })
        for category, location_id in category_locations.items()
    }
    available_of = {
        (category, material_id): stock_of(material_id, category_locations[category])
        for (category, material_id) in demand
    }
    missing_of = {
        key: max(0.0, needed - available_of[key]) for key, needed in demand.items()
    }
    pull_of = _pull_from_chains(
        demand, missing_of, category_locations, stock_of,
        warehouse_location_id, orphaned_locations_by_category,
        _stock_holders_lookup([material_id for (_category, material_id), missing in missing_of.items() if missing > 0]),
    )

    rows = []
    for (category, material_id), needed in demand.items():
        missing = missing_of[(category, material_id)]
        sde_type = storage.get_sde_type(material_id)
        name = sde_type[2] if sde_type else str(material_id)
        unit_volume = _haul_volume(material_id, cfg) or 0.0
        rows.append(LogisticsRow(
            category=category, location_id=category_locations[category],
            type_id=material_id, type_name=name,
            needed=needed, available=available_of[(category, material_id)], missing=missing,
            pull_from=pull_of.get((category, material_id), []),
            volume_m3=missing * unit_volume,
        ))
    rows.sort(key=lambda r: (r.category, -r.missing))
    return rows


def distribution_recommendations(build_list: list[BuildJobEntry] | list[AssetPlanJob],
                                  cfg: ProductionConfig = PRODUCTION_CONFIG) -> list[DistributionRow]:
    """What to move from the configured distribution source (cfg.
    distribution_source_location_id, falling back to home_location_id - "the
    home market acts as the central warehouse" by default, GitHub issue #4)
    to whichever category stations are currently short of it. When several
    categories are short on the same material and the source can't cover all
    of them, the largest shortfall is covered first (source stock is
    limited) - consistent with logistics_status' own -missing sort.

    Whatever the warehouse still can't cover after that is filled from other
    category locations' surplus (stock beyond their own demand), largest
    surplus first, same "warehouse first, then surplus" priority as
    logistics_status' pull chain. Both surfaces share one pile across rows:
    two categories short of the same material cannot each be handed the
    same units. surplus_remaining tracks what an earlier category in this
    material's loop already took (confirmed real bug in an earlier attempt
    at this: recomputing each category's candidate surplus independently,
    straight off the unmodified DB stock figure, let two categories each
    get recommended the same units). The pull chain also walks a category's
    former stations; these recommendations stay warehouse then surplus.

    Returns [] if no distribution source is configured at all."""
    source_location_id = cfg.distribution_source_location_id or cfg.home_location_id
    if source_location_id is None:
        return []

    category_locations = storage.load_category_locations()
    demand = _category_material_demand(build_list, category_locations, cfg)
    stock_of = _stock_lookup({material_id for _, material_id in demand}, cfg.home_location_id)

    shortfalls_by_material: dict[int, list[tuple[str, float]]] = {}
    for (category, material_id), needed in demand.items():
        location_id = category_locations[category]
        if location_id == source_location_id:
            continue  # already sourced locally, nothing to move
        available = stock_of(material_id, location_id)
        missing = max(0.0, needed - available)
        if missing > 0:
            shortfalls_by_material.setdefault(material_id, []).append((category, missing))

    rows = []
    for material_id, shortfalls in shortfalls_by_material.items():
        remaining_from_warehouse = stock_of(material_id, source_location_id)
        sde_type = storage.get_sde_type(material_id)
        name = sde_type[2] if sde_type else str(material_id)
        unit_volume = _haul_volume(material_id, cfg) or 0.0

        # Phase 1: cover as much as possible from the warehouse, largest
        # shortfall first. Whatever's left per category (0 if the warehouse
        # fully covered it) carries into phase 2.
        still_needed: dict[str, float] = {}
        for category, missing in sorted(shortfalls, key=lambda x: -x[1]):
            move_qty = min(missing, remaining_from_warehouse) if remaining_from_warehouse > 0 else 0.0
            if move_qty > 0:
                remaining_from_warehouse -= move_qty
                rows.append(DistributionRow(
                    type_id=material_id, type_name=name, from_location_id=source_location_id,
                    to_category=category, to_location_id=category_locations[category], quantity=move_qty,
                    volume_m3=move_qty * unit_volume,
                ))
            left = missing - move_qty
            if left > 0:
                still_needed[category] = left

        # Phase 2: whatever the warehouse couldn't cover, pull from other
        # category locations' surplus - largest remaining shortfall first,
        # largest remaining surplus first within that.
        surplus_remaining: dict[int, float] = {}
        for category, needed_qty in sorted(still_needed.items(), key=lambda x: -x[1]):
            candidate_ids = []
            for other_category, other_location_id in category_locations.items():
                if other_location_id == source_location_id or other_location_id == category_locations[category]:
                    continue
                if other_location_id not in surplus_remaining:
                    other_demand = demand.get((other_category, material_id), 0.0)
                    other_stock = stock_of(material_id, other_location_id)
                    surplus_remaining[other_location_id] = max(0.0, other_stock - other_demand)
                candidate_ids.append(other_location_id)
            for loc_id in sorted(candidate_ids, key=lambda l: -surplus_remaining[l]):
                if needed_qty <= 0:
                    break
                avail = surplus_remaining[loc_id]
                if avail <= 0:
                    continue
                move_qty = min(needed_qty, avail)
                surplus_remaining[loc_id] -= move_qty
                needed_qty -= move_qty
                rows.append(DistributionRow(
                    type_id=material_id, type_name=name, from_location_id=loc_id,
                    to_category=category, to_location_id=category_locations[category], quantity=move_qty,
                    volume_m3=move_qty * unit_volume,
                ))

    rows.sort(key=lambda r: r.quantity, reverse=True)
    return rows


@with_planner_reads
def market_restock(cfg: ProductionConfig = PRODUCTION_CONFIG) -> list[MarketRestockRow]:
    """Stock targets with a home market target (home_market_stock) that C-J
    is short of, and which production structure holds the units to cover
    that shortfall right now - finished goods not yet hauled to C-J to be
    listed. Pickup locations are the Structure per Category stations plus
    their former ones (category_location_options history), same set
    logistics_status draws its pull-from hint from; stock anywhere else
    (stray hulls in a far-off NPC station, manual stock with no location)
    is never suggested as a pickup. Independent of the Build List: reads
    only stock targets, the asset snapshot and sell orders, so it works
    without a computed plan.
    Jita targets are deliberately out of scope (Production sells at C-J).

    Per item:
    - listed = own sell orders at C-J + manual "home" listed quantity.
    - at C-J = physical stock at home_location_id, every hangar (Sorting
      intake included - it is already there, nothing to haul).
    - Stock elsewhere honours cfg.stock_hangar_flags, same as
      _stock_on_hand, and counts only physical stock (no running jobs).
    - Units ordered by integrated special orders (SPECIAL_ORDERS_
      INTEGRATION_PLAN.md D11) and backup_stock are reserved first,
      preferably from stock that is never hauled anyway: manual stock with
      no location and non-pickup locations, then the smallest pickup
      stacks, then C-J itself (which then no longer counts toward the
      market). The full ordered quantity is reserved: only physical stock
      is seen here, so this keeps every unit the order could take from a
      hangar, however much of its D3 claim running jobs cover.
    - short = max(0, home_target - listed - usable C-J stock), filled from
      the largest remaining pickup stacks first (fewest pickups).

    An item C-J is short of but no pickup location holds produces no row -
    that is the Build List's demand (or a manual haul), not this list's.
    Returns [] without a configured home_location_id or without any
    Structure per Category station."""
    home = cfg.home_location_id
    if home is None:
        return []
    pickup_locations = set(storage.load_category_locations().values())
    for options in storage.load_category_location_options().values():
        pickup_locations.update(options)
    pickup_locations.discard(home)
    if not pickup_locations:
        return []
    targets = [t for t in dynamic_targets.effective_stock_targets(cfg) if (t[3] or 0) > 0]
    if not targets:
        return []
    type_ids = [t[0] for t in targets]
    char_ids, corp_ids = shared_production_owner_ids("assets")
    excluded = production_excluded_location_ids(cfg)
    reserve_hangar = production_excluded_hangar()
    all_hangars = storage.esi_stock_by_location_bulk(
        type_ids, owner_character_ids=char_ids, owner_corporation_ids=corp_ids,
        exclude_location_ids=excluded, exclude_hangar=reserve_hangar)
    stock_hangars = (
        storage.esi_stock_by_location_bulk(
            type_ids, allowed_flags=cfg.stock_hangar_flags,
            owner_character_ids=char_ids, owner_corporation_ids=corp_ids,
            exclude_location_ids=excluded, exclude_hangar=reserve_hangar)
        if cfg.stock_hangar_flags else all_hangars
    )
    manual = storage.manual_stock_by_location_bulk(type_ids)
    ordered: dict[int, float] = {}
    for _order_id, _note, type_id, _type_name, quantity in storage.list_integrated_special_order_items():
        ordered[type_id] = ordered.get(type_id, 0.0) + float(quantity or 0.0)

    per_item: list[tuple[int, str, float, float, float, float, dict[int, float]]] = []
    for type_id, type_name, backup_stock, home_target, _jita_target in targets:
        manual_here = manual.get(type_id, {})
        at_home = all_hangars.get(type_id, {}).get(home, 0.0) + manual_here.get(home, 0.0)
        sources: dict[int, float] = {}
        for location_id, qty in stock_hangars.get(type_id, {}).items():
            if location_id != home and qty > 0:
                sources[location_id] = sources.get(location_id, 0.0) + qty
        for location_id, qty in manual_here.items():
            if location_id != home and qty > 0:
                sources[location_id] = sources.get(location_id, 0.0) + qty

        reserve = ordered.get(type_id, 0.0) + (backup_stock or 0.0)
        reserve_order = sorted(sources, key=lambda loc: (loc in pickup_locations, sources[loc]))
        for location_id in reserve_order:
            if reserve <= 0:
                break
            taken = min(reserve, sources[location_id])
            sources[location_id] -= taken
            reserve -= taken
        usable_home = max(0.0, at_home - reserve)

        listed = (_sell_order_qty_at_location(type_id, home)
                  + _manual_listed_qty(type_id, "home"))
        short = max(0.0, home_target - listed - usable_home)
        pickups = {loc: q for loc, q in sources.items() if loc in pickup_locations and q > 0}
        if short <= 0 or not pickups:
            continue
        per_item.append((type_id, type_name, home_target, listed, at_home, short, pickups))

    names = storage.get_location_names({loc for *_, pickups in per_item for loc in pickups})
    rows: list[MarketRestockRow] = []
    for type_id, type_name, home_target, listed, at_home, short, pickups in per_item:
        unit_volume = _haul_volume(type_id, cfg) or 0.0
        remaining = short
        for location_id in sorted(pickups, key=lambda loc: -pickups[loc]):
            if remaining <= 0:
                break
            qty = min(remaining, pickups[location_id])
            remaining -= qty
            rows.append(MarketRestockRow(
                type_id=type_id, type_name=type_name,
                from_location_id=location_id, from_location_name=names.get(location_id),
                quantity=qty, volume_m3=qty * unit_volume,
                home_target=home_target, home_listed=listed, home_unlisted=at_home, home_short=short,
            ))
    rows.sort(key=lambda r: (r.from_location_id, -r.volume_m3))
    return rows


def invention_logistics(invention_list: list[InventionNeedRow],
                         cfg: ProductionConfig = PRODUCTION_CONFIG) -> list[LogisticsRow]:
    """Datacores/decryptors/T1 BPC runs needed vs. what's sitting at the
    configured invention station (cfg.invention_location_id - GitHub issue
    #9), reusing LogisticsRow's existing "needed vs available at one
    location" shape. T1 BPC "needed" is t1_bpc_target_runs (the independent
    forward buffer sized from the unbuffered manufacturing target - see
    _invention_need_row), summed per t1_blueprint_type_id: keep that many
    T1 runs on stock even when no invention job is queued right now.
    Datacore/decryptor demand still scales with recommended_invention_runs
    (consumed by the inventions you actually run now), not the T1 buffer.

    One invention attempt consumes exactly one *run* from a T1 BPC, whether
    that attempt succeeds or fails (confirmed against
    wiki.eveuniversity.org/Invention: "this BPC will be returned to you
    with one fewer run remaining on it. If it only has one run remaining,
    it will be consumed.") - a max-run copy is worth many attempts, a 1-run
    copy is worth exactly one, which is exactly why players don't always
    keep max-run copies on hand for this (the report that caught the
    original GitHub issue #14 confusion: "not always are max run copies
    used"). bpcs_needed (successful inventions needed) undercounts real
    T1-run consumption, since every failed attempt burns a run too without
    producing anything - recommended_invention_runs is the attempt count
    already shown on the Invention tab, and datacore/decryptor demand
    matches that number exactly.

    Availability for a genuine T1 blueprint goes through
    storage.available_blueprint_copies, not the generic esi_stock_at_location
    every other row here uses - a T1 blueprint's BPO and BPC share the exact
    same type_id in EVE's data model (only ever distinguished by which
    ESI/asset field they come from), so a plain esi_stock_at_location call
    would count an owned BPO as if it were a usable invention input too.
    available_blueprint_copies filters to actual copies only (character_
    blueprints/corp_blueprints rows with remaining runs > 0) and - despite
    its own name - sums their remaining *runs*, not the number of copies
    (confirmed real bug, 2026-08-30: it used to COUNT(*) copies instead,
    reporting a single 300-run T1 copy as "1 available" instead of "300" -
    see that function's own docstring for the full fix).

    A Tech III relic (production/constants.py's ANCIENT_RELIC_CATEGORY_ID)
    is the opposite case: it's t1_blueprint_type_id's real value for a Tech
    III item (see production/invention.py's own module docstring), but it's
    a plain purchasable/lootable item, never owned as a blueprint copy - so
    it must go through esi_stock_at_location (character_assets/corp_assets),
    never available_blueprint_copies, which would always return 0 for it
    (character_blueprints/corp_blueprints simply never has a row for a
    non-blueprint type_id). Confirmed real bug (reported by a user,
    2026-08-30): every relic used to be routed through available_blueprint_
    copies unconditionally (same branch as a real T1 blueprint), so its true
    availability never reached this table at all - it always showed 0
    regardless of how much was actually sitting at the station, and its real
    stock never fed the wider Buy List either.

    Decryptor/datacore demand was already right - each attempt consumes one
    of each regardless of outcome, so it already scaled with
    recommended_invention_runs. Those stay on esi_stock_at_location - plain
    items, no BPO/BPC/relic ambiguity to worry about.

    Demand aggregation lives in _invention_input_demand. plan_production's
    Buy List calls that same helper, so gross demand (needed) is identical
    on both surfaces. This table's missing is the station shortfall: what
    still has to be hauled to cfg.invention_location_id. The Buy List
    answers what still has to be bought and nets that same needed figure
    against stock at every location, so its quantity can be lower than
    this table's missing when the inputs are already owned somewhere else.
    Confirmed with the user 2026-10-08. The demand is the full buffered
    figure above, and every Tech II stock target on invention_list
    contributes, including targets the margin gate dropped from the build
    chain. Real T1 blueprint runs stay off the Buy List (copied from owned
    BPOs; the T1 BPC table covers them). When invention_location_id is
    unset this function returns [], because there is no station to compare
    against."""
    if cfg.invention_location_id is None:
        return []

    demand, t1_blueprint_type_ids = _invention_input_demand(invention_list)

    rows = []
    for type_id, needed in demand.items():
        if _is_purchasable_invention_input(type_id, t1_blueprint_type_ids):
            available = _stock_at_location(
                type_id, cfg.invention_location_id,
                exclude_intake_at_location_id=cfg.home_location_id)
        else:
            available = _available_blueprint_copies(type_id, cfg.invention_location_id)
        sde_type = storage.get_sde_type(type_id)
        name = sde_type[2] if sde_type else str(type_id)
        missing = max(0.0, needed - available)
        unit_volume = _haul_volume(type_id, cfg) or 0.0
        rows.append(LogisticsRow(
            category="Invention", location_id=cfg.invention_location_id, type_id=type_id, type_name=name,
            needed=needed, available=available, missing=missing, volume_m3=missing * unit_volume,
        ))
    rows.sort(key=lambda r: -r.missing)
    return rows


def _invention_input_demand(invention_list: list[InventionNeedRow]
                             ) -> tuple[dict[int, float], set[int]]:
    """Gross invention inputs per type_id, plus the T1 blueprint / relic
    type_ids those rows consume.

    Datacores and decryptors scale with recommended_invention_runs (one
    decryptor per attempt, datacore_qty times attempts). T1 blueprint runs
    and Tech III relics scale with t1_bpc_target_runs. The "None" decryptor
    sentinel (type_id 0, GitHub issue #13) is never a demand row.

    invention_logistics and the Buy List merge both call this helper, the
    same single-formula rule as _invention_need_row's SF-7 note: gross
    needed must not be able to differ between the two surfaces. How much of
    that needed figure is already on hand is a separate question, and the
    two surfaces answer it against different stock (the invention station,
    or every location)."""
    demand: dict[int, float] = {}
    t1_blueprint_type_ids: set[int] = set()
    for need in invention_list:
        t1_needed = need.t1_bpc_target_runs
        rec = need.recommended_invention_runs
        if t1_needed <= 0 and rec <= 0:
            continue
        if t1_needed > 0:
            demand[need.t1_blueprint_type_id] = demand.get(need.t1_blueprint_type_id, 0.0) + t1_needed
            t1_blueprint_type_ids.add(need.t1_blueprint_type_id)

        if rec <= 0:
            continue
        decryptor = DECRYPTORS.get(need.decryptor)
        # decryptor.type_id == 0 is the "None" entry's own sentinel (no
        # decryptor used) - not a real EVE item. SDE type_id 0 happens to be
        # named "#System", so without this guard it showed up as a bogus
        # demand row (GitHub issue #13).
        if decryptor is not None and decryptor.type_id != 0:
            demand[decryptor.type_id] = demand.get(decryptor.type_id, 0.0) + rec

        # Filtered by the invented blueprint: one relic grade invents all
        # four Tech III cruisers, each with its own racial datacores.
        _, bp = classify_activity(need.type_id)
        recipe = storage.get_invention_recipe(need.t1_blueprint_type_id, bp[0] if bp else None)
        for datacore_id, datacore_qty in (recipe.get("datacores", []) if recipe else []):
            demand[datacore_id] = demand.get(datacore_id, 0.0) + datacore_qty * rec
    return demand, t1_blueprint_type_ids


def _is_purchasable_invention_input(type_id: int, t1_blueprint_type_ids: set[int]) -> bool:
    """Datacores, decryptors and Tech III relics are bought. A real T1
    blueprint (BPC runs copied from an owned BPO) is not. type_id 0 is the
    None-decryptor sentinel (GitHub issue #13)."""
    if type_id <= 0:
        return False
    is_real_t1_blueprint = (
        type_id in t1_blueprint_type_ids
        and storage.get_type_category(type_id) != ANCIENT_RELIC_CATEGORY_ID
    )
    return not is_real_t1_blueprint


def _merge_invention_inputs_into_buy_totals(invention_list: list[InventionNeedRow],
                                             buy_totals: dict[int, float],
                                             gross_demand: dict[int, float],
                                             stock_used: dict[int, float],
                                             manual_stock: dict[int, float],
                                             cfg: ProductionConfig) -> None:
    """Add invention shortfall onto buy_totals and the gross demand that
    feeds on_hand_pct. Mutates all three dicts; stock_used records what
    this step consumes.

    Purchasable inputs only (see _is_purchasable_invention_input). needed
    comes from _invention_input_demand, the same gross figure
    invention_logistics displays. Availability is always _current_stock
    across every location, manual stock included, whether or not an
    invention station is configured. The Logistics table keeps its own
    station-only netting for the haul list; this function does not call it.
    Confirmed with the user 2026-10-08.

    stock_used is the ledger _expand_all already updated, against this same
    _current_stock pool. Stock it consumed for a manufacturing material is
    subtracted here before the invention shortfall is computed, then this
    step's own consumption is recorded, so one stack that is both a build
    material and an invention input is not counted twice. The shortfall is
    added on top of any quantity _expand_all already put in buy_totals.
    Gross needed is added to gross_demand. Quantities <= 0 are skipped."""
    demand, t1_blueprint_type_ids = _invention_input_demand(invention_list)

    for type_id, needed in demand.items():
        if needed <= 0 or not _is_purchasable_invention_input(type_id, t1_blueprint_type_ids):
            continue
        available = _current_stock(type_id, manual_stock, cfg, None)
        already = stock_used.get(type_id, 0.0)
        remaining = max(0.0, available - already)
        consumed = min(needed, remaining)
        stock_used[type_id] = already + consumed
        gross_demand[type_id] = gross_demand.get(type_id, 0.0) + needed
        shortfall = needed - consumed
        if shortfall > 0:
            buy_totals[type_id] = buy_totals.get(type_id, 0.0) + shortfall


def t1_bpc_invention_needs(invention_list: list[InventionNeedRow],
                            cfg: ProductionConfig = PRODUCTION_CONFIG) -> list[T1BpcInventionNeedRow]:
    """GitHub issue #114: invention_logistics above mixes T1 BPCs, decryptors
    and datacores into one flat LogisticsRow list, which makes "how many BPC
    runs am I short, and do I even own the BPO to print more" hard to see
    for the thing that actually matters most - the T1 BPC itself. This is
    the T1-blueprint-only slice of invention_logistics' T1 demand
    (t1_bpc_target_runs, the independent forward buffer - see that
    function's own docstring), plus a BPO-presence check
    invention_logistics has no reason to compute.

    Despite this function's own name, `type_id` here can also be a Tech III
    relic (production/constants.py's ANCIENT_RELIC_CATEGORY_ID) - see
    invention_logistics' own docstring for why that needs
    esi_stock_at_location instead of available_blueprint_copies (confirmed
    real bug, reported by a user, 2026-08-30: every relic used to be routed
    through available_blueprint_copies unconditionally, always showing 0
    available regardless of real stock). bpo_present needs no equivalent
    branch - storage.has_bpo_at_location naturally returns False for a relic
    already (a relic type_id never has a quantity==-1 row in character_
    blueprints/corp_blueprints, since it was never a blueprint to begin
    with), so this correctly stays False without any special-casing."""
    if cfg.invention_location_id is None:
        return []

    needed_by_t1: dict[int, int] = {}
    for need in invention_list:
        if need.t1_bpc_target_runs <= 0:
            continue
        needed_by_t1[need.t1_blueprint_type_id] = (
            needed_by_t1.get(need.t1_blueprint_type_id, 0) + need.t1_bpc_target_runs)

    rows = []
    for type_id, needed in needed_by_t1.items():
        is_relic = storage.get_type_category(type_id) == ANCIENT_RELIC_CATEGORY_ID
        available = int(
            _stock_at_location(
                type_id, cfg.invention_location_id,
                exclude_intake_at_location_id=cfg.home_location_id) if is_relic
            else _available_blueprint_copies(type_id, cfg.invention_location_id)
        )
        sde_type = storage.get_sde_type(type_id)
        name = sde_type[2] if sde_type else str(type_id)
        rows.append(T1BpcInventionNeedRow(
            type_id=type_id, name=name, needed=needed, available=available,
            missing=max(0, needed - available),
            bpo_present=_has_bpo_at_location(type_id, cfg.invention_location_id),
            stockpile_pct=(available / needed * 100) if needed > 0 else 0.0,
        ))
    rows.sort(key=lambda r: -r.missing)
    return rows


class PlannerValuationError(RuntimeError):
    """Raised by planner_unit_values when job-cost inputs are unreliable so
    the realized-profit loader skips freezing build valuations for this run
    (falls back to The Forge average; next rebuild retries)."""


@storage.with_batch_session()
@with_planner_reads
def planner_unit_values(type_ids: Iterable[int],
                        cfg: ProductionConfig = PRODUCTION_CONFIG) -> dict[int, tuple[float, str]]:
    """What the planner would pay for one unit right now: the cheaper of the
    buy-list purchase price (pricing.buy_price: home market or hub plus
    freight, both with the buy broker fee) and its own build cost, exactly
    as _unit_cost decides it. {type_id: (value, source)} with source
    "buy_home", "buy_hub" or "build"; types the planner cannot price are
    left out. Production realized profit values stock without a purchase
    with this (plan D5/D8).

    Raises PlannerValuationError when adjusted prices or cost indices are
    unavailable (including after Fix 1's stale window expires), so a rebuild
    during an outage does not freeze understated build costs."""
    ids = sorted({int(t) for t in type_ids})
    if not ids:
        return {}
    ctx = _PlanContext(cfg, extra_type_ids=ids)
    # getattr: unit tests stub _PlanContext with a SimpleNamespace that may
    # omit the new reliability fields (treat missing as reliable).
    if not getattr(ctx, "job_costs_reliable", True):
        log.warning(
            "planner_unit_values: job costs unreliable "
            "(adjusted_prices_available=%s, cost_indices_available=%s); refusing to value",
            getattr(ctx, "adjusted_prices_available", True),
            getattr(ctx, "cost_indices_available", True),
        )
        raise PlannerValuationError(
            "Job cost inputs unavailable; refusing planner valuations for this run"
        )
    memo: dict[int, Optional[float]] = {}
    t2_memo: dict[int, tuple[float, float, Optional[str]]] = {}
    out: dict[int, tuple[float, str]] = {}
    for type_id in ids:
        value = _unit_cost(type_id, cfg, ctx.home, ctx.jita, memo, ctx.selected_decryptors,
                           t2_memo, ctx.cost_indices, ctx.adjusted_prices)
        if value is None or value <= 0:
            continue
        volume = _haul_volume(type_id, cfg)
        buy = pricing.buy_price(type_id, ctx.home, ctx.jita, volume, cfg)
        if buy is not None and value >= buy - 1e-9:
            where = pricing.buy_source(type_id, ctx.home, ctx.jita, volume, cfg)
            source = "buy_home" if where == "C-J" else "buy_hub"
        else:
            source = "build"
        out[type_id] = (float(value), source)
    return out


@storage.with_batch_session()
def planner_buy_prices(type_ids: Iterable[int],
                       cfg: ProductionConfig = PRODUCTION_CONFIG) -> dict[int, tuple[float, str]]:
    """The buy-list purchase price right now (pricing.buy_price: home market
    or hub plus freight, both with the buy broker fee), whether or not
    building would be cheaper. {type_id: (value, "buy_home" | "buy_hub")};
    types with no sell order anywhere are left out. Doctrine's production
    saving freezes this (unified plan U9)."""
    ids = sorted({int(t) for t in type_ids})
    if not ids:
        return {}
    home = pricing.home_prices(cfg, ids)
    jita = pricing.jita_prices(ids, cfg.hub_region_id)
    out: dict[int, tuple[float, str]] = {}
    for type_id in ids:
        volume = _haul_volume(type_id, cfg)
        buy = pricing.buy_price(type_id, home, jita, volume, cfg)
        if buy is None or buy <= 0:
            continue
        where = pricing.buy_source(type_id, home, jita, volume, cfg)
        out[type_id] = (float(buy), "buy_home" if where == "C-J" else "buy_hub")
    return out
