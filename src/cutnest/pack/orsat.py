"""CP-SAT (OR-tools) shelf packer.

This strategy declares the cut layout as a constraint satisfaction
problem and lets Google's CP-SAT solver search the space. Unlike
:mod:`cutnest.pack.cuts` (a beam search over hand-tuned heuristics)
and :mod:`cutnest.pack.waste` (rectpack's guillotine algorithm), this
solver is *complete* — given enough time it converges to the proven
optimum.

The model is a guillotine-by-construction shelf layout:

* Parts are assigned to (sheet, shelf) slots.
* Shelves stack vertically inside a sheet, separated by ``kerf``.
* Parts on the same shelf share a shelf-height (= max part height on
  the shelf) and are laid out left-to-right with ``kerf`` between
  them. CP-SAT's :meth:`add_no_overlap` enforces the horizontal
  layout via optional intervals.
* Each part has a free :class:`pos_x` and a free orientation
  (``rotated``); the solver picks both.

The model is always warm-started from :class:`cutnest.pack.cuts.CutsStrategy`'s
solution: every variable that has an obvious value in the heuristic
layout is fed to CP-SAT as a *hint*. Hints are non-binding — CP-SAT
uses them to seed the search but is free to ignore or rewrite any of
them. The practical effect is that CP-SAT starts with the heuristic's
solution as its incumbent and spends the time budget trying to
improve. Worst case it ties the warm-start; it can't return a worse
layout. (There is no cold-start mode: starting from nothing is strictly
worse at any finite budget and can fail to find a feasible layout at
all, so it has no production use.)

Because the warm-start bounds the sheet and shelf counts, the model
size is roughly ``parts x sheets x shelves`` boolean variables. Above
:data:`_MAX_MODEL_VARS` per stock the model is skipped and the
warm-start layout is kept — CP-SAT would not return within any
reasonable budget on a model that large.

CP-SAT parallelises its own search in C++ (with the GIL released), so
``num_search_workers`` is set to the core count: the time budget buys
parallel search rather than single-threaded search.

The objective is :math:`\\min \\sum_s use[s]` (minimise sheets used).
The CLI's rank key handles the secondary tiebreaks post-hoc — when
CP-SAT ties cuts on sheets but loses on the tiebreak, the orchestrator
picks cuts.
"""

from __future__ import annotations

import logging
import os
import sys
import threading
import time
from collections import defaultdict
from typing import Any

from ortools.sat.python import cp_model
from tqdm import tqdm

from cutnest.expand import PartInstance, Plan
from cutnest.model import Options, Stock
from cutnest.pack.base import Placement, Sheet, Solution, lock_rotation
from cutnest.pack.cuts import CutsStrategy

logger = logging.getLogger(__name__)

# Integer scale factor: CP-SAT only supports integer variables.
# 1000x = micrometer precision, comfortably below int32 for any
# realistic stock dimension.
_SCALE = 1000

# Skip the CP-SAT model for a stock when its assignment variable count
# (parts x sheets x shelves) would exceed this. Past this size CP-SAT
# can't make meaningful progress within a practical budget, so we keep
# the warm-start layout instead of building a model that never returns.
_MAX_MODEL_VARS = 150_000


class OrsatStrategy:
    """CP-SAT guillotine packer, always warm-started. See module docstring."""

    name = "orsat"

    def solve(self, plan: Plan, options: Options) -> Solution:
        budget = options.orsat_budget
        warm_start_solution = CutsStrategy().solve(plan, options)

        if budget <= 0:
            # No solver time at all — return the warm-start (relabeled).
            # This makes ``--force-strategy orsat`` with budget 0 a
            # well-defined no-op (the cuts layout) rather than an error.
            return Solution(
                strategy=self.name,
                sheets=warm_start_solution.sheets,
                unplaced=warm_start_solution.unplaced,
            )

        warm_by_stock = _group_warm_start_by_stock(warm_start_solution)
        # Show a live per-stock time bar only on a real terminal, so
        # headless / piped / test runs stay silent.
        show_progress = sys.stderr.isatty()

        all_sheets: list[Sheet] = []
        all_unplaced: list[PartInstance] = []
        for stock_id, instances in plan.by_stock.items():
            stock = plan.stocks[stock_id]
            warm_sheets = warm_by_stock.get(stock_id)
            sheets, unplaced = _solve_stock(
                stock_id=stock_id,
                stock=stock,
                parts=list(instances),
                options=options,
                warm_sheets=warm_sheets,
                time_budget=budget,
                show_progress=show_progress,
            )
            all_sheets.extend(sheets)
            all_unplaced.extend(unplaced)

        return Solution(
            strategy=self.name,
            sheets=tuple(all_sheets),
            unplaced=tuple(all_unplaced),
        )


