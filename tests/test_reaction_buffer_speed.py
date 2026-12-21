"""The buffer solve's speed and quality (docs/REACTION_CAPACITY_PLAN.md,
"Solver speed"): bounded integer columns, the scaled model, and the shared
solution cache. All layers are synthetic."""
from __future__ import annotations

import math
import random
import threading
from dataclasses import replace

import numpy as np
import pytest

from eve_trader.production import reaction_capacity as rc
from eve_trader.production.reaction_capacity import (
    ReactionLayer,
    ReactionRecipe,
    ReactionWindow,
    solve,
)

FUEL = 8999
BUFFER_SOLVE = dict(hard_w1_slots=True, no_hard_shorts=True)


def _production_sized(seed: int, n_inter: int = 30, n_comp: int = 48):
    """Two-stage layer of production size: intermediates from raw inputs,
    composites of 2-4 intermediates that are scarce on hand, a buffer from a
    twentieth of a job to 25 jobs per composite, about 200 slots."""
    rng = random.Random(seed)
    raws = list(range(9000, 9012))
    fit = 122
    recipes, prices = [], {m: rng.uniform(50, 30_000) for m in raws}
    prices[FUEL] = 15_000.0
    demand, buffer, premium, cycle, incoming = {}, {}, {}, {}, {}
    on_hand = {m: rng.choice([0.0, 1e5, 1e6, 1e9]) for m in raws}
    on_hand[FUEL] = 1e6

    def add(product, inputs, out, owned, formula_price):
        recipes.append(ReactionRecipe(
            key=f"normal:{product}", product_type_id=product,
            blueprint_type_id=product + 10_000, seconds_per_run=9000.0,
            fee_per_run=rng.uniform(1e3, 1e5), inputs={**inputs, FUEL: 5.0},
            outputs={product: out}, fit=fit, owned_formulas=owned,
            formula_price=formula_price))

    for product in range(1000, 1000 + n_inter):
        inputs = {m: 100.0 for m in rng.sample(raws, 2)}
        add(product, inputs, 200.0, rng.choice([5, 10, 15, 20]), rng.uniform(1e7, 3e7))
        prices[product] = sum(prices[m] / 2 for m in inputs) * rng.uniform(0.9, 1.6)
        on_hand[product] = rng.choice([0.0, 0.0, 1e4, 1e5, 5e5]) * rng.uniform(0.5, 1.5)
    for product in range(2000, 2000 + n_comp):
        inputs = {1000 + i: 95.0 for i in rng.sample(range(n_inter), rng.choice([2, 2, 3, 4]))}
        out = float(rng.choice([1, 300, 750, 2000, 6000, 10_000]))
        add(product, inputs, out, rng.choice([1, 2, 5, 10, 15]), rng.uniform(1e7, 6e7))
        prices[product] = sum(prices[m] * 95 for m in inputs) / out * rng.uniform(1.0, 1.8)
        buffer[product] = rng.choice([0.05, 0.1, 0.3, 0.8, 2, 5, 12, 25]) * fit * out
        demand[product] = buffer[product] * (1 + rng.choice([0, 0, 0.2, 0.6]))
        cycle[product] = buffer[product] * rng.uniform(0, 0.5)
        premium[product] = prices[product] * rng.uniform(0, 8)
        on_hand[product] = rng.choice([0, 0, 0.3]) * demand[product]
        incoming[product] = rng.choice([0, 0, 0.2]) * demand[product]
    layer = ReactionLayer(recipes=tuple(recipes))
    window = ReactionWindow(
        slots=198, on_hand=on_hand, demand=demand, prices=prices, incoming1=incoming,
        cycle_demand=cycle, buffer=buffer, buy_premium=premium,
        carry_need=rc.carry_need_from_layer(layer, cycle))
    return layer, window


