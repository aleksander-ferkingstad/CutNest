"""Plan additional full sheets when the available inventory is insufficient."""

from __future__ import annotations

import logging
from collections import Counter
from dataclasses import replace

from cutnest.expand import Plan
from cutnest.model import Options
from cutnest.pack.base import Solution, Strategy
from cutnest.pack.validate import validate_solution

logger = logging.getLogger(__name__)


class ShortageStrategy:
    """Try inventory first, then make additional full sheets available to the solver."""

    def __init__(self, inner: Strategy) -> None:
        self._inner = inner
        self.name = inner.name

    def available(self) -> bool:
        return self._inner.available()

    def solve(self, plan: Plan, options: Options) -> Solution:
        stocked = {sid: stock for sid, stock in plan.stocks.items() if stock.quantity > 0}
        by_material = {
            material: [stock for stock in stocks if stock.id in stocked]
            for material, stocks in plan.stocks_by_material.items()
        }
        by_material = {material: stocks for material, stocks in by_material.items() if stocks}
        instances = tuple(inst for inst in plan.instances if inst.material in by_material)
        if instances:
            inventory_plan = replace(
                plan,
                instances=instances,
                stocks=stocked,
                by_material={
                    mat: parts for mat, parts in plan.by_material.items() if mat in by_material
                },
                stocks_by_material=by_material,
            )
            available = self._inner.solve(inventory_plan, options)
            included = {id(inst) for inst in instances}
            unplaced = {id(inst) for inst in available.unplaced}
            available = replace(
                available,
                unplaced=tuple(
                    inst
                    for inst in plan.instances
                    if id(inst) not in included or id(inst) in unplaced
                ),
            )
        else:
            available = Solution(strategy=self.name, sheets=(), unplaced=plan.instances)
        if not available.unplaced:
            return available

        # A purchase must outweigh every possible ordinary sheet cost. There can
        # never be more useful sheets than parts, since empty sheets are omitted.
        n = len(plan.instances)
        prices = [
            (s.cost if options.objective == "cost" else 10.0) or 0.0
            for s in plan.stocks.values()
            if not s.is_offcut
        ]
        penalty = (n + 1) * (max(prices, default=0.0) + 10.0)
        stocks = {}
        extras: dict[str, str] = {}
        purchase_ids = {}
        for stock in plan.stocks.values():
            if not stock.is_offcut and (stock.material not in purchase_ids or stock.purchase):
                purchase_ids[stock.material] = stock.id
        for sid, stock in plan.stocks.items():
            price = 0.0 if stock.is_offcut else stock.cost if options.objective == "cost" else 10.0
            if stock.quantity:
                stocks[sid] = stock.model_copy(update={"cost": price})
            if stock.is_offcut or purchase_ids[stock.material] != sid:
                continue
            extra_id = f"__additional__{sid}"
            while extra_id in plan.stocks or extra_id in extras:
                extra_id = f"_{extra_id}"
            extras[extra_id] = sid
            stocks[extra_id] = stock.model_copy(
                update={"id": extra_id, "quantity": n, "cost": penalty + (price or 0.0)}
            )
        by_material = {
            material: [stock for stock in stocks.values() if stock.material == material]
            for material in plan.stocks_by_material
        }
        expanded = replace(
            plan,
            stocks=stocks,
            stocks_by_material=by_material,
            additional_stock_ids=frozenset(extras),
        )
        weighted_options = options.model_copy(update={"objective": "cost"})
        planned = self._inner.solve(expanded, weighted_options)

        counts: Counter[str] = Counter()
        sheets = []
        for sheet in planned.sheets:
            sid = extras.get(sheet.stock_id, sheet.stock_id)
            sheets.append(replace(sheet, stock_id=sid, index=counts[sid]))
            counts[sid] += 1
        extra_stock = {
            sid: count - plan.stocks[sid].quantity
            for sid, count in counts.items()
            if count > plan.stocks[sid].quantity
        }
        result = Solution(
            strategy=self.name,
            sheets=tuple(sheets),
            unplaced=planned.unplaced,
            extra_stock=extra_stock,
        )
        violations = validate_solution(result, plan, options)
        if violations:
            logger.warning("additional-sheet layout rejected: %s", violations[0])
            return available
        if len(result.unplaced) >= len(available.unplaced):
            return available
        return result
