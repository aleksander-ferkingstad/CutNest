"""Column-generation engine for two-stage guillotine cutting (the yield column).

This is the strong optimizer for the ``(guillotine, yield)`` cell of the
architecture matrix (see ``docs/optimizer-architecture.md``). It replaces the
monolithic CP-SAT model in :mod:`cutnest.pack.orsat`, whose position-based LP
relaxation could not close the gap. Here the formulation is Gilmore-Gomory set
covering:

* one variable per *cutting pattern* (a full two-stage sheet layout);
* a restricted-master LP (ortools GLOP) minimizes the number of sheets subject
  to covering each part type's demand;
* the exponentially many patterns are generated on demand by the nested
  knapsack :func:`cutnest.pack.pricer.price`, driven by the master's duals.

The set-cover LP relaxation is tight (LP-IP gap < 2, ~< 1 in practice), so the
LP value is a strong **lower bound** on sheets; when the integer recovery hits
``ceil(LP)`` the result is provably optimal. The ``cuts`` heuristic seeds the
initial column pool, so the result is always at least as good as ``cuts``.

Scope (prototype): LP bound + integer recovery over the generated columns (no
full branch-and-price). Objective is sheet count; per-sheet cost can re-enter
as the column coefficient later. Geometry is 1 mm via the pricer.
"""

from __future__ import annotations

import logging
import math
import time
from collections import deque

from ortools.linear_solver import pywraplp
from ortools.sat.python import cp_model

from cutnest.expand import PartInstance, Plan
from cutnest.model import Grain, Options, Stock
from cutnest.pack.base import Placement, Sheet, Solution
from cutnest.pack.cut_tree import NonGuillotinableError, build_cut_tree, count_operations
from cutnest.pack.cuts import CutsStrategy
from cutnest.pack.pricer import Pattern, Slot, Strip, orientations, price
from cutnest.pack.types import PartType, bucket_types

logger = logging.getLogger(__name__)

_EPS = 1e-6
_MAX_ITERS = 500  # column-generation backstop


class ColgenStrategy:
    """Two-stage guillotine column-generation packer. See module docstring."""

    name = "colgen"

    def solve(self, plan: Plan, options: Options) -> Solution:
        budget = options.orsat_budget
        warm = CutsStrategy().solve(plan, options)
        if budget <= 0:
            # No solver time: behave like the warm-start (relabeled), so the
            # opt-in contract matches orsat's budget-0 no-op.
            return Solution(strategy=self.name, sheets=warm.sheets, unplaced=warm.unplaced)

        warm_by_stock: dict[str, list[Sheet]] = {}
        for sheet in warm.sheets:
            warm_by_stock.setdefault(sheet.stock_id, []).append(sheet)

        all_sheets: list[Sheet] = []
        all_unplaced: list[PartInstance] = []
        total_lb = 0
        for stock_id, instances in plan.by_stock.items():
            stock = plan.stocks[stock_id]
            sheets, unplaced, lb = _solve_stock(
                stock_id=stock_id,
                stock=stock,
                instances=list(instances),
                options=options,
                warm_sheets=warm_by_stock.get(stock_id, []),
                deadline=time.monotonic() + budget,
            )
            all_sheets.extend(sheets)
            all_unplaced.extend(unplaced)
            total_lb += lb

        # Re-index sheets globally so indices are unique and contiguous.
        reindexed = [
            Sheet(
                stock_id=s.stock_id,
                index=i,
                length=s.length,
                width=s.width,
                placements=s.placements,
                trim_edge=s.trim_edge,
            )
            for i, s in enumerate(all_sheets)
        ]
        return Solution(
            strategy=self.name,
            sheets=tuple(reindexed),
            unplaced=tuple(all_unplaced),
            lower_bound=total_lb,
        )


