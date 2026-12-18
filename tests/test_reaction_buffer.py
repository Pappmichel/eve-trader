"""Overbuild buffer on reaction products (docs/REACTION_CAPACITY_PLAN.md D9,
revised 2026-11-02): the buffer is reacted with spare slots only and never
bought; real need is still bought when slots are short."""
from __future__ import annotations

from dataclasses import replace

import pytest

from eve_trader.production import engine
from eve_trader.production.config import ProductionConfig
from eve_trader.production.reaction_capacity import (
    ReactionLayer,
    ReactionRecipe,
    ReactionWindow,
    fit_runs,
    plan_payload,
    solve,
    WindowState,
)

RAW = 9000


def _recipe(key, product, *, seconds=86400.0, fee=100.0, out=100.0, formulas=10,
            inputs=None):
    return ReactionRecipe(
        key=key, product_type_id=product, blueprint_type_id=product + 1000,
        seconds_per_run=seconds, fee_per_run=fee,
        inputs=inputs if inputs is not None else {RAW: 1.0},
        outputs={product: out}, fit=fit_runs(seconds, 13.0),
        owned_formulas=formulas, formula_price=None,
    )


def _window(demand, buffer, *, slots, on_hand=None, prices=None, slots2=None):
    base_prices = {RAW: 1.0}
    for p in demand:
        base_prices[p] = 10_000.0
    base_prices.update(prices or {})
    return ReactionWindow(
        slots=slots, slots2=slots2, on_hand=on_hand or {RAW: 1e9}, demand=demand,
        prices=base_prices, buffer=buffer, cycle_demand={},
    )


def test_buffer_is_never_bought_when_slots_are_short():
    # One slot makes 1,300 units (13 runs x 100). Need 1,000, buffer 5,000.
    layer = ReactionLayer(recipes=[_recipe("r", 1)])
    plan = solve(layer, _window({1: 6000.0}, {1: 5000.0}, slots=1))

    assert plan.buy.get(1, 0.0) < 1e-6
    assert plan.unmet_demand == {}
    assert {a.recipe_key: a.jobs for a in plan.recipes}["r"] == 1
    assert plan.buffer_target == {1: 5000.0}
    assert abs(plan.buffer_open[1] - (5000.0 - 300.0)) < 1e-6


def test_need_is_still_bought_when_slots_are_short():
    # Need 3,000 on one slot (1,300 per job): 1,700 bought, buffer stays open.
    layer = ReactionLayer(recipes=[_recipe("r", 1)])
    plan = solve(layer, _window({1: 8000.0}, {1: 5000.0}, slots=1))

    assert abs(plan.buy.get(1, 0.0) - 1700.0) < 1e-6
    assert plan.buffer_open[1] == 5000.0
    assert not any("Unmet" in w for w in plan.warnings)


def test_spare_slots_fill_the_buffer_worth_most_per_slot():
    cheap = _recipe("cheap", 1)
    dear = _recipe("dear", 2)
    layer = ReactionLayer(recipes=[cheap, dear])
    window = _window(
        {1: 2600.0, 2: 2600.0}, {1: 2600.0, 2: 2600.0}, slots=2,
        prices={1: 50.0, 2: 10_000.0})
    plan = solve(layer, window)

    jobs = {a.recipe_key: a.jobs for a in plan.recipes}
    assert jobs.get("dear") == 2
    assert jobs.get("cheap", 0) == 0
    assert plan.buy == {}
    assert plan.buffer_open.get(2, 0.0) < 1e-6
    assert plan.buffer_open[1] == 2600.0


def test_raw_inputs_may_be_bought_for_buffer_jobs():
    layer = ReactionLayer(recipes=[_recipe("r", 1)])
    plan = solve(layer, _window({1: 1300.0}, {1: 1300.0}, slots=1, on_hand={RAW: 0.0}))

    assert {a.recipe_key: a.jobs for a in plan.recipes}["r"] == 1
    assert plan.buy.get(RAW, 0.0) >= 13.0 - 1e-6
    assert plan.buy.get(1, 0.0) < 1e-6
    assert plan.buffer_open == {}


