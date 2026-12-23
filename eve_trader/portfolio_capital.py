"""Capital deployed, aggregated from the realized-profit ledger.

Listed quantities draw the item layers of that type in the order a sale
does (D6: produced, opening, then the rest, oldest first in each group),
then outstanding contract quantities. What remains is stock.
Coverage is the share of a bucket's market value whose cost is tracked, not
a share of units: a pile of cheap ammunition must not outweigh the ships.
Goods without a price have no value to weigh and are named in `reasons`.
Blueprint-copy run layers are their own bucket, counted in runs and valued
at the per-run copy/invention value; sell orders and contracts never draw
from them.
Unrealized profit is market value minus cost for units that have both.
A missing price is left out of both sides. Escrow stays unknown (None)
until every open buy has an archived escrow amount.
"""
from __future__ import annotations

from typing import Optional

from .realized.costing import ORIGIN_OPENING, sale_rank

_EPS = 1e-9

REASON_OPENING = "opening"
REASON_NO_LAYER = "no_layer"
REASON_UNPRICED = "unpriced"


def _estimated_reason(layer: dict) -> Optional[str]:
    """Why the cost of a layer is an estimate; None when it is tracked."""
    if layer.get("origin") == ORIGIN_OPENING:
        return REASON_OPENING
    if layer.get("estimated_origin"):
        return "unknown_origin"
    for flag in ("price_missing", "assumed_me", "assumed_decryptor"):
        if layer.get(flag):
            return flag
    return None


UNIT_ITEM = "item"
UNIT_BPC_RUN = "bpc_run"


def _queues(layers: list[dict]) -> dict[tuple[int, str], list[dict]]:
    queues: dict[tuple[int, str], list[dict]] = {}
    for layer in layers:
        key = (int(layer["type_id"]), str(layer.get("unit") or UNIT_ITEM))
        queues.setdefault(key, []).append({
            "quantity": float(layer["quantity"]),
            "unit_cost": float(layer["unit_cost"]),
            "origin": layer.get("origin"),
            "reason": _estimated_reason(layer),
        })
    for queue in queues.values():
        queue.sort(key=lambda layer: sale_rank(layer["origin"]))
    return queues


def _add_reason(reasons: dict, reason: Optional[str], quantity: float, unit_price: Optional[float]) -> None:
    if reason is None or quantity <= _EPS:
        return
    row = reasons.setdefault(reason, {"reason": reason, "quantity": 0.0, "market_value": 0.0})
    row["quantity"] += quantity
    row["market_value"] += quantity * float(unit_price or 0.0)


def _take(queue: list[dict], need: float, unit_price: Optional[float], reasons: dict) -> float:
    """Draw `need` units and return their cost. The estimated part is added
    to `reasons`, valued at `unit_price`."""
    cost = 0.0
    while need > _EPS and queue:
        layer = queue[0]
        take = min(need, layer["quantity"])
        cost += take * layer["unit_cost"]
        _add_reason(reasons, layer["reason"], take, unit_price)
        layer["quantity"] -= take
        need -= take
        if layer["quantity"] <= _EPS:
            queue.pop(0)
    _add_reason(reasons, REASON_NO_LAYER, need, unit_price)
    return cost


def _contract_unit_prices(items: list[dict], prices: dict) -> list[dict]:
    """Split each contract's price across its items by wealth-price weight.
    A contract with no price uses the wealth price per unit instead."""
    grouped: dict[int, list[dict]] = {}
    for item in items:
        grouped.setdefault(int(item["contract_id"]), []).append(item)
    out = []
    for rows in grouped.values():
        price = rows[0].get("contract_price")
        if price is None:
            for row in rows:
                unit = prices.get(int(row["type_id"]))
                out.append({**row, "unit_price": unit})
            continue
        weights = []
        for row in rows:
            unit = prices.get(int(row["type_id"]))
            weights.append(float(row["quantity"]) * unit if unit is not None else 0.0)
        if sum(weights) <= _EPS:
            weights = [float(row["quantity"]) for row in rows]
        total_weight = sum(weights) or 1.0
        for row, weight in zip(rows, weights):
            quantity = float(row["quantity"])
            share = float(price) * weight / total_weight
            out.append({**row, "unit_price": (share / quantity) if quantity else None})
    return out