def _solve_stock(
    *,
    stock_id: str,
    stock: Stock,
    instances: list[PartInstance],
    options: Options,
    warm_sheets: list[Sheet],
    deadline: float,
) -> tuple[list[Sheet], list[PartInstance], int]:
    """Column-generate one stock. Returns (sheets, unplaced, sheet lower bound)."""
    if not instances:
        return [], [], 0

    trim = options.trim_edge
    usable_l = stock.length - 2 * trim
    usable_w = stock.width - 2 * trim
    kerf = options.kerf

    # Parts that can't fit the sheet in any orientation are unplaceable; keep
    # them out of the model and report them unplaced (matches cuts/orsat).
    placeable, unplaceable = _split_placeable(instances, usable_l, usable_w, options, stock.grain)
    if not placeable:
        return [], list(unplaceable), 0

    types, by_index = bucket_types(placeable)

    def make_pattern_value(duals: list[float]) -> tuple[float, Pattern]:
        return price(
            types,
            duals,
            usable_l=usable_l,
            usable_w=usable_w,
            kerf=kerf,
            allow_rotation=options.allow_rotation,
            respect_grain=options.respect_grain,
            stock_grain=stock.grain,
        )

    # Initial column pool: the cuts warm-start layout (feasible by construction)
    # plus a pure single-type pattern per type (LP freedom + guaranteed cover).
    columns: list[Pattern] = []
    seen: set[tuple[tuple[int, int], ...]] = set()
    shape_to_index: dict[tuple[float, float, Grain | None], int] = {
        (t.length, t.width, t.grain): t.index for t in types
    }
    for sheet in warm_sheets:
        _add_column(_sheet_to_pattern(sheet, shape_to_index), columns, seen)
    for t in types:
        duals = [0.0] * len(types)
        duals[t.index] = 1.0
        _, pat = make_pattern_value(duals)
        _add_column(pat, columns, seen)

    demand = [t.demand for t in types]

    # Column-generation loop: solve the restricted master, price a new pattern
    # from the duals, add it if it improves; stop when none improves or budget.
    lp_value = float(len(warm_sheets)) or float(len(placeable))
    for _ in range(_MAX_ITERS):
        lp_value, duals = _solve_master_lp(columns, demand)
        if time.monotonic() >= deadline:
            break
        value, pattern = make_pattern_value(duals)
        if value <= 1.0 + _EPS:  # no column with negative reduced cost (cost = 1 sheet)
            break
        if not _add_column(pattern, columns, seen):
            break  # pricer re-proposed an existing column; stop to avoid looping

    lower_bound = _ceil_eps(lp_value)
    # Cut-ease per column: among min-sheet solutions, integer recovery prefers
    # patterns that are simpler at the saw (fewer fence-setup operations), so a
    # colgen win is also clean to cut. Geometry-only, so reuse one instance.
    placeholder = next(insts[0] for insts in by_index.values() if insts)
    ops = [
        _pattern_operations(col, placeholder, kerf, usable_l, usable_w) for col in columns
    ]
    usage = _solve_master_int(columns, demand, ops, len(placeable), deadline)
    sheets = _decode(usage, columns, types, by_index, stock_id, usable_l, usable_w, trim, kerf)
    return sheets, list(unplaceable), lower_bound


# --- master LP / IP --------------------------------------------------------


def _solve_master_lp(columns: list[Pattern], demand: list[int]) -> tuple[float, list[float]]:
    """Solve the restricted master LP; return (objective, duals per type)."""
    solver = pywraplp.Solver.CreateSolver("GLOP")
    inf = solver.infinity()
    x = [solver.NumVar(0.0, inf, f"x{p}") for p in range(len(columns))]
    counts = [col.counts() for col in columns]
    cons = []
    for t_idx, d in enumerate(demand):
        c = solver.Constraint(float(d), inf)
        for p, col in enumerate(counts):
            a = col.get(t_idx, 0)
            if a:
                c.SetCoefficient(x[p], float(a))
        cons.append(c)
    obj = solver.Objective()
    for var in x:
        obj.SetCoefficient(var, 1.0)  # cost = 1 sheet per pattern use
    obj.SetMinimization()
    solver.Solve()
    duals = [max(0.0, c.dual_value()) for c in cons]
    return obj.Value(), duals


def _solve_master_int(
    columns: list[Pattern],
    demand: list[int],
    ops: list[int],
    max_sheets: int,
    deadline: float,
) -> list[int]:
    """Integer recovery over the generated columns; return uses per column.

    Lexicographic objective: minimize sheet count first, then total cutting
    operations. A single weighted sum encodes the lexicography -- ``big`` is
    larger than any achievable total operation count, so one fewer sheet always
    beats any operations difference (sheet count is never traded for ease).
    """
    model = cp_model.CpModel()
    ub = max(demand) if demand else 1
    x = [model.new_int_var(0, ub, f"x{p}") for p in range(len(columns))]
    counts = [col.counts() for col in columns]
    for t_idx, d in enumerate(demand):
        terms = [counts[p][t_idx] * x[p] for p in range(len(columns)) if counts[p].get(t_idx)]
        if terms:
            model.add(sum(terms) >= d)
    big = (max(ops, default=0) + 1) * (max_sheets + 1)
    model.minimize(sum((big + ops[p]) * x[p] for p in range(len(columns))))
    solver = cp_model.CpSolver()
    remaining = deadline - time.monotonic()
    solver.parameters.max_time_in_seconds = max(1.0, remaining)
    solver.solve(model)
    return [int(solver.value(var)) for var in x]


def _pattern_operations(
    pattern: Pattern,
    placeholder: PartInstance,
    kerf: float,
    usable_l: float,
    usable_w: float,
) -> int:
    """Fence-setup operations a pattern needs at the saw (geometry only).

    Lays out the full pattern (all slots) into a throwaway sheet -- the
    ``placeholder`` instance just satisfies :class:`Placement`; the cut tree
    reads geometry, not the instance -- and counts operations. A two-stage
    pattern always reconstructs, so the guard is defensive.
    """
    placements: list[Placement] = []
    cursor_y = 0.0
    for strip in pattern.strips:
        cursor_x = 0.0
        for slot in strip.slots:
            placements.append(
                Placement(
                    instance=placeholder,
                    x=cursor_x,
                    y=cursor_y,
                    length=slot.along_x,
                    width=slot.along_y,
                    rotated=slot.rotated,
                )
            )
            cursor_x += slot.along_x + kerf
        if strip.slots:
            cursor_y += strip.height + kerf
    sheet = Sheet(
        stock_id="_", index=0, length=usable_l, width=usable_w, placements=tuple(placements)
    )
    try:
        return count_operations(build_cut_tree(sheet), kerf=kerf)
    except NonGuillotinableError:  # pragma: no cover - two-stage is always guillotine
        return 10**6