def test_intermediate_is_not_bought_to_make_a_buffer_composite():
    # Composite 2 needs intermediate 1 (not on hand). Only the buffer wants 2:
    # buying 1 to react 2 would be buying the buffer through its input.
    inter = _recipe("inter", 1)
    comp = _recipe("comp", 2, inputs={1: 1.0})
    layer = ReactionLayer(recipes=[inter, comp])
    window = _window({2: 1300.0}, {2: 1300.0}, slots=5,
                     on_hand={RAW: 1e9, 1: 0.0}, prices={1: 10.0, 2: 1_000_000.0})
    plan = solve(layer, window)

    assert plan.buy.get(1, 0.0) < 1e-6
    assert plan.buy.get(2, 0.0) < 1e-6
    assert "comp" not in {a.recipe_key for a in plan.recipes if a.jobs}


def test_no_buffer_keeps_todays_result():
    layer = ReactionLayer(recipes=[_recipe("r", 1)])
    with_empty = solve(layer, _window({1: 3000.0}, {}, slots=1))
    assert abs(with_empty.buy.get(1, 0.0) - 1700.0) < 1e-6
    assert with_empty.buffer_target == {}
    assert with_empty.buffer_open == {}


def test_payload_lists_buffer_rows(monkeypatch):
    from eve_trader.production import reaction_capacity as rc
    monkeypatch.setattr(rc, "_type_names", lambda ids: {1: "Sylramic Fibers"})
    layer = ReactionLayer(recipes=[_recipe("r", 1)])
    plan = solve(layer, _window({1: 6000.0}, {1: 5000.0}, slots=1))
    state = WindowState(total_slots=1, busy_slots=0, free_slots=1, busy_slots_w2=0,
                        free_slots_w2=1, on_hand_from_jobs={}, incoming1_from_jobs={},
                        incoming2_from_jobs={})
    payload = plan_payload(plan, state, ProductionConfig())
    # The one W2 slot makes another 1,300 (13 runs x 100) of the open buffer.
    (row,) = payload["buffer"]
    assert row.pop("open_after_w2") == pytest.approx(4700.0 - 1300.0)
    assert row == {
        "product_type_id": 1, "type_name": "Sylramic Fibers",
        "target": 5000.0, "open": 4700.0, "filled": 300.0,
    }


def test_expand_all_reports_the_buffer_at_the_reaction_boundary(monkeypatch):
    # Component 100 (built, base 10 runs) needs 5 x reaction product 200 per run.
    def classify(type_id):
        if type_id == 100:
            return "Advanced Component", (1100, 1, 1)
        if type_id == 200:
            return "Reaction", (1200, 11, 1)
        return None, None

    monkeypatch.setattr(engine, "classify_activity", classify)
    monkeypatch.setattr(engine, "_buy_or_build_decision", lambda *a, **k: "Build")
    monkeypatch.setattr(engine, "_activity_mods", lambda *a, **k: (1.0, 1.0, 0.0))
    monkeypatch.setattr(engine.storage, "get_blueprint_materials",
                        lambda bp, act: [(200, 5)] if bp == 1100 else [])
    cfg = ProductionConfig()
    cfg.component_overbuild = 0.7
    demand: dict[int, float] = {}
    buffer: dict[int, float] = {}
    engine._expand_all(
        {100: 4.0}, cfg, {}, {}, {}, {}, {}, {}, {}, {}, {100: 10.0},
        stop_at_reactions=True, reaction_demand=demand, reaction_buffer=buffer)

    assert demand == {200: 4 * 5 + 0.7 * 5 * 10}
    assert buffer == {200: 0.7 * 5 * 10}


# ------------------------------------------------- buffer valued in W2 as well
INTER, COMP = 1, 2


def _chain_layer():
    # 100 intermediate -> 100 composite per run; 13 runs per job.
    inter = _recipe("inter", INTER)
    comp = _recipe("comp", COMP, inputs={INTER: 100.0})
    return ReactionLayer(recipes=[inter, comp])


