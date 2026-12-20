"""Prototype-first packing.

The default guillotine path compares dense prototype fronts against packing
each material together and moving the prototype sheets to the front. With
``fill_gaps=False`` or a different engine, the front sheets hold prototypes only.
"""

from __future__ import annotations

import logging
import subprocess
from collections import Counter, defaultdict, deque
from dataclasses import replace
from itertools import combinations

from cutnest.expand import PartInstance, Plan
from cutnest.model import Options, Project, Stock
from cutnest.pack import packsolver
from cutnest.pack.base import Sheet, Solution, Strategy
from cutnest.pack.cut_metrics import estimate_manual_cut_metrics
from cutnest.pack.validate import validate_solution

logger = logging.getLogger(__name__)

_REFERENCE_PROTOTYPE_PROFIT = 10**12


def with_all_prototypes(project: Project) -> Project:
    """A copy of ``project`` with every assembly marked ``prototype``."""
    return project.model_copy(
        update={
            "assembly": {
                aid: asm.model_copy(update={"prototype": True})
                for aid, asm in project.assembly.items()
            }
        }
    )


def _sub_plan(
    instances: list[PartInstance],
    stocks: dict,
    stocks_by_material: dict,
    additional_stock_ids: frozenset[str],
) -> Plan:
    by_material: dict[str, list[PartInstance]] = defaultdict(list)
    for inst in instances:
        by_material[inst.material].append(inst)
    return Plan(
        instances=tuple(instances),
        stocks=stocks,
        by_material={mat: tuple(parts) for mat, parts in by_material.items()},
        stocks_by_material=stocks_by_material,
        additional_stock_ids=additional_stock_ids,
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


def _area_lower_bound(instances: list[PartInstance], stock: Stock, trim: float) -> int:
    """Bound overflow sheets using the solver's rounded integer dimensions."""
    if not instances:
        return 0
    usable_l = packsolver._to_i_down(stock.length - 2 * trim)
    usable_w = packsolver._to_i_down(stock.width - 2 * trim)
    usable_area = usable_l * usable_w
    area = sum(packsolver._to_i_up(i.length) * packsolver._to_i_up(i.width) for i in instances)
    return (area + usable_area - 1) // usable_area


def _choose_front(counts: list[Counter], demand: Counter, original: set[int]) -> set[int]:
    """Try smaller sheet sets, with a fixed budget of sheet visits per material."""
    eligible = [i for i, count in enumerate(counts) if count]
    # Try the densest sheets first. A stable order makes ties reproducible.
    eligible.sort(key=lambda i: counts[i].total(), reverse=True)
    budget = 4096
    needed = demand.total()
    for size in range(1, len(original)):
        if size * counts[eligible[0]].total() < needed:
            continue
        for group in combinations(eligible, size):
            budget -= size
            if budget < 0:
                return original
            have: Counter = Counter()
            for i in group:
                have.update(counts[i])
            if have >= demand:
                return set(group)
    return original


def _front_load(
    sheets: tuple[Sheet, ...], prototypes: list[PartInstance]
) -> tuple[list[Sheet], list[Sheet]]:
    """Collect a complete prototype on few sheets without moving any cuts.

    Start with the actual prototype locations. Search smaller covers in order
    of size, bounding work on large jobs. Identical blanks are interchangeable,
    but keep each original instance (including its assembly and copy) exactly once.
    """

    def key(part: PartInstance) -> tuple:
        return part.material, part.length, part.width, part.grain, part.banding

    ids = {id(part) for part in prototypes}
    demand = Counter(map(key, prototypes))
    counts = [Counter(key(p.instance) for p in sheet.placements) & demand for sheet in sheets]
    front = {
        i for i, sheet in enumerate(sheets) if any(id(p.instance) in ids for p in sheet.placements)
    }
    chosen = _choose_front(counts, demand, front)
    if chosen == front:
        return (
            [s for i, s in enumerate(sheets) if i in front],
            [s for i, s in enumerate(sheets) if i not in front],
        )

    # Swap only prototypes outside the chosen cover with matching bulk inside it.
    outside: dict[tuple, deque[PartInstance]] = defaultdict(deque)
    for i, sheet in enumerate(sheets):
        if i not in chosen:
            for p in sheet.placements:
                if id(p.instance) in ids:
                    outside[key(p.instance)].append(p.instance)
    swaps: dict[int, PartInstance] = {}
    for i, sheet in enumerate(sheets):
        if i in chosen:
            for p in sheet.placements:
                matches = outside.get(key(p.instance))
                if matches and id(p.instance) not in ids:
                    proto = matches.popleft()
                    swaps[id(p.instance)] = proto
                    swaps[id(proto)] = p.instance

    fronts: list[Sheet] = []
    rest: list[Sheet] = []
    for i, sheet in enumerate(sheets):
        placements = tuple(
            replace(p, instance=swaps[id(p.instance)]) if id(p.instance) in swaps else p
            for p in sheet.placements
        )
        (fronts if i in chosen else rest).append(replace(sheet, placements=placements))
    return fronts, rest


class PrototypeFirstStrategy:
    """Bring one copy of each selected assembly to the front of the plan."""

    def __init__(
        self, inner: Strategy, prototype_ids: frozenset[str], *, fill_gaps: bool = True
    ) -> None:
        self._inner = inner
        self._prototype_ids = prototype_ids
        self._fill_gaps = fill_gaps
        self.name = inner.name

    def available(self) -> bool:
        return self._inner.available()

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
        if (
            self._fill_gaps
            and isinstance(self._inner, packsolver.PackSolverStrategy)
            and not mixed_grain
        ):
            solution = self._knapsack_solve(plan, proto, options)
        else:
            solution = self._fallback(plan, proto, bulk, options)
        violations = validate_solution(solution, plan, options)
        if violations:
            logger.warning("prototype layout rejected: %s", violations[0])
            return Solution(strategy=self.name, sheets=(), unplaced=plan.instances)
        return solution

    def _knapsack_solve(self, plan: Plan, proto: list[PartInstance], options: Options) -> Solution:
        time_limit = packsolver.resolve_time_limit(options)
        proto_ids = {id(i) for i in proto}
        front_sheets: list[Sheet] = []
        overflow_sheets: list[Sheet] = []
        leftover_bulk: list[PartInstance] = []
        unplaced_proto: list[PartInstance] = []
        unplaced_bulk: list[PartInstance] = []
        front_used: Counter = Counter()

        def rank(
            fronts: list[Sheet], overflow: list[Sheet], unplaced: list[PartInstance]
        ) -> tuple[int, float, int, int, float, int, int]:
            sheets = fronts + overflow
            if options.objective == "cost":
                cost = Solution(self.name, tuple(sheets), ()).total_cost(plan.stocks)
                if cost is None and sheets:
                    raise ValueError("cost objective requires priced stock")
                primary = cost if cost is not None else 0.0
            else:
                primary = float(sum(not plan.stocks[s.stock_id].is_offcut for s in sheets))
            if options.prefer_fewer_cuts:
                work = estimate_manual_cut_metrics(
                    [*front_sheets, *overflow_sheets, *sheets], kerf=options.kerf
                )
                return (
                    len(unplaced),
                    primary,
                    len(sheets),
                    len(fronts),
                    sum(sheet.total_area for sheet in sheets),
                    work.job_settings,
                    work.cuts,
                )
            return (len(unplaced), primary, len(sheets), len(fronts), 0.0, 0, 0)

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
                _sub_plan(proto_m, plan.stocks, plan.stocks_by_material, plan.additional_stock_ids),
                options,
            )
            if not bulk_m or proto_sol.unplaced:
                fronts, lo_bulk = list(proto_sol.sheets), bulk_m
                unplaced_proto.extend(proto_sol.unplaced)
            else:
                fills: list[tuple[list[Sheet], list[PartInstance]]] = []
                floors = (0,)
                if packsolver._prototype_profit(bulk_m) < _REFERENCE_PROTOTYPE_PROFIT:
                    floors += (_REFERENCE_PROTOTYPE_PROFIT,)
                candidate_plan = _sub_plan(
                    list(insts), plan.stocks, plan.stocks_by_material, plan.additional_stock_ids
                )
                # The joint fill uses just one stock type. A whole-material
                # pack can still use a mix of available sizes.
                for floor in floors if proto_sol.sheets_used <= stock.quantity else ():
                    try:
                        candidate, remaining, lo_proto = packsolver.knapsack_front(
                            proto_m,
                            bulk_m,
                            stock,
                            proto_sol.sheets_used,
                            options,
                            time_limit,
                            profit_floor=floor,
                        )
                    except (subprocess.SubprocessError, OSError, ValueError, KeyError) as e:
                        logger.warning(
                            "prototype fill trial failed for %s (profit floor %d): %s",
                            material,
                            floor,
                            e,
                        )
                        continue
                    if lo_proto or not candidate or (candidate, remaining) in fills:
                        continue
                    candidate_solution = Solution(self.name, tuple(candidate), tuple(remaining))
                    violations = validate_solution(candidate_solution, candidate_plan, options)
                    if violations:
                        logger.warning("prototype fill rejected: %s", violations[0])
                        continue
                    fills.append((candidate, remaining))
                candidates: list[tuple[list[Sheet], list[Sheet], list[PartInstance]]] = []
                for candidate_fronts, remaining in [*fills, (list(proto_sol.sheets), bulk_m)]:
                    if len(stocks) == 1 and candidates:
                        best = min(candidates, key=lambda choice: rank(*choice))
                        minimum = len(candidate_fronts) + _area_lower_bound(
                            remaining, stock, options.trim_edge
                        )
                        best_count = len(best[0]) + len(best[1])
                        if not best[2] and (
                            minimum > best_count
                            or (minimum == best_count and not options.prefer_fewer_cuts)
                        ):
                            continue
                    used = Counter(s.stock_id for s in candidate_fronts)
                    overflow, unplaced = self._overflow(plan, remaining, used, options)
                    candidates.append((candidate_fronts, overflow, unplaced))

                # A dense front can strand bulk on an extra sheet. Compare a
                # normal pack unless both sheet counts are already optimal.
                best = min(candidates, key=lambda choice: rank(*choice))
                if (
                    best[2]
                    or len(stocks) > 1
                    or options.prefer_fewer_cuts
                    or len(best[0]) + len(best[1])
                    > _area_lower_bound(list(insts), stock, options.trim_edge)
                    or len(best[0]) > _area_lower_bound(proto_m, stock, options.trim_edge)
                ):
                    whole = self._inner.solve(candidate_plan, options)
                    if not whole.unplaced and not validate_solution(whole, candidate_plan, options):
                        first, rest = _front_load(whole.sheets, proto_m)
                        if rank(first, rest, []) < rank(*best):
                            best = first, rest, []
                fronts, selected_overflow, selected_unplaced = best
                overflow_sheets.extend(selected_overflow)
                unplaced_bulk.extend(selected_unplaced)
                lo_bulk = []
            front_sheets.extend(fronts)
            for s in fronts:
                front_used[s.stock_id] += 1
            leftover_bulk.extend(lo_bulk)

        overflow, unplaced = self._overflow(plan, leftover_bulk, front_used, options)
        overflow_sheets.extend(overflow)
        unplaced_bulk.extend(unplaced)
        sheets = _reindex(front_sheets + overflow_sheets)
        return Solution(
            strategy=self.name, sheets=tuple(sheets), unplaced=tuple(unplaced_proto + unplaced_bulk)
        )

    def _fallback(
        self, plan: Plan, proto: list[PartInstance], bulk: list[PartInstance], options: Options
    ) -> Solution:
        """Plain two-phase pack: prototype-only front sheets, then the bulk."""
        proto_sol = self._inner.solve(
            _sub_plan(proto, plan.stocks, plan.stocks_by_material, plan.additional_stock_ids),
            options,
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
        sol = self._inner.solve(
            _sub_plan(leftover, reduced_stocks, reduced_sbm, plan.additional_stock_ids), options
        )
        return list(sol.sheets), list(sol.unplaced)