# --- helpers ---------------------------------------------------------------


def _split_placeable(
    instances: list[PartInstance],
    usable_l: float,
    usable_w: float,
    options: Options,
    stock_grain: Grain | None,
) -> tuple[list[PartInstance], list[PartInstance]]:
    placeable: list[PartInstance] = []
    unplaceable: list[PartInstance] = []
    for inst in instances:
        ptype = PartType(0, inst.length, inst.width, inst.grain, 1)
        ors = orientations(
            ptype,
            allow_rotation=options.allow_rotation,
            respect_grain=options.respect_grain,
            stock_grain=stock_grain,
        )
        if any(ax <= usable_l + _EPS and ay <= usable_w + _EPS for ax, ay, _ in ors):
            placeable.append(inst)
        else:
            unplaceable.append(inst)
    return placeable, unplaceable


def _add_column(
    pattern: Pattern,
    columns: list[Pattern],
    seen: set[tuple[tuple[int, int], ...]],
) -> bool:
    """Append ``pattern`` if its type-count signature is new. Returns added?"""
    key = tuple(sorted(pattern.counts().items()))
    if not key or key in seen:
        return False
    seen.add(key)
    columns.append(pattern)
    return True


def _sheet_to_pattern(
    sheet: Sheet, shape_to_index: dict[tuple[float, float, Grain | None], int]
) -> Pattern:
    """Turn a cuts/heuristic Sheet into a two-stage Pattern column.

    Groups placements into strips by their y (shelf bottom); a strip's height
    is the tallest placement in it. Placements whose shape isn't a known type
    (shouldn't happen for a same-stock warm-start) are skipped.
    """
    by_y: dict[float, list[Placement]] = {}
    for p in sheet.placements:
        by_y.setdefault(round(p.y, 6), []).append(p)
    strips: list[Strip] = []
    for y in sorted(by_y):
        row = sorted(by_y[y], key=lambda p: p.x)
        slots: list[Slot] = []
        for p in row:
            key = (p.instance.length, p.instance.width, p.instance.grain)
            t_idx = shape_to_index.get(key)
            if t_idx is None:
                continue
            slots.append(Slot(t_idx, p.length, p.width, p.rotated))
        if slots:
            height = max(p.width for p in row)
            strips.append(Strip(height=height, slots=tuple(slots)))
    return Pattern(strips=tuple(strips))


def _decode(
    usage: list[int],
    columns: list[Pattern],
    types: list[PartType],
    by_index: dict[int, list[PartInstance]],
    stock_id: str,
    usable_l: float,
    usable_w: float,
    trim: float,
    kerf: float,
) -> list[Sheet]:
    """Materialize the integer column usage into concrete Sheets.

    Each used column becomes one sheet; its pattern slots are filled with real
    instances drawn from the per-type buckets, capped at demand (surplus slots
    -- from an over-producing column -- become offcut). Sheets that would place
    nothing are dropped.
    """
    remaining: dict[int, deque[PartInstance]] = {t.index: deque(by_index[t.index]) for t in types}
    sheets: list[Sheet] = []
    index = 0
    for p, uses in enumerate(usage):
        for _ in range(uses):
            placements = _decode_one(columns[p], remaining, kerf)
            if not placements:
                continue
            sheets.append(
                Sheet(
                    stock_id=stock_id,
                    index=index,
                    length=usable_l,
                    width=usable_w,
                    placements=tuple(placements),
                    trim_edge=trim,
                )
            )
            index += 1
    return sheets


def _decode_one(
    pattern: Pattern, remaining: dict[int, deque[PartInstance]], kerf: float
) -> list[Placement]:
    """Lay out one sheet from a pattern, consuming instances up to demand.

    Advances the x/y cursors by part/strip size plus ``kerf`` so the saw gap
    is reserved between neighbours, exactly as :func:`cutnest.pack.cuts._place`.
    """
    placements: list[Placement] = []
    cursor_y = 0.0
    for strip in pattern.strips:
        cursor_x = 0.0
        placed_in_strip = False
        for slot in strip.slots:
            bucket = remaining.get(slot.type_index)
            if not bucket:
                continue  # surplus slot -> leave as offcut
            inst = bucket.popleft()
            placements.append(
                Placement(
                    instance=inst,
                    x=cursor_x,
                    y=cursor_y,
                    length=slot.along_x,
                    width=slot.along_y,
                    rotated=slot.rotated,
                )
            )
            cursor_x += slot.along_x + kerf
            placed_in_strip = True
        if placed_in_strip:
            cursor_y += strip.height + kerf
    return placements


def _ceil_eps(value: float) -> int:
    """Ceiling with a small tolerance, for the LP -> integer lower bound."""
    return math.ceil(value - _EPS)