def _bucket(key: str, label: str, quantity: float, cost: Optional[float], market: Optional[float],
            reasons: Optional[dict] = None, extra: Optional[dict] = None) -> dict:
    rows = sorted((reasons or {}).values(), key=lambda r: (-r["market_value"], r["reason"]))
    if cost is None or market is None:
        unrealized = None
        coverage = None
        estimated = False
    elif quantity is None:
        unrealized = market - cost
        coverage = 1.0
        estimated = False
    else:
        unrealized = market - cost
        estimated_value = sum(r["market_value"] for r in rows)
        coverage = None if market <= _EPS else min(max(1.0 - estimated_value / market, 0.0), 1.0)
        estimated = bool(rows)
    row = {
        "key": key,
        "label": label,
        "quantity": quantity,
        "cost_basis": cost,
        "market_value": market,
        "unrealized": unrealized,
        "coverage": coverage,
        "estimated": estimated,
        "reasons": rows if estimated else [],
    }
    if extra:
        row.update(extra)
    return row


def _finish(buckets: list[dict]) -> dict:
    """The total covers the buckets that have both a cost and a market
    value, so market - cost is unrealized for the same goods. A bucket
    without one (running jobs, escrow not stored yet) keeps its own row and
    is named in `excluded`; it does not blank the whole total."""
    included = [
        row for row in buckets
        if row["cost_basis"] is not None and row["market_value"] is not None
    ]
    excluded = [row["key"] for row in buckets if row not in included]
    cost = sum(row["cost_basis"] for row in included) if included else None
    market = sum(row["market_value"] for row in included) if included else None
    unrealized = None if cost is None or market is None else market - cost
    estimated = any(row["estimated"] for row in included)
    coverages = [row["coverage"] for row in included if row["coverage"] is not None]
    coverage = min(coverages) if coverages else None
    return {
        "source": "realized-profit ledger",
        "needs_rebuild": False,
        "hint": None,
        "buckets": buckets,
        "total": {
            "cost_basis": cost,
            "market_value": market,
            "unrealized": unrealized,
            "estimated": estimated,
            "coverage": coverage,
            "excluded": excluded,
        },
    }


def needs_rebuild(hint: str) -> dict:
    """No ledger run, or the run was built from other shared owners than
    today's: no buckets and no total until the next recompute."""
    return {
        "source": "realized-profit ledger",
        "needs_rebuild": True,
        "hint": hint,
        "buckets": [],
        "total": {
            "cost_basis": None,
            "market_value": None,
            "unrealized": None,
            "estimated": False,
            "coverage": None,
            "excluded": [],
        },
    }