def _buffer_problem(monkeypatch, layer, window):
    """The (layer, window) ``solve`` hands to its buffer solve."""
    seen = []
    real = rc._solve_core

    def spy(core_layer, core_window):
        if core_window.buffer:
            seen.append((core_layer, core_window))
            core_window = replace(
                core_window, buffer={}, buffer_buy_cap=None, buffer_buy2_cap=None)
        return real(core_layer, core_window)

    with monkeypatch.context() as patch:
        patch.setattr(rc, "_solve_core", spy)
        solve(layer, window)
    return seen[0]


def _plain_objective(monkeypatch, layer, window, **kwargs):
    """The same model without bounds on integer columns and without scaling,
    solved to a tight gap: the reference the fast solve must match."""
    with monkeypatch.context() as patch:
        patch.setattr(rc, "_job_bounds", lambda *a: (None, None))
        patch.setattr(rc, "_scaled_milp",
                      lambda model, integrality, unit: rc._milp(model, integrality, 1.0))
        patch.setattr(rc, "_MIP_REL_GAP", 1e-7)
        patch.setattr(rc, "_MIP_TIME_LIMIT_SECONDS", 60.0)
        return rc._solve_mip(layer, window, **kwargs)


def test_production_sized_buffer_solve_does_not_need_the_time_limit(monkeypatch):
    # 78 recipes, 198 slots. Without bounded integer columns and scaling this
    # buffer solve took about 5 s (x86, 2026-12-21), with them 0.3 s. A quarter
    # of the real limit fails the former and leaves the latter 7x room on a
    # slow runner; the next test guards the same thing without a clock.
    monkeypatch.setattr(rc, "_MIP_TIME_LIMIT_SECONDS", 2.5)
    layer, window = _production_sized(22)
    plan = solve(layer, window)

    assert len(layer.recipes) == 78
    assert plan.solve_ok
    assert not any("time limit" in w.lower() or "stopped early" in w for w in plan.warnings)
    assert plan.jobs_used == window.slots
    assert plan.unmet_demand == {}


def test_integer_columns_have_small_bounds_and_the_buffer_model_is_scaled(monkeypatch):
    # Independent of machine speed: what makes the solve fast is in the model.
    layer, window = _production_sized(22)
    models = []
    real = rc.linprog

    def spy(**kwargs):
        if kwargs.get("integrality") is not None:
            models.append(kwargs)
        return real(**kwargs)

    monkeypatch.setattr(rc, "linprog", spy)
    solve(layer, window)

    assert len(models) == 2     # demand without buffer, then with it
    plain, scaled = models
    n = len(layer.recipes)
    for model, count in ((plain, n), (scaled, 2 * n)):
        # Last n integer columns: new formulas; the n before them: W1 jobs.
        columns = np.flatnonzero(model["integrality"])[-count:]
        highs = [model["bounds"][i][1] for i in columns]
        assert all(high is not None and high == int(high) for high in highs)
        # Far below the 1e9+ integer bounds that hung HiGHS on aarch64.
        assert max(highs) < 10_000
    assert np.abs(scaled["A_ub"]).max() < 2.0
    assert scaled["options"]["mip_rel_gap"] == rc._MIP_REL_GAP


def test_buffer_solve_matches_the_plain_model_on_production_sized_layers(monkeypatch):
    for seed in (22, 5):
        layer, window = _buffer_problem(monkeypatch, *_production_sized(seed, 20, 24))
        fast = rc._solve_mip(layer, window, **BUFFER_SOLVE)
        plain = _plain_objective(monkeypatch, layer, window, **BUFFER_SOLVE)
        assert fast.success and plain.success
        gap = max(rc._MIP_ABS_GAP, rc._MIP_REL_GAP * abs(plain.objective))
        assert abs(fast.objective - plain.objective) <= 1.01 * gap