def _stage1(layer, window):
    from eve_trader.production import reaction_capacity as rc
    return rc._solve_core(layer, replace(
        window, demand=window.hard_demand(), buffer={}, buffer_buy_cap=None))


def test_idle_w1_slots_react_intermediates_for_w2_buffer_composites():
    # Need 1,300 composites, buffer 6,500 more. No intermediate on hand: the
    # need buys its intermediates (stage 1); the buffer cannot be made in W1
    # (its intermediate is neither on hand nor buyable for it), so idle W1
    # slots react intermediates that W2 turns into buffer composites.
    layer = _chain_layer()
    window = _window({COMP: 7800.0}, {COMP: 6500.0}, slots=10, on_hand={RAW: 1e9},
                     prices={INTER: 10_000.0, COMP: 1_000_000.0})
    stage1 = _stage1(layer, window)
    plan = solve(layer, window)

    w1_jobs = {a.recipe_key: a.jobs for a in plan.recipes}
    assert w1_jobs.get("inter", 0) >= 5
    assert plan.jobs_used <= window.slots
    w2_runs = {a.recipe_key: a.runs for a in plan.next_window.recipes}
    assert w2_runs.get("comp", 0.0) >= 65.0 - 1e-6
    # Reaction products are never bought for the buffer, in W1 or W2.
    s1_buy2 = stage1.next_window.buy if stage1.next_window else {}
    for p in (INTER, COMP):
        assert plan.buy.get(p, 0.0) <= stage1.buy.get(p, 0.0) + 1e-6
        assert plan.next_window.buy.get(p, 0.0) <= s1_buy2.get(p, 0.0) + 1e-6
    assert plan.buy.get(COMP, 0.0) < 1e-6
    assert plan.unmet_demand == stage1.unmet_demand == {}
    assert plan.buffer_open[COMP] > 6000.0
    assert plan.buffer_open_after_w2.get(COMP, 0.0) < plan.buffer_open[COMP]
    assert plan.buffer_open_after_w2.get(COMP, 0.0) < 1.0


def test_w2_buffer_never_buys_the_intermediate_when_w1_has_no_slot_for_it():
    # One W1 slot, taken by the need. W2 has room, but the only way to feed W2
    # composites is buying the intermediate: the buffer stays open.
    layer = _chain_layer()
    window = _window({COMP: 7800.0}, {COMP: 6500.0}, slots=1, slots2=10,
                     on_hand={RAW: 1e9}, prices={INTER: 10_000.0, COMP: 1_000_000.0})
    stage1 = _stage1(layer, window)
    plan = solve(layer, window)

    s1_buy2 = stage1.next_window.buy if stage1.next_window else {}
    assert plan.next_window.buy.get(INTER, 0.0) <= s1_buy2.get(INTER, 0.0) + 1e-6
    assert plan.buy.get(INTER, 0.0) <= stage1.buy.get(INTER, 0.0) + 1e-6
    assert plan.buffer_open[COMP] == 6500.0
    assert plan.buffer_open_after_w2[COMP] == 6500.0


def test_buffer_filled_in_w1_when_the_intermediates_are_on_hand():
    # Enough intermediates on hand: W1 fills the buffer itself (worth more than
    # filling it in W2), nothing is left for the W2 preview.
    layer = _chain_layer()
    window = _window({COMP: 6500.0}, {COMP: 6500.0}, slots=5,
                     on_hand={RAW: 1e9, INTER: 1e6},
                     prices={INTER: 10_000.0, COMP: 1_000_000.0})
    plan = solve(layer, window)

    assert {a.recipe_key: a.jobs for a in plan.recipes}.get("comp") == 5
    assert plan.buffer_open == {}
    assert plan.buffer_open_after_w2 == {}
    w2_runs = {a.recipe_key: a.runs for a in plan.next_window.recipes}
    assert w2_runs.get("comp", 0.0) < 1e-6


