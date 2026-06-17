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
``ceil(LP)`` the result is provably optimal.

The initial column pool is **seeded from every shipped guillotine heuristic**
(``cuts``, ``waste``, the curated ``rect-*`` variants) -- each column keeps its
native geometry (:class:`_PlacedSlot`, absolute coordinates), so n-stage seed
layouts decode back exactly. Two consequences: the integer recovery is never
worse than the best heuristic, and the column-generation loop can still combine
pricer-generated columns to beat all of them (e.g. 96 vs 97 sheets on the
huge-job benchmark).

Scope (prototype): the pricer is two-stage, so the deepest layouts colgen finds
on its own are two-stage; n-stage seeds are used but not generated. LP bound +
integer recovery over the generated columns (no full branch-and-price).
Objective is sheet count; per-sheet cost can re-enter as the column coefficient
later. Geometry is 1 mm via the pricer.
"""

from __future__ import annotations

import logging
import math
import time
from collections import Counter, deque
from dataclasses import dataclass

from ortools.linear_solver import pywraplp
from ortools.sat.python import cp_model

from cutnest.expand import PartInstance, Plan
from cutnest.model import Grain, Options, Stock
from cutnest.pack.base import Placement, Sheet, Solution
from cutnest.pack.cut_tree import NonGuillotinableError, build_cut_tree, count_operations
from cutnest.pack.cuts import CutsStrategy
from cutnest.pack.pricer import Pattern, orientations, price
from cutnest.pack.types import PartType, bucket_types

logger = logging.getLogger(__name__)

_EPS = 1e-6
_MAX_ITERS = 500  # column-generation backstop


@dataclass(frozen=True)
class _PlacedSlot:
    """One part slot in a column, with absolute geometry on the sheet.

    A column is a list of these. Carrying absolute coordinates (rather than
    re-deriving a layout) is what lets a column come from *any* packer -- the
    two-stage pricer or an n-stage rect/waste seed -- and decode back to the
    exact valid layout it had, with no re-flow that could overlap or overflow.
    """

    type_index: int
    x: float
    y: float
    length: float
    width: float
    rotated: bool


# A column = the slots placed on one sheet.
_Column = list[_PlacedSlot]


def _seed_strategies() -> list:
    """Heuristic packers whose layouts seed the master column pool.

    A richer, more diverse initial pool means the integer recovery can already
    combine the best columns any shipped guillotine heuristic found -- so colgen
    is never worse than the best of them -- before the pricer adds new ones.
    Imported here (not via the registry) to avoid a circular import.
    """
    from rectpack import GuillotineBafLas, GuillotineBssfLas  # type: ignore[import-untyped]

    from cutnest.pack.waste import INPUT_ORDERS, RectpackStrategy, WasteStrategy

    return [
        CutsStrategy(),
        WasteStrategy(),
        RectpackStrategy(GuillotineBssfLas, INPUT_ORDERS["native"], "rect-bssf-las-native"),
        RectpackStrategy(GuillotineBssfLas, INPUT_ORDERS["area"], "rect-bssf-las-area"),
        RectpackStrategy(GuillotineBafLas, INPUT_ORDERS["native"], "rect-baf-las-native"),
        RectpackStrategy(GuillotineBafLas, INPUT_ORDERS["area"], "rect-baf-las-area"),
    ]


class ColgenStrategy:
    """Guillotine column-generation packer. See module docstring."""

    name = "colgen"

    def solve(self, plan: Plan, options: Options) -> Solution:
        budget = options.orsat_budget
        seeds = [strat.solve(plan, options) for strat in _seed_strategies()]
        cuts_sol = seeds[0]  # CutsStrategy is first; the budget-0 fallback.
        if budget <= 0:
            # No solver time: behave like the cuts warm-start (relabeled), so
            # the opt-in contract matches orsat's budget-0 no-op.
            return Solution(strategy=self.name, sheets=cuts_sol.sheets, unplaced=cuts_sol.unplaced)

        seed_by_stock: dict[str, list[Sheet]] = {}
        for sol in seeds:
            for sheet in sol.sheets:
                seed_by_stock.setdefault(sheet.stock_id, []).append(sheet)

        all_sheets: list[Sheet] = []
        all_unplaced: list[PartInstance] = []
        # The lower bound is the sum of per-stock bounds, but only valid if
        # every stock's column generation converged (the pricer proved no
        # improving column). A stock cut off by the deadline yields no bound,
        # so the whole certificate is withheld (None) -- never claim optimality
        # we didn't prove.
        bounds: list[int | None] = []
        deadline = time.monotonic() + budget
        for material, instances in plan.by_material.items():
            pool = sorted(plan.stocks_by_material[material], key=lambda s: s.length * s.width)
            remaining = list(instances)
            for stock in pool:
                if not remaining:
                    break
                sheets, remaining, lb = _solve_stock(
                    stock_id=stock.id,
                    stock=stock,
                    instances=remaining,
                    options=options,
                    seed_sheets=seed_by_stock.get(stock.id, []),
                    deadline=deadline,
                )
                all_sheets.extend(sheets)
                bounds.append(lb)
            all_unplaced.extend(remaining)
        total_lb: int | None = (
            sum(b for b in bounds if b is not None)
            if bounds and all(b is not None for b in bounds)
            else None
        )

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
    seed_sheets: list[Sheet],
    deadline: float,
) -> tuple[list[Sheet], list[PartInstance], int | None]:
    """Column-generate one stock.

    Returns ``(sheets, unplaced, lower_bound)``. ``lower_bound`` is ``None`` when
    column generation was cut off by the deadline before converging -- the LP
    value then isn't a proven bound, so no optimality is claimed.
    """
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

    # Initial column pool: every seed packer's layout for this stock (kept in
    # its native geometry, so the integer recovery is never worse than the best
    # heuristic) plus a pure single-type column per type (LP freedom +
    # guaranteed cover).
    columns: list[_Column] = []
    seen: set[tuple[tuple[int, int], ...]] = set()
    counts_cache: list[dict[int, int]] = []
    shape_to_index: dict[tuple[float, float, Grain | None], int] = {
        (t.length, t.width, t.grain): t.index for t in types
    }

    def add(col: _Column) -> bool:
        return _add_column(col, columns, counts_cache, seen)

    for sheet in seed_sheets:
        add(_sheet_to_column(sheet, shape_to_index))
    for t in types:
        duals = [0.0] * len(types)
        duals[t.index] = 1.0
        _, pat = make_pattern_value(duals)
        add(_pattern_to_column(pat, kerf))

    demand = [t.demand for t in types]

    # Column-generation loop: solve the restricted master, price a new pattern
    # from the duals, add it if it improves; stop when none improves or budget.
    # ``converged`` = the pricer proved no improving column exists, which is what
    # makes the LP value a sound lower bound. A deadline/iteration cutoff leaves
    # it False, so no bound is claimed.
    lp_value = float(len(placeable))  # safe upper bound; overwritten on first solve
    converged = False
    for _ in range(_MAX_ITERS):
        lp_value, duals = _solve_master_lp(counts_cache, demand)
        if time.monotonic() >= deadline:
            break
        value, pattern = make_pattern_value(duals)
        if value <= 1.0 + _EPS:  # no column with negative reduced cost (cost = 1 sheet)
            converged = True
            break
        if not add(_pattern_to_column(pattern, kerf)):
            converged = True  # pricer re-proposed an existing column: nothing new
            break

    lower_bound = _ceil_eps(lp_value) if converged else None
    # Cut-ease per column: among min-sheet solutions, integer recovery prefers
    # layouts that are simpler at the saw (fewer fence-setup operations), so a
    # colgen win is also clean to cut. Geometry-only, so reuse one instance.
    placeholder = next(insts[0] for insts in by_index.values() if insts)
    ops = [_column_operations(col, placeholder, kerf, usable_l, usable_w) for col in columns]
    usage = _solve_master_int(counts_cache, demand, ops, len(placeable), deadline)
    sheets = _decode(usage, columns, types, by_index, stock_id, usable_l, usable_w, trim)
    return sheets, list(unplaceable), lower_bound


# --- master LP / IP --------------------------------------------------------


def _solve_master_lp(counts: list[dict[int, int]], demand: list[int]) -> tuple[float, list[float]]:
    """Solve the restricted master LP; return (objective, duals per type)."""
    solver = pywraplp.Solver.CreateSolver("GLOP")
    inf = solver.infinity()
    x = [solver.NumVar(0.0, inf, f"x{p}") for p in range(len(counts))]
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
        obj.SetCoefficient(var, 1.0)  # cost = 1 sheet per column use
    obj.SetMinimization()
    solver.Solve()
    duals = [max(0.0, c.dual_value()) for c in cons]
    return obj.Value(), duals


def _solve_master_int(
    counts: list[dict[int, int]],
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
    x = [model.new_int_var(0, ub, f"x{p}") for p in range(len(counts))]
    for t_idx, d in enumerate(demand):
        terms = [counts[p][t_idx] * x[p] for p in range(len(counts)) if counts[p].get(t_idx)]
        if terms:
            model.add(sum(terms) >= d)
    big = (max(ops, default=0) + 1) * (max_sheets + 1)
    model.minimize(sum((big + ops[p]) * x[p] for p in range(len(counts))))
    solver = cp_model.CpSolver()
    remaining = deadline - time.monotonic()
    solver.parameters.max_time_in_seconds = max(1.0, remaining)
    solver.solve(model)
    return [int(solver.value(var)) for var in x]


def _column_operations(
    col: _Column,
    placeholder: PartInstance,
    kerf: float,
    usable_l: float,
    usable_w: float,
) -> int:
    """Fence-setup operations a column's layout needs at the saw (geometry only).

    The ``placeholder`` instance just satisfies :class:`Placement`; the cut tree
    reads geometry, not the instance. A non-guillotine layout (a free seed)
    can't be reconstructed -- it gets a large ops cost so the integer recovery
    deprioritizes it for ease without crashing.
    """
    placements = [Placement(placeholder, s.x, s.y, s.length, s.width, s.rotated) for s in col]
    sheet = Sheet(
        stock_id="_", index=0, length=usable_l, width=usable_w, placements=tuple(placements)
    )
    try:
        return count_operations(build_cut_tree(sheet), kerf=kerf)
    except NonGuillotinableError:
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


def _counts(col: _Column) -> dict[int, int]:
    """How many of each part type a column cuts (its master coefficients)."""
    return dict(Counter(s.type_index for s in col))


def _add_column(
    col: _Column,
    columns: list[_Column],
    counts_cache: list[dict[int, int]],
    seen: set[tuple[tuple[int, int], ...]],
) -> bool:
    """Append ``col`` if its type-count signature is new. Returns added?

    Dedup is by counts (the master only sees counts); the first column with a
    given signature keeps its geometry. Seeds are added before pricer columns,
    so a feasible heuristic layout wins ties -- which keeps decode geometry valid.
    """
    cnt = _counts(col)
    key = tuple(sorted(cnt.items()))
    if not key or key in seen:
        return False
    seen.add(key)
    columns.append(col)
    counts_cache.append(cnt)
    return True


def _pattern_to_column(pattern: Pattern, kerf: float) -> _Column:
    """Lay out a pricer Pattern into absolute placed slots (two-stage cursor).

    Advances x/y by part/strip size plus ``kerf`` so the saw gap is reserved
    between neighbours, exactly as :func:`cutnest.pack.cuts._place`.
    """
    slots: _Column = []
    cursor_y = 0.0
    for strip in pattern.strips:
        cursor_x = 0.0
        for s in strip.slots:
            slots.append(
                _PlacedSlot(s.type_index, cursor_x, cursor_y, s.along_x, s.along_y, s.rotated)
            )
            cursor_x += s.along_x + kerf
        if strip.slots:
            cursor_y += strip.height + kerf
    return slots


def _sheet_to_column(
    sheet: Sheet, shape_to_index: dict[tuple[float, float, Grain | None], int]
) -> _Column:
    """Extract a seed Sheet's placements as absolute slots, geometry preserved.

    No re-layout: each placement keeps its own (x, y, size, rotation), so an
    n-stage rect/waste seed decodes back to exactly its valid layout. Shapes not
    in the type set (shouldn't happen for a same-stock seed) are skipped.
    """
    slots: _Column = []
    for p in sheet.placements:
        key = (p.instance.length, p.instance.width, p.instance.grain)
        t_idx = shape_to_index.get(key)
        if t_idx is None:
            continue
        slots.append(_PlacedSlot(t_idx, p.x, p.y, p.length, p.width, p.rotated))
    return slots


def _decode(
    usage: list[int],
    columns: list[_Column],
    types: list[PartType],
    by_index: dict[int, list[PartInstance]],
    stock_id: str,
    usable_l: float,
    usable_w: float,
    trim: float,
) -> list[Sheet]:
    """Materialize the integer column usage into concrete Sheets.

    Each used column becomes one sheet; its slots are filled with real instances
    from the per-type buckets, capped at demand (surplus slots -- from an
    over-producing column -- become offcut). Sheets that place nothing are
    dropped. Slot coordinates are absolute, so the decoded layout matches the
    column's original valid geometry exactly.
    """
    remaining: dict[int, deque[PartInstance]] = {t.index: deque(by_index[t.index]) for t in types}
    sheets: list[Sheet] = []
    index = 0
    for p, uses in enumerate(usage):
        for _ in range(uses):
            placements = _decode_one(columns[p], remaining)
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


def _decode_one(col: _Column, remaining: dict[int, deque[PartInstance]]) -> list[Placement]:
    """Emit a sheet's placements from a column, consuming instances up to demand."""
    placements: list[Placement] = []
    for s in col:
        bucket = remaining.get(s.type_index)
        if not bucket:
            continue  # surplus slot -> leave as offcut
        inst = bucket.popleft()
        placements.append(Placement(inst, s.x, s.y, s.length, s.width, s.rotated))
    return placements


def _ceil_eps(value: float) -> int:
    """Ceiling with a small tolerance, for the LP -> integer lower bound."""
    return math.ceil(value - _EPS)