def _group_warm_start_by_stock(
    warm: Solution | None,
) -> dict[str, list[Sheet]]:
    """Bucket warm-start sheets by stock id, in stable index order."""
    out: dict[str, list[Sheet]] = defaultdict(list)
    if warm is None:
        return out
    for sheet in warm.sheets:
        out[sheet.stock_id].append(sheet)
    for sheets in out.values():
        sheets.sort(key=lambda s: s.index)
    return out


class _ProgressCallback(cp_model.CpSolverSolutionCallback):
    """Update a tqdm bar's postfix with the best sheet count found so far.

    CP-SAT calls this sequentially on each improving incumbent, so the
    user sees the objective (sheets used) drop in real time during a
    long solve. Rendering is left to the ticker thread (``refresh=False``)
    so the two writers don't fight over the terminal.
    """

    def __init__(self, bar: tqdm) -> None:
        super().__init__()
        self._bar = bar

    def on_solution_callback(self) -> None:
        self._bar.set_postfix_str(f"best={int(self.ObjectiveValue())} sheets", refresh=False)


def _run_solver(
    solver: cp_model.CpSolver,
    model: cp_model.CpModel,
    *,
    stock_id: str,
    time_budget: float,
    show_progress: bool,
) -> cp_model.CpSolverStatus:
    """Run ``solver.solve(model)``, optionally with a live time bar.

    The bar fills against the wall-clock budget (ticked by a daemon
    thread, since ``solver.solve`` blocks in C++) while a solution
    callback reports the best sheet count found so far. Returns the
    CP-SAT status int.
    """
    if not show_progress:
        return solver.solve(model)

    bar = tqdm(
        total=round(time_budget, 1),
        desc=f"orsat {stock_id}",
        unit="s",
        bar_format="{l_bar}{bar}| {n:.0f}/{total:.0f}s {postfix}",
        leave=False,
    )
    stop = threading.Event()

    def _tick() -> None:
        start = time.monotonic()
        while not stop.wait(0.25):
            bar.n = min(bar.total, round(time.monotonic() - start, 1))
            bar.refresh()

    ticker = threading.Thread(target=_tick, daemon=True)
    ticker.start()
    try:
        status = solver.solve(model, _ProgressCallback(bar))
    finally:
        stop.set()
        ticker.join(timeout=1.0)
        bar.n = bar.total
        bar.refresh()
        bar.close()
    return status