def report(
    layers: list[dict],
    listed: list[dict],
    contracts: list[dict],
    escrow: Optional[float],
    prices: dict,
    in_production: Optional[dict] = None,
    bpc_run_prices: Optional[dict] = None,
) -> dict:
    """`layers` are oldest-first within each type, with `unit` "item"
    (default) or "bpc_run". `listed` is {type_id, quantity, order_price}.
    `contracts` is {contract_id, type_id, quantity, contract_price}.
    `escrow` None means unknown. `in_production` {count, cost} is omitted
    when count is 0. `bpc_run_prices` is the value per copy run by
    blueprint type; a run type without one is left out of both sides.
    """
    queues = _queues(layers)
    listed_by_type: dict[int, float] = {}
    listed_value: dict[int, float] = {}
    listed_market = 0.0
    listed_comparison = 0.0
    listed_comparison_known = False
    for row in listed:
        type_id = int(row["type_id"])
        quantity = float(row["quantity"])
        listed_by_type[type_id] = listed_by_type.get(type_id, 0.0) + quantity
        value = quantity * float(row["order_price"])
        listed_value[type_id] = listed_value.get(type_id, 0.0) + value
        listed_market += value
        wealth = prices.get(type_id)
        if wealth is not None:
            listed_comparison += quantity * float(wealth)
            listed_comparison_known = True

    # Several orders or contracts of one type share its average price.
    listed_cost = 0.0
    listed_reasons: dict[str, dict] = {}
    for type_id, quantity in listed_by_type.items():
        unit = listed_value[type_id] / quantity if quantity > _EPS else None
        listed_cost += _take(queues.setdefault((type_id, UNIT_ITEM), []), quantity, unit, listed_reasons)

    priced_contracts = _contract_unit_prices(contracts, prices)
    contract_qty: dict[int, float] = {}
    contract_value: dict[int, float] = {}
    contract_market = 0.0
    contract_market_known = True
    contract_quantity = 0.0
    for row in priced_contracts:
        type_id = int(row["type_id"])
        quantity = float(row["quantity"])
        contract_qty[type_id] = contract_qty.get(type_id, 0.0) + quantity
        contract_quantity += quantity
        if row["unit_price"] is None:
            contract_market_known = False
        else:
            value = quantity * float(row["unit_price"])
            contract_value[type_id] = contract_value.get(type_id, 0.0) + value
            contract_market += value

    contract_cost = 0.0
    contract_reasons: dict[str, dict] = {}
    for type_id, quantity in contract_qty.items():
        unit = contract_value.get(type_id, 0.0) / quantity if quantity > _EPS else None
        contract_cost += _take(queues.setdefault((type_id, UNIT_ITEM), []), quantity, unit, contract_reasons)

    stock_market = 0.0
    stock_qty = 0.0
    stock_reasons: dict[str, dict] = {}
    stock_cost_basis = 0.0
    for (type_id, unit), queue in queues.items():
        if unit != UNIT_ITEM:
            continue
        price = prices.get(type_id)
        for layer in queue:
            if layer["quantity"] <= _EPS:
                continue
            stock_qty += layer["quantity"]
            if price is None:
                # No price: leave the units out of both market and the cost
                # unrealized subtracts, and name them as unpriced.
                _add_reason(stock_reasons, REASON_UNPRICED, layer["quantity"], None)
            else:
                _add_reason(stock_reasons, layer["reason"], layer["quantity"], price)
                stock_cost_basis += layer["quantity"] * layer["unit_cost"]
                stock_market += layer["quantity"] * float(price)

    run_prices = bpc_run_prices or {}
    runs = runs_cost = runs_market = 0.0
    runs_reasons: dict[str, dict] = {}
    for (type_id, unit), queue in queues.items():
        if unit != UNIT_BPC_RUN:
            continue
        price = run_prices.get(type_id)
        for layer in queue:
            if layer["quantity"] <= _EPS:
                continue
            runs += layer["quantity"]
            if price is None:
                _add_reason(runs_reasons, REASON_UNPRICED, layer["quantity"], None)
            else:
                _add_reason(runs_reasons, layer["reason"], layer["quantity"], price)
                runs_cost += layer["quantity"] * layer["unit_cost"]
                runs_market += layer["quantity"] * float(price)

    listed_qty = sum(listed_by_type.values())
    buckets = [
        _bucket("stock", "Stock", stock_qty, stock_cost_basis, stock_market, stock_reasons),
    ]
    if runs > _EPS:
        # Quantity is in runs, not items.
        buckets.append(_bucket(
            "bpc_runs", "Blueprint copies", runs, runs_cost, runs_market, runs_reasons,
        ))
    buckets += [
        _bucket(
            "listed", "Listed for sale", listed_qty, listed_cost, listed_market, listed_reasons,
            {"comparison_value": listed_comparison if listed_comparison_known else None},
        ),
        _bucket(
            "contracts", "In outstanding contracts", contract_quantity,
            contract_cost, contract_market if contract_market_known else None, contract_reasons,
        ),
        _bucket("escrow", "Buy-order escrow", None, escrow, escrow),
    ]
    if in_production and int(in_production.get("count") or 0) > 0:
        buckets.append(_bucket(
            "in_production", "In production", float(in_production["count"]),
            float(in_production["cost"]), None,
        ))
    return _finish(buckets)
