"""Prototype-first packing.

Packs one copy of each prototype assembly onto the front sheets (densely, via a
knapsack co-pack with bulk), then packs the remaining bulk on fresh sheets.
A non-PackingSolver inner strategy falls back to a plain two-phase pack.
"""

from __future__ import annotations

from collections import Counter, defaultdict

from cutnest.expand import PartInstance, Plan
from cutnest.model import Options
from cutnest.pack import packsolver
from cutnest.pack.base import Sheet, Solution, Strategy


def _sub_plan(instances: list[PartInstance], stocks: dict, stocks_by_material: dict) -> Plan:
    by_material: dict[str, list[PartInstance]] = defaultdict(list)
    for inst in instances:
        by_material[inst.material].append(inst)
    return Plan(
        instances=tuple(instances),
        stocks=stocks,
        by_material={mat: tuple(parts) for mat, parts in by_material.items()},
        stocks_by_material=stocks_by_material,
    )


def _reduced_inventory(plan: Plan, used: Counter) -> tuple[dict, dict]:
    """Stocks and stocks-by-material with ``used`` sheets per stock removed, so
    the overflow pack never re-opens inventory the front sheets already spent."""
    reduced = {
        sid: stk.model_copy(update={"quantity": stk.quantity - used.get(sid, 0)})
        for sid, stk in plan.stocks.items()
        if stk.quantity - used.get(sid, 0) > 0
    }
    reduced_sbm = {
        mat: [reduced[s.id] for s in stks if s.id in reduced]
        for mat, stks in plan.stocks_by_material.items()
    }
    return reduced, reduced_sbm


def _reindex(sheets: list[Sheet]) -> list[Sheet]:
    """Renumber sheet indices per stock id, preserving order (front before
    overflow), so each stock's sheets are 0,1,2,... and indices are unique."""
    counts: Counter = Counter()
    out: list[Sheet] = []
    for s in sheets:
        out.append(
            Sheet(s.stock_id, counts[s.stock_id], s.length, s.width, s.placements, s.trim_edge)
        )
        counts[s.stock_id] += 1
    return out


class PrototypeFirstStrategy:
    """Pack a prototype copy onto dense front sheets, then the bulk after."""

    def __init__(self, inner: Strategy, prototype_ids: frozenset[str]) -> None:
        self._inner = inner
        self._prototype_ids = prototype_ids
        self.name = inner.name

    def _is_proto(self, inst: PartInstance) -> bool:
        return inst.assembly_id in self._prototype_ids and inst.assembly_index == 0

    def solve(self, plan: Plan, options: Options) -> Solution:
        proto = [i for i in plan.instances if self._is_proto(i)]
        if not proto:
            return self._inner.solve(plan, options)
        bulk = [i for i in plan.instances if not self._is_proto(i)]
        mixed_grain = any(
            packsolver._mixed_grain(plan.stocks_by_material[material], list(instances), options)
            for material, instances in plan.by_material.items()
        )
        if isinstance(self._inner, packsolver.PackSolverStrategy) and not mixed_grain:
            return self._knapsack_solve(plan, proto, options)
        return self._fallback(plan, proto, bulk, options)

    def _knapsack_solve(self, plan: Plan, proto: list[PartInstance], options: Options) -> Solution:
        time_limit = packsolver.resolve_time_limit(options)
        proto_ids = {id(i) for i in proto}
        front_sheets: list[Sheet] = []
        leftover_bulk: list[PartInstance] = []
        front_used: Counter = Counter()

        for material, insts in plan.by_material.items():
            proto_m = [i for i in insts if id(i) in proto_ids]
            bulk_m = [i for i in insts if id(i) not in proto_ids]
            if not proto_m:  # material has no prototype parts -> all to overflow
                leftover_bulk.extend(bulk_m)
                continue
            stocks = plan.stocks_by_material[material]
            stock = max(stocks, key=lambda s: s.length * s.width)
            # Front-sheet count = sheets the prototype set needs on its own.
            proto_sol = self._inner.solve(
                _sub_plan(proto_m, plan.stocks, plan.stocks_by_material), options
            )
            fronts, lo_bulk, lo_proto = packsolver.knapsack_front(
                proto_m, bulk_m, stock, proto_sol.sheets_used, options, time_limit
            )
            if lo_proto or not fronts:
                # Joint pack fell short: keep the proto-only front, spill all bulk.
                fronts, lo_bulk = list(proto_sol.sheets), bulk_m
            front_sheets.extend(fronts)
            for s in fronts:
                front_used[s.stock_id] += 1
            leftover_bulk.extend(lo_bulk)

        overflow, unplaced = self._overflow(plan, leftover_bulk, front_used, options)
        sheets = _reindex(front_sheets + overflow)
        return Solution(strategy=self.name, sheets=tuple(sheets), unplaced=tuple(unplaced))

    def _fallback(
        self, plan: Plan, proto: list[PartInstance], bulk: list[PartInstance], options: Options
    ) -> Solution:
        """Plain two-phase pack for a non-PackingSolver inner (no joint fill)."""
        proto_sol = self._inner.solve(
            _sub_plan(proto, plan.stocks, plan.stocks_by_material), options
        )
        front_used = Counter(s.stock_id for s in proto_sol.sheets)
        overflow, bulk_unplaced = self._overflow(plan, bulk, front_used, options)
        sheets = _reindex(list(proto_sol.sheets) + overflow)
        unplaced = list(proto_sol.unplaced) + bulk_unplaced
        return Solution(strategy=self.name, sheets=tuple(sheets), unplaced=tuple(unplaced))

    def _overflow(
        self, plan: Plan, leftover: list[PartInstance], front_used: Counter, options: Options
    ) -> tuple[list[Sheet], list[PartInstance]]:
        if not leftover:
            return [], []
        reduced_stocks, reduced_sbm = _reduced_inventory(plan, front_used)
        sol = self._inner.solve(_sub_plan(leftover, reduced_stocks, reduced_sbm), options)
        return list(sol.sheets), list(sol.unplaced)