def _solve_stock(
    *,
    stock_id: str,
    stock: Stock,
    parts: list[PartInstance],
    options: Options,
    warm_sheets: list[Sheet] | None,
    time_budget: float,
    show_progress: bool = False,
) -> tuple[list[Sheet], list[PartInstance]]:
    """Build and solve a CP-SAT model for one stock's parts."""
    if not parts:
        return [], []

    # Always warm-started: an empty warm-start means cuts could place
    # nothing for this stock (parts too big), so CP-SAT can't either.
    if not warm_sheets:
        return [], list(parts)

    n = len(parts)
    kerf = _to_int(options.kerf)
    trim = options.trim_edge
    usable_l = _to_int(stock.length - 2 * trim)
    usable_w = _to_int(stock.width - 2 * trim)

    # Bound sheet count (M) and shelf count (H) from the warm-start so
    # the model stays manageable: one more sheet and one more shelf
    # than cuts used gives CP-SAT room to improve without exploding.
    warm_sheet_count = len(warm_sheets)
    warm_max_shelves = max((_count_shelves(s) for s in warm_sheets), default=1)
    m_max = min(stock.quantity, warm_sheet_count + 1)
    h_max = max(warm_max_shelves + 1, 2)

    # Size guard: skip the model when it would be too large to solve in
    # any practical budget; keep the warm-start layout instead.
    model_vars = n * m_max * h_max
    if model_vars > _MAX_MODEL_VARS:
        logger.warning(
            "orsat: model for stock %r too large (%d assignment vars > %d); "
            "keeping cuts layout for this stock",
            stock_id,
            model_vars,
            _MAX_MODEL_VARS,
        )
        return list(warm_sheets), []

    model = cp_model.CpModel()

    # Per-part orientation. Grain locks and disabled rotation collapse
    # this to a constant.
    rotated: list[Any] = []
    for inst in parts:
        var = model.new_bool_var(f"rot_{_pid(inst)}")
        lock = lock_rotation(inst, stock.grain) if options.respect_grain else None
        if lock is True:
            model.add(var == 1)
        elif lock is False or not options.allow_rotation:
            model.add(var == 0)
        rotated.append(var)

    # part_l[i] / part_h[i] as linear expressions of rotated[i].
    # part_l = L0 + (L1 - L0) * rotated
    # part_h = L1 + (L0 - L1) * rotated
    part_l: list[Any] = []
    part_h: list[Any] = []
    for i, inst in enumerate(parts):
        l0 = _to_int(inst.length)
        l1 = _to_int(inst.width)
        part_l.append(l0 + (l1 - l0) * rotated[i])
        part_h.append(l1 + (l0 - l1) * rotated[i])

    # Per-part x position on the assigned sheet/shelf.
    pos_x = [model.new_int_var(0, usable_l, f"x_{i}") for i in range(n)]
    for i in range(n):
        model.add(pos_x[i] + part_l[i] <= usable_l)

    # Assignment: assign[i][s][h] = 1 iff part i sits on shelf h of sheet s.
    assign: list[list[list[Any]]] = [
        [[model.new_bool_var(f"a_{i}_{s}_{h}") for h in range(h_max)] for s in range(m_max)]
        for i in range(n)
    ]
    # Each part placed exactly once across all (sheet, shelf) slots.
    for i in range(n):
        model.add_exactly_one(assign[i][s][h] for s in range(m_max) for h in range(h_max))

    # Per-sheet, per-shelf: height and "is this shelf active".
    shelf_height = [
        [model.new_int_var(0, usable_w, f"sh_{s}_{h}") for h in range(h_max)] for s in range(m_max)
    ]
    shelf_active = [[model.new_bool_var(f"sa_{s}_{h}") for h in range(h_max)] for s in range(m_max)]
    use = [model.new_bool_var(f"use_{s}") for s in range(m_max)]

    # Shelf active iff at least one part assigned.
    for s in range(m_max):
        for h in range(h_max):
            for i in range(n):
                model.add(assign[i][s][h] <= shelf_active[s][h])
            # If active, sum of assignments >= 1.
            model.add(sum(assign[i][s][h] for i in range(n)) >= shelf_active[s][h])

    # Shelf height ≥ part height for every assigned part.
    for i in range(n):
        for s in range(m_max):
            for h in range(h_max):
                model.add(shelf_height[s][h] >= part_h[i]).only_enforce_if(assign[i][s][h])

    # Shelf height = 0 when not active (forces unused shelves to zero
    # so the width-capacity constraint is tight).
    for s in range(m_max):
        for h in range(h_max):
            model.add(shelf_height[s][h] <= usable_w * shelf_active[s][h])

    # Sheet width capacity: sum(shelf_h) + kerf * active_count <= W + kerf.
    # Conservative kerf accounting (matches cuts): kerf is reserved
    # between every pair of consecutive shelves.
    for s in range(m_max):
        model.add(
            sum(shelf_height[s][h] for h in range(h_max))
            + kerf * sum(shelf_active[s][h] for h in range(h_max))
            <= usable_w + kerf
        )

    # X-axis no-overlap on each (sheet, shelf) via optional intervals.
    # Size includes trailing kerf so neighbours are forced apart by it.
    for s in range(m_max):
        for h in range(h_max):
            intervals = []
            for i in range(n):
                end_var = model.new_int_var(0, usable_l + kerf, f"e_{i}_{s}_{h}")
                model.add(end_var == pos_x[i] + part_l[i] + kerf)
                intervals.append(
                    model.new_optional_interval_var(
                        pos_x[i],
                        part_l[i] + kerf,
                        end_var,
                        assign[i][s][h],
                        f"iv_{i}_{s}_{h}",
                    )
                )
            model.add_no_overlap(intervals)

    # Sheet usage: use[s] = OR(shelf_active[s][h] for h).
    for s in range(m_max):
        for h in range(h_max):
            model.add(shelf_active[s][h] <= use[s])
        model.add(use[s] <= sum(shelf_active[s][h] for h in range(h_max)))

    # Symmetry break: shelves filled in index order.
    for s in range(m_max):
        for h in range(h_max - 1):
            model.add(shelf_active[s][h] >= shelf_active[s][h + 1])
    # Symmetry break: sheets filled in index order.
    for s in range(m_max - 1):
        model.add(use[s] >= use[s + 1])

    # Objective: minimise sheets used.
    model.minimize(sum(use))

    # Warm-start hints from the cuts solution.
    if warm_sheets is not None:
        _add_warm_start_hints(
            model=model,
            parts=parts,
            warm_sheets=warm_sheets,
            assign=assign,
            shelf_height=shelf_height,
            shelf_active=shelf_active,
            use=use,
            pos_x=pos_x,
            rotated=rotated,
            m_max=m_max,
            h_max=h_max,
        )

    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = time_budget
    # CP-SAT parallelises its own portfolio search in C++ (GIL released),
    # so the time budget buys multi-core search rather than single-thread.
    solver.parameters.num_search_workers = os.cpu_count() or 1
    status = _run_solver(
        solver, model, stock_id=stock_id, time_budget=time_budget, show_progress=show_progress
    )

    if status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return _extract_solution(
            stock_id=stock_id,
            parts=parts,
            assign=assign,
            shelf_height=shelf_height,
            shelf_active=shelf_active,
            use=use,
            pos_x=pos_x,
            rotated=rotated,
            usable_l=usable_l,
            usable_w=usable_w,
            trim=trim,
            kerf=kerf,
            m_max=m_max,
            h_max=h_max,
            solver=solver,
        )

    # No feasible solution in time. Fall back to warm-start if we have
    # one; otherwise everything is unplaced.
    logger.warning(
        "orsat: no feasible solution within %.1fs for stock %r; falling back to %s",
        time_budget,
        stock_id,
        "warm-start" if warm_sheets is not None else "empty solution",
    )
    if warm_sheets is not None:
        return list(warm_sheets), []
    return [], list(parts)