def _small_random(seed: int):
    """Small layer with everything that moves the bounds: alchemy with
    several outputs, carry credit, manual choices, waits, few slots."""
    rng = random.Random(seed)
    raws = [9000, 9001]
    prices = {m: rng.uniform(1, 100) for m in raws}
    on_hand = {m: rng.choice([0.0, 500.0, 1e5]) for m in raws}
    recipes, demand, buffer, incoming = [], {}, {}, {}
    inters = [1000 + i for i in range(rng.randint(1, 3))]
    comps = [2000 + i for i in range(rng.randint(1, 4))]

    def add(kind, product, inputs, outputs):
        recipes.append(ReactionRecipe(
            key=f"{kind}:{product}", product_type_id=product,
            blueprint_type_id=product + (7000 if kind == "alchemy" else 5000),
            seconds_per_run=1.0, fee_per_run=rng.uniform(1, 50), inputs=inputs,
            outputs=outputs, fit=rng.randint(3, 40), owned_formulas=rng.randint(0, 4),
            formula_price=rng.choice([None, 1e3, 1e6])))

    for p in inters:
        add("normal", p, {rng.choice(raws): float(rng.randint(1, 10))},
            {p: rng.choice([10.0, 20.0, 200.0])})
        prices[p] = rng.uniform(50, 500)
        on_hand[p] = rng.choice([0.0, 300.0, 5000.0])
        if rng.random() < 0.3:
            add("alchemy", p, {raws[0]: 5.0}, {p: 3.0, raws[1]: 4.0})
        if rng.random() < 0.4:
            buffer[p] = rng.uniform(10, 3000)
            demand[p] = buffer[p] + rng.choice([0, 500])
    for p in comps:
        add("normal", p, {m: rng.uniform(1, 20) for m in rng.sample(inters, min(2, len(inters)))},
            {p: rng.choice([1.0, 5.0, 50.0])})
        prices[p] = rng.uniform(300, 30_000)
        buffer[p] = rng.uniform(1, 3000)
        demand[p] = buffer[p] + rng.choice([0, 0, 1500])
        incoming[p] = rng.choice([0, 0, 1000])
    products = inters + comps
    return ReactionLayer(recipes=tuple(recipes)), ReactionWindow(
        slots=rng.randint(0, 12), slots2=rng.randint(0, 12), on_hand=on_hand,
        demand=demand, prices=prices, incoming1=incoming, buffer=buffer,
        carry_need={m: rng.uniform(0, 2e4) for m in raws},
        manual_buy=frozenset(p for p in products if rng.random() < 0.05),
        manual_build=frozenset(p for p in products if rng.random() < 0.08),
        chain_choice={p: "wait" for p in products if rng.random() < 0.15},
        formula_payback_cycles=rng.choice([1.0, 3.0]))


def test_bounds_and_scaling_never_cost_a_better_plan(monkeypatch):
    # Penalties small enough that solver tolerance on them is not visible.
    monkeypatch.setattr(rc, "_SHORT_PENALTY", 1e7)
    monkeypatch.setattr(rc, "_SLOT_SLACK_PENALTY", 1e9)
    monkeypatch.setattr(rc, "_MIP_REL_GAP", 1e-9)
    monkeypatch.setattr(rc, "_MIP_ABS_GAP", 1.0)
    compared = 0
    for seed in range(40):
        layer, window = _small_random(seed)
        waits = {p for p, c in window.chain_choice.items() if c == "wait"}
        for variant in (window, replace(window, demand=window.hard_demand(), buffer={})):
            fast = rc._solve_mip(layer, variant, allow_defer=waits)
            plain = _plain_objective(monkeypatch, layer, variant, allow_defer=waits)
            if not plain.success:
                continue
            compared += 1
            assert fast.success, seed
            assert fast.objective <= plain.objective + 20 + 1e-6 * abs(plain.objective), seed
    assert compared > 60