def test_w2_never_drains_a_buffer_w1_filled():
    # The intermediate is buffered. The one W1 slot makes 1,300 of it, which
    # either fills its buffer or feeds the W2 need of product 3 (the
    # intermediate is too dear to buy, so stage 1 reacts it in W1 for W2 and
    # buys nothing). Filling the buffer in W1 and then using it up in W2 would
    # look like a W1 fill but leave the buffer open: W2 only fills what W1
    # left open, so the W1 output is the W2 input and the buffer stays open.
    inter = _recipe("inter", INTER)
    other = _recipe("other", 3, inputs={INTER: 100.0})
    layer = ReactionLayer(recipes=[inter, other])
    window = replace(
        _window({INTER: 1300.0}, {INTER: 1300.0}, slots=1, slots2=1,
                on_hand={RAW: 1e9}, prices={INTER: 10_000.0, 3: 1_000_000.0}),
        cycle_demand={3: 1300.0})
    plan = solve(layer, window)

    assert {a.recipe_key: a.jobs for a in plan.recipes} == {"inter": 1}
    assert plan.next_window.buy.get(INTER, 0.0) < 1e-6
    assert plan.buffer_open[INTER] == pytest.approx(1300.0)
    assert plan.buffer_open_after_w2[INTER] == pytest.approx(1300.0)


def test_runtime_guard_fifty_recipes_with_w2_buffer():
    # 25 intermediates, 25 composites of two intermediates each, a large
    # buffer on every composite, few intermediates on hand, 198 slots: every
    # slot has buffer value in W2, the hardest case for the buffer solve.
    import time
    recipes, prices, demand, buffer = [], {RAW: 1.0}, {}, {}
    for i in range(25):
        pid = 1000 + i
        recipes.append(ReactionRecipe(
            key=f"i{i}", product_type_id=pid, blueprint_type_id=5000 + i,
            seconds_per_run=3 * 3600.0, fee_per_run=1000.0 + i, inputs={RAW: 200.0},
            outputs={pid: 200.0}, fit=fit_runs(3 * 3600.0, 13.0), owned_formulas=8,
            formula_price=20e6))
        prices[pid] = 2000.0 + 50 * i
        if i % 4 == 0:
            demand[pid] = 20_000.0
    for j in range(25):
        pid = 2000 + j
        a, b = j % 25, (7 * j + 3) % 25
        if a == b:
            b = (b + 1) % 25
        recipes.append(ReactionRecipe(
            key=f"c{j}", product_type_id=pid, blueprint_type_id=6000 + j,
            seconds_per_run=3 * 3600.0, fee_per_run=5000.0 + j,
            inputs={1000 + a: 100.0, 1000 + b: 100.0, RAW: 10.0},
            outputs={pid: 200.0}, fit=fit_runs(3 * 3600.0, 13.0), owned_formulas=8,
            formula_price=50e6))
        prices[pid] = 20_000.0 + 500 * j
        buffer[pid] = 200_000.0 + 10_000 * j
        demand[pid] = (30_000.0 if j % 3 == 0 else 0.0) + buffer[pid]
    on_hand = {RAW: 1e9, **{1000 + i: 10_000.0 for i in range(0, 25, 5)}}
    layer = ReactionLayer(recipes=recipes)
    window = ReactionWindow(
        slots=198, on_hand=on_hand, demand=demand, prices=prices, buffer=buffer,
        cycle_demand={p: q / 2 for p, q in demand.items() if p not in buffer})

    t0 = time.perf_counter()
    plan = solve(layer, window)
    elapsed = time.perf_counter() - t0

    # Loose wall-clock bound (parallel test load); the solver's own time-limit
    # warning is the real guard.
    assert elapsed < 20.0, f"solve took {elapsed:.2f}s"
    assert not any("time limit" in w.lower() or "stopped early" in w for w in plan.warnings)
    assert plan.jobs_used == 198
    assert plan.unmet_demand == {}
    assert all(plan.buy.get(p, 0.0) < 1e-6 for p in buffer)
    assert all(plan.next_window.buy.get(p, 0.0) < 1e-6 for p in buffer)
    assert sum(plan.buffer_open_after_w2.values()) < sum(plan.buffer_open.values())