def _add_warm_start_hints(
    *,
    model: cp_model.CpModel,
    parts: list[PartInstance],
    warm_sheets: list[Sheet],
    assign: list[list[list[Any]]],
    shelf_height: list[list[Any]],
    shelf_active: list[list[Any]],
    use: list[Any],
    pos_x: list[Any],
    rotated: list[Any],
    m_max: int,
    h_max: int,
) -> None:
    """Hint every variable that has an obvious value in the warm-start.

    Hints are suggestions, not constraints: CP-SAT seeds its search
    from them but is free to discard any subset. Even an inconsistent
    or partially-infeasible hint set is safe — CP-SAT uses what it can.
    """
    # Map placement.instance back to its index in the parts list.
    inst_to_idx = {id(p): i for i, p in enumerate(parts)}

    for s, sheet in enumerate(warm_sheets):
        if s >= m_max:
            break
        if not sheet.placements:
            continue
        model.add_hint(use[s], 1)

        # Group placements on this sheet by y (shelf bottom edge).
        # Cuts aligns all parts on a shelf to the same y, so identical
        # y values mean same shelf. Sort by y to assign shelf indices
        # 0, 1, 2, ... from bottom up.
        by_y: dict[float, list[Placement]] = defaultdict(list)
        for p in sheet.placements:
            by_y[round(p.y, 6)].append(p)
        for h, y in enumerate(sorted(by_y)):
            if h >= h_max:
                break
            shelf_placements = by_y[y]
            shelf_h_value = _to_int(max(p.width for p in shelf_placements))
            model.add_hint(shelf_active[s][h], 1)
            model.add_hint(shelf_height[s][h], shelf_h_value)
            for p in shelf_placements:
                i = inst_to_idx.get(id(p.instance))
                if i is None:
                    continue
                model.add_hint(assign[i][s][h], 1)
                model.add_hint(pos_x[i], _to_int(p.x))
                model.add_hint(rotated[i], 1 if p.rotated else 0)