def test_recipe_loop_gets_no_run_cap():
    # Alchemy of 1 also returns 2, and 2 is made from 1: no finite use.
    def recipe(key, product, inputs, outputs):
        return ReactionRecipe(
            key=key, product_type_id=product, blueprint_type_id=product + 100,
            seconds_per_run=1.0, fee_per_run=1.0, inputs=inputs, outputs=outputs,
            fit=10, owned_formulas=1, formula_price=None)
    layer = ReactionLayer(recipes=(
        recipe("a", 1, {2: 1.0}, {1: 1.0}), recipe("b", 2, {1: 1.0}, {2: 1.0}),
        recipe("c", 3, {9: 1.0}, {3: 2.0})))
    window = ReactionWindow(
        slots=5, on_hand={9: 6.0}, demand={1: 10.0, 3: 30.0}, prices={}, cycle_demand={})
    caps = rc._useful_run_caps(layer, window, {}, {9: 0.0})
    assert caps["a"][1] == math.inf
    assert caps["b"][1] == math.inf
    assert caps["c"] == (6.0, 15.0)
    assert rc._job_bounds(layer.recipes[0], *caps["a"]) == (None, None)
    assert rc._job_bounds(layer.recipes[2], *caps["c"]) == (1.0, 1.0)


# --------------------------------------------------------- shared solutions
def _tiny():
    layer = ReactionLayer(recipes=(ReactionRecipe(
        key="r", product_type_id=1, blueprint_type_id=2, seconds_per_run=1.0,
        fee_per_run=1.0, inputs={9: 1.0}, outputs={1: 10.0}, fit=10,
        owned_formulas=3, formula_price=None),))
    window = ReactionWindow(
        slots=2, on_hand={9: 100.0}, demand={1: 50.0}, prices={1: 100.0, 9: 1.0})
    return layer, window


def _count_solves(monkeypatch):
    calls = []
    real = rc.solve
    monkeypatch.setattr(rc, "solve", lambda la, w: calls.append(1) or real(la, w))
    return calls


def test_same_input_is_solved_once_and_callers_get_their_own_copy(monkeypatch):
    calls = _count_solves(monkeypatch)
    first = rc._solve_shared(*_tiny())
    first.buy[1] = -1.0
    second = rc._solve_shared(*_tiny())
    assert len(calls) == 1
    assert second.buy.get(1) != -1.0
    rc.clear_solution_cache()
    rc._solve_shared(*_tiny())
    assert len(calls) == 2


@pytest.mark.parametrize("change", [
    {"slots": 3}, {"prices": {1: 100.0, 9: 1.5}}, {"on_hand": {9: 99.0}},
    {"buffer": {1: 5.0}}, {"chain_choice": {1: "wait"}}, {"buy_premium": {1: 1.0}},
    {"type_names": {1: "Other"}},
])
def test_any_changed_field_is_solved_again(monkeypatch, change):
    calls = _count_solves(monkeypatch)
    layer, window = _tiny()
    rc._solve_shared(layer, window)
    rc._solve_shared(layer, replace(window, **change))
    rc._solve_shared(ReactionLayer(recipes=(
        replace(layer.recipes[0], owned_formulas=1),)), window)
    assert len(calls) == 3


@pytest.mark.parametrize("bad", [
    {"solve_ok": False}, {"warnings": ("MIP time limit reached (10s)",)}])
def test_failed_or_time_limited_result_is_not_kept(monkeypatch, bad):
    calls = []
    real = rc.solve
    monkeypatch.setattr(
        rc, "solve", lambda la, w: calls.append(1) or replace(real(la, w), **bad))
    rc._solve_shared(*_tiny())
    rc._solve_shared(*_tiny())
    assert len(calls) == 2


def test_cache_is_bounded_and_concurrent_callers_share_one_solve(monkeypatch):
    calls = _count_solves(monkeypatch)
    barrier = threading.Barrier(3)

    def run():
        barrier.wait()
        rc._solve_shared(*_tiny())

    threads = [threading.Thread(target=run) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(calls) == 1
    layer, window = _tiny()
    for slots in range(3, 3 + rc._SOLUTION_CACHE_MAX + 2):
        rc._solve_shared(layer, replace(window, slots=slots))
    assert len(rc._solution_cache) == rc._SOLUTION_CACHE_MAX
    assert rc._solution_key_locks == {}