def _extract_solution(
    *,
    stock_id: str,
    parts: list[PartInstance],
    assign: list[list[list[Any]]],
    shelf_height: list[list[Any]],
    shelf_active: list[list[Any]],
    use: list[Any],
    pos_x: list[Any],
    rotated: list[Any],
    usable_l: int,
    usable_w: int,
    trim: float,
    kerf: int,
    m_max: int,
    h_max: int,
    solver: cp_model.CpSolver,
) -> tuple[list[Sheet], list[PartInstance]]:
    """Decode the solver's variable values into Sheet/Placement objects."""
    n = len(parts)
    sheets: list[Sheet] = []
    placed_ids: set[int] = set()

    used_index = 0
    for s in range(m_max):
        if not solver.value(use[s]):
            continue
        # Gather placements for this sheet, indexed by shelf for y-stacking.
        shelves_h: list[int] = [int(solver.value(shelf_height[s][h])) for h in range(h_max)]
        cursor_y = 0
        sheet_placements: list[Placement] = []
        for h in range(h_max):
            if not solver.value(shelf_active[s][h]):
                continue
            shelf_h_value = shelves_h[h]
            for i in range(n):
                if solver.value(assign[i][s][h]):
                    inst = parts[i]
                    rot = bool(solver.value(rotated[i]))
                    placed_l = _from_int(_to_int(inst.width) if rot else _to_int(inst.length))
                    placed_w = _from_int(_to_int(inst.length) if rot else _to_int(inst.width))
                    sheet_placements.append(
                        Placement(
                            instance=inst,
                            x=_from_int(int(solver.value(pos_x[i]))),
                            y=_from_int(cursor_y),
                            length=placed_l,
                            width=placed_w,
                            rotated=rot,
                        )
                    )
                    placed_ids.add(id(inst))
            cursor_y += shelf_h_value + kerf
        sheets.append(
            Sheet(
                stock_id=stock_id,
                index=used_index,
                length=_from_int(usable_l),
                width=_from_int(usable_w),
                placements=tuple(sheet_placements),
                trim_edge=trim,
            )
        )
        used_index += 1

    unplaced = [p for p in parts if id(p) not in placed_ids]
    return sheets, unplaced


def _count_shelves(sheet: Sheet) -> int:
    """How many distinct shelf y-values are present in a cuts-style sheet."""
    return len({round(p.y, 6) for p in sheet.placements}) or 1


def _to_int(value: float) -> int:
    """Scale a float dimension to the solver's integer space."""
    return round(value * _SCALE)


def _from_int(value: int) -> float:
    """Inverse of :func:`_to_int`."""
    return value / _SCALE


def _pid(inst: PartInstance) -> str:
    """Stable label for a part instance (for variable names only)."""
    return f"{inst.assembly_id}_{inst.assembly_index}_{inst.part_name}"
