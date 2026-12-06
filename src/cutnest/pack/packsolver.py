"""PackingSolver-backed packing strategies.

:class:`PackSolverStrategy` wraps ``packingsolver_rectangleguillotine`` for
``cut_method="guillotine"``; :class:`PackSolverFreeStrategy` wraps
``packingsolver_rectangle`` for ``cut_method="free"``. Both self-validate and
degrade to all-unplaced on failure. See docs/optimizer-architecture.md.
"""

from __future__ import annotations

import csv
import logging
import os
import subprocess
import sys
import tempfile
from collections import defaultdict, deque
from collections.abc import Callable
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from importlib.resources import files
from pathlib import Path

from cutnest.expand import PartInstance, Plan
from cutnest.model import Options, Stock
from cutnest.pack.base import Placement, Sheet, Solution, lock_rotation
from cutnest.pack.validate import validate_solution

logger = logging.getLogger(__name__)

# Names of the upstream binaries we wrap: the two-stage guillotine solver
# (track/table saw, cut_method="guillotine") and the rectangle solver (free,
# non-guillotine nesting for CNC / water jet / laser, cut_method="free").
BINARY_NAME = "packingsolver_rectangleguillotine"
FREE_BINARY_NAME = "packingsolver_rectangle"

# Integer DP grid the binary runs on (it is integer-length only). 0.1 mm
# resolution: integer-mm parts and a fractional kerf like 2.2 mm map exactly.
_SCALE = 10
# Default stage count. 3-stage is the fair headline (it reaches the deepest
# layouts CutNest's pool wants); the binary also accepts more.
_DEFAULT_STAGES = 3
# Initial per-material budget when ``[options].deep_budget`` is automatic.
# A free-cut material group that places nothing retries once with the larger cap.
_DEFAULT_TIME_S = 1.0
# Hard cap on the anytime budget. Users who explicitly set a larger
# ``deep_budget`` (or pass ``--time-budget``) get clamped to this so a
# misconfigured project can't wedge the CLI for minutes per material.
_MAX_TIME_S = 10.0
# Profit assigned to a prototype part in the knapsack front-sheet pack: large
# enough that PackingSolver always keeps every prototype part (their combined
# profit dwarfs any area-profit bulk could earn in the space they take), so a
# full prototype set is guaranteed on the front sheets. Bulk parts earn their
# area, so the solver fills the remaining space with as much bulk as fits.
_HIGH_PROFIT = 10**12

_ITEMS_CSV = "items.csv"
_BINS_CSV = "bins.csv"
_CERT_CSV = "cert.csv"


def user_bin_dir() -> Path:
    """Venv-independent install dir for PackingSolver binaries.

    macOS/Linux: ``$XDG_DATA_HOME/cutnest/bin`` (default ``~/.local/share/cutnest/bin``).
    Windows: ``%LOCALAPPDATA%/cutnest/bin``.
    """
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "cutnest" / "bin"
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg) if xdg else Path.home() / ".local" / "share"
    return base / "cutnest" / "bin"


def _binary(name: str = BINARY_NAME) -> str | None:
    """Resolve a PackingSolver binary by name, or ``None`` if unavailable.

    Search order: ``$CUTNEST_PACKINGSOLVER_BIN`` directory, user data dir, ``cutnest/_bin/``.
    """
    env = os.environ.get("CUTNEST_PACKINGSOLVER_BIN")
    if env:
        p = Path(env)
        if p.is_dir():
            cand = p / name  # env points at the directory holding the binaries
        elif p.name == name:
            cand = p  # env points directly at this binary
        else:
            cand = p.parent / name  # env points at a sibling binary
        if cand.is_file():
            return str(cand)
    user = user_bin_dir() / name
    if user.is_file():
        return str(user)
    try:
        bundled = files("cutnest") / "_bin" / name
        if bundled.is_file():
            return str(bundled)
    except (ModuleNotFoundError, FileNotFoundError):  # pragma: no cover
        pass
    return None


def available() -> bool:
    """True iff the guillotine PackingSolver binary can be located."""
    return _binary() is not None


def available_free() -> bool:
    """True iff the free (rectangle) PackingSolver binary can be located."""
    return _binary(FREE_BINARY_NAME) is not None


def resolve_time_limit(options: Options) -> float:
    """Per-solve time budget: ``deep_budget`` when set, else the snappy default,
    clamped to the hard cap so a misconfigured project can't wedge the CLI."""
    budget = options.deep_budget if options.deep_budget > 0 else _DEFAULT_TIME_S
    return min(budget, _MAX_TIME_S)


def _to_i_up(value: float) -> int:
    return int((Decimal(str(value)) * _SCALE).to_integral_value(rounding=ROUND_CEILING))


def _to_i_down(value: float) -> int:
    return int((Decimal(str(value)) * _SCALE).to_integral_value(rounding=ROUND_FLOOR))


def _gap(options: Options) -> float:
    """Total separation reserved between parts: the saw/tool kerf plus any extra
    part-to-part clearance (CNC tabs, tool radius)."""
    return options.kerf + options.part_spacing


def _gap_i(options: Options) -> int:
    gap = Decimal(str(options.kerf)) + Decimal(str(options.part_spacing))
    return int((gap * _SCALE).to_integral_value(rounding=ROUND_CEILING))


def _to_cost(cost: float) -> int:
    """Scale a per-sheet cost to an integer for PackingSolver's bin COST column.

    Only the ratio between bin costs matters to the objective, so a fixed x100
    scale keeps cents precise without floats in the CSV."""
    return round(cost * 100)


# Uniform fresh-sheet weight for sheet-count optimization with mixed sizes or
# offcuts. Offcuts have a smaller weight so existing scrap is preferred.
_FRESH_SHEET_COST = 1000


def _use_variable_bins(stocks: list[Stock], options: Options) -> bool:
    """Use variable-sized packing for priced, reclaimed, or differently sized stock."""
    return (
        options.objective == "cost"
        or any(stock.is_offcut for stock in stocks)
        or len({(stock.length, stock.width) for stock in stocks}) > 1
    )


def _bin_cost(stk, options: Options) -> int:
    """Per-bin optimization weight (PackingSolver requires it ``> 0``). Offcuts
    get the cheapest weight (1) so they're consumed before any fresh bin; fresh
    bins carry their scaled price in cost mode, else a uniform weight so the
    objective reduces to fewest fresh sheets. This weight is independent of the
    real ``$`` cost the report sums (offcuts there are genuinely free)."""
    if stk.is_offcut:
        return 1
    if options.objective == "cost":
        return max(2, _to_cost(stk.cost or 0.0))
    return _FRESH_SHEET_COST


def _grain_lock_fn(options: Options, stocks) -> Callable[[PartInstance], bool | None]:
    """Return a per-instance grain lock function: ``lock_rotation``'s result
    using the material's first stock grain (``None`` for ungrained parts)."""
    stock_grain = stocks[0].grain if stocks else None
    return lambda inst: lock_rotation(inst, stock_grain)


def _mixed_grain(stocks: list[Stock], instances: list[PartInstance], options: Options) -> bool:
    return (
        any(inst.grain is not None for inst in instances)
        and len({stock.grain or "length" for stock in stocks}) > 1
    )


def _solve_mixed_grain(
    solve_material: Callable[..., list[Sheet]],
    binary: str,
    instances: list[PartInstance],
    stocks: list[Stock],
    options: Options,
    time_limit: float,
    *,
    additional_stock_ids: frozenset[str] = frozenset(),
) -> list[Sheet]:
    """Try both grain-group orders, using knapsack to allocate limited stock."""
    grain_groups = [
        [stock for stock in stocks if (stock.grain or "length") == grain]
        for grain in ("length", "width")
    ]
    if additional_stock_ids:
        groups = [
            [stock for stock in group if (stock.id in additional_stock_ids) == additional]
            for additional in (False, True)
            for group in grain_groups
        ]
        orders = ((0, 1, 2, 3), (0, 1, 3, 2), (1, 0, 2, 3), (1, 0, 3, 2))
    else:
        groups = grain_groups
        orders = ((0, 1), (1, 0))

    def rank(sheets: list[Sheet]) -> tuple[int, float, int, float]:
        placed = sum(len(sheet.placements) for sheet in sheets)
        stock_by_id = {stock.id: stock for stock in stocks}
        if options.objective == "cost":
            costs = [stock_by_id[sheet.stock_id].cost for sheet in sheets]
            if any(cost is None for cost in costs):
                raise ValueError("cost objective requires priced stock")
            primary = sum(cost for cost in costs if cost is not None)
        else:
            primary = float(sum(not stock_by_id[sheet.stock_id].is_offcut for sheet in sheets))
        waste = sum(sheet.total_area - sheet.used_area for sheet in sheets)
        return (len(instances) - placed, primary, len(sheets), waste)

    def fits(inst: PartInstance, stock: Stock) -> bool:
        lock = lock_rotation(inst, stock.grain)
        orientations = (lock,) if lock is not None else (False, True)
        usable_l = stock.length - 2 * options.trim_edge
        usable_w = stock.width - 2 * options.trim_edge
        return any(
            (inst.width if rotated else inst.length) <= usable_l
            and (inst.length if rotated else inst.width) <= usable_w
            for rotated in orientations
        )

    compatible = {
        id(inst): tuple(any(fits(inst, stock) for stock in group) for group in grain_groups)
        for inst in instances
    }
    scarce = {key for key, groups_fit in compatible.items() if sum(groups_fit) == 1}
    priorities = (False, True) if scarce and len(scarce) < len(instances) else (False,)
    candidates = []
    for prioritized in priorities:
        for order in orders:
            remaining = list(instances)
            sheets: list[Sheet] = []
            for group_index in order:
                if not remaining:
                    break
                group = groups[group_index]
                if not group:
                    continue
                eligible = [inst for inst in remaining if compatible[id(inst)][group_index % 2]]
                if not eligible:
                    continue
                if prioritized:
                    profits = {
                        id(inst): len(instances) + 1 + (id(inst) in scarce) for inst in eligible
                    }
                    partial = solve_material(
                        binary, eligible, group, options, time_limit, partial=True, profits=profits
                    )
                else:
                    partial = solve_material(
                        binary, eligible, group, options, time_limit, partial=True
                    )
                selected = [p.instance for sheet in partial for p in sheet.placements]
                if not selected:
                    continue
                optimized = solve_material(binary, selected, group, options, time_limit)
                if len(selected) == sum(len(sheet.placements) for sheet in optimized) and rank(
                    optimized
                ) <= rank(partial):
                    partial = optimized
                sheets.extend(partial)
                placed_ids = {id(p.instance) for sheet in partial for p in sheet.placements}
                remaining = [inst for inst in remaining if id(inst) not in placed_ids]
            candidates.append(sheets)
    return min(candidates, key=rank)


def _solve_available_first(
    solve_material: Callable[..., list[Sheet]],
    binary: str,
    instances: list[PartInstance],
    stocks: list[Stock],
    options: Options,
    time_limit: float,
    additional_stock_ids: frozenset[str],
) -> list[Sheet]:
    existing = [stock for stock in stocks if stock.id not in additional_stock_ids]
    additional = [stock for stock in stocks if stock.id in additional_stock_ids]
    sheets = (
        solve_material(binary, instances, existing, options, time_limit, partial=True)
        if existing
        else []
    )
    selected = [placement.instance for sheet in sheets for placement in sheet.placements]
    if selected:
        optimized = solve_material(binary, selected, existing, options, time_limit)
        if len(selected) == sum(len(sheet.placements) for sheet in optimized):
            costs = {stock.id: _bin_cost(stock, options) for stock in existing}
            if (sum(costs[s.stock_id] for s in optimized), len(optimized)) <= (
                sum(costs[s.stock_id] for s in sheets),
                len(sheets),
            ):
                sheets = optimized
    placed = {id(instance) for instance in selected}
    remaining = [instance for instance in instances if id(instance) not in placed]
    if remaining and additional:
        sheets.extend(solve_material(binary, remaining, additional, options, time_limit))
    return sheets


def _oriented_dims(rep: PartInstance, lock: bool | None, inflate: int = 0) -> tuple[int, int, int]:
    """``(WIDTH, HEIGHT, ORIENTED)`` for one items-CSV row.

    PackingSolver's x-axis is the stock-length axis, so the natural orientation
    writes the part's length as WIDTH. ``lock=True`` pre-rotates (width along x).
    ``ORIENTED=1`` forbids solver rotation for a grain-locked part.
    ``inflate`` adds kerf margin to both axes (free solver; guillotine passes 0).
    """
    if lock is True:
        wdt, hgt = _to_i_up(rep.width), _to_i_up(rep.length)
    else:
        wdt, hgt = _to_i_up(rep.length), _to_i_up(rep.width)
    oriented = 1 if lock is not None else 0
    return wdt + inflate, hgt + inflate, oriented


def _bucket(
    instances: list[PartInstance],
    lock_fn: Callable[[PartInstance], bool | None] | None = None,
) -> tuple[list[PartInstance], list[list[PartInstance]]]:
    """Group instances into solver item types.

    Types are keyed by ``(length, width)`` shape and, when ``lock_fn`` is given
    (grain locking active), by the required orientation — so two same-shape parts
    with different grain split into distinct types, each carrying its own
    ORIENTED row. Returns the per-type representative list plus, per type index,
    the concrete instances of that type (for decode).
    """
    order: list[tuple[float, float, bool | None]] = []
    groups: dict[tuple[float, float, bool | None], list[PartInstance]] = defaultdict(list)
    for inst in instances:
        key = (inst.length, inst.width, lock_fn(inst) if lock_fn else None)
        if key not in groups:
            order.append(key)
        groups[key].append(inst)
    reps = [groups[k][0] for k in order]
    members = [groups[k] for k in order]
    return reps, members


class PackSolverStrategy:
    """Guillotine packing via the external PackingSolver binary. See module docs."""

    name = "packsolver"

    def __init__(self, stages: int | None = None) -> None:
        # Optional override; normally the number of guillotine stages comes from
        # Options.cut_stages per solve.
        self._stages = stages

    def available(self) -> bool:
        return available()

    def solve(self, plan: Plan, options: Options) -> Solution:
        binary = _binary()
        if binary is None or options.cut_method != "guillotine":
            # Unavailable / inapplicable: degrade so the ranker drops us.
            return self._degraded(plan)

        time_limit = resolve_time_limit(options)
        all_sheets: list[Sheet] = []
        try:
            for material, instances in plan.by_material.items():
                stocks = plan.stocks_by_material[material]
                parts = list(instances)
                if _mixed_grain(stocks, parts, options):
                    sheets = _solve_mixed_grain(
                        self._solve_material,
                        binary,
                        parts,
                        stocks,
                        options,
                        time_limit,
                        additional_stock_ids=plan.additional_stock_ids,
                    )
                elif any(stock.id in plan.additional_stock_ids for stock in stocks):
                    sheets = _solve_available_first(
                        self._solve_material,
                        binary,
                        parts,
                        stocks,
                        options,
                        time_limit,
                        plan.additional_stock_ids,
                    )
                else:
                    sheets = self._solve_material(binary, parts, stocks, options, time_limit)
                all_sheets.extend(sheets)
        except (subprocess.SubprocessError, OSError, ValueError, KeyError) as e:
            logger.warning("packsolver: external solve failed (%s); degrading", e)
            return self._degraded(plan)

        reindexed = [
            Sheet(s.stock_id, i, s.length, s.width, s.placements, s.trim_edge)
            for i, s in enumerate(all_sheets)
        ]
        placed_ids = {id(p.instance) for s in reindexed for p in s.placements}
        unplaced = tuple(i for i in plan.instances if id(i) not in placed_ids)
        solution = Solution(strategy=self.name, sheets=tuple(reindexed), unplaced=unplaced)

        # Self-check: never ship a layout the feasibility oracle rejects.
        violations = validate_solution(solution, plan, options)
        if violations:
            logger.warning(
                "packsolver: produced an infeasible layout (%d violations, first: %s); degrading",
                len(violations),
                violations[0],
            )
            return self._degraded(plan)
        return solution

    def _degraded(self, plan: Plan) -> Solution:
        return Solution(strategy=self.name, sheets=(), unplaced=tuple(plan.instances))

    def _solve_material(
        self,
        binary: str,
        instances: list[PartInstance],
        stocks,
        options: Options,
        time_limit: float,
        *,
        partial: bool = False,
        profits: dict[int, int] | None = None,
    ) -> list[Sheet]:
        lock_fn = _grain_lock_fn(options, stocks)
        reps, members = _bucket(instances, lock_fn)
        trim = options.trim_edge
        gap_i = _gap_i(options)

        with tempfile.TemporaryDirectory() as d:
            items_p, bins_p, cert_p = (Path(d) / n for n in (_ITEMS_CSV, _BINS_CSV, _CERT_CSV))
            with items_p.open("w", newline="") as f:
                w = csv.writer(f)
                header = ["ID", "WIDTH", "HEIGHT", "COPIES", "ORIENTED"]
                if partial:
                    header.append("PROFIT")
                w.writerow(header)
                for tid, rep in enumerate(reps):
                    lock = lock_fn(rep) if lock_fn else None
                    wdt, hgt, oriented = _oriented_dims(rep, lock)
                    row = [tid, wdt, hgt, len(members[tid]), oriented]
                    if partial:
                        row.append(profits[id(rep)] if profits is not None else 1)
                    w.writerow(row)
            cost_mode = not partial and _use_variable_bins(stocks, options)
            with bins_p.open("w", newline="") as f:
                w = csv.writer(f)
                header = ["ID", "WIDTH", "HEIGHT", "COPIES"]
                if cost_mode:
                    header.append("COST")
                w.writerow(header)
                for bid, stk in enumerate(stocks):
                    row = [
                        bid,
                        _to_i_down(stk.length - 2 * trim),
                        _to_i_down(stk.width - 2 * trim),
                        stk.quantity,
                    ]
                    if cost_mode:
                        row.append(_bin_cost(stk, options))
                    w.writerow(row)
            cmd = [
                binary,
                "--items",
                str(items_p),
                "--bins",
                str(bins_p),
                "--objective",
                (
                    "knapsack"
                    if partial
                    else "variable-sized-bin-packing"
                    if cost_mode
                    else "bin-packing"
                ),
                "--number-of-stages",
                str(self._stages or options.cut_stages),
                "--cut-thickness",
                str(gap_i),
                "--certificate",
                str(cert_p),
                "--time-limit",
                str(time_limit),
                "--verbosity-level",
                "0",
            ]
            cmd += ["--first-stage-orientation", options.first_cut]
            subprocess.run(cmd, check=True, capture_output=True, text=True)
            return self._parse_certificate(cert_p, members, stocks, trim)

    def _parse_certificate(self, cert_p: Path, members, stocks, trim: float) -> list[Sheet]:
        """Decode the placement certificate into Sheets with real instances.

        ``CUT=0`` rows: plate root (TYPE=bin-type index, COPIES=sheet count).
        ``TYPE>=0, CUT>=1`` rows: item placements. ``TYPE<0`` rows: guillotine branch/waste nodes.
        """
        items_by_plate, plate_bin, plate_copies = _parse_plates(cert_p)
        pools = [deque(m) for m in members]  # instances still to assign, per type
        sheets: list[Sheet] = []
        for plate, rows in items_by_plate.items():
            bin_idx = plate_bin.get(plate, 0)
            stk = stocks[bin_idx] if 0 <= bin_idx < len(stocks) else stocks[0]
            usable_l, usable_w = stk.length - 2 * trim, stk.width - 2 * trim
            for _ in range(plate_copies.get(plate, 1)):
                placements = []
                for it in rows:
                    pool = pools[it["type"]]
                    if pool:  # else demand satisfied (over-produced pattern copy)
                        placements.append(_placement(pool.popleft(), it))
                if placements:
                    sheets.append(Sheet(stk.id, 0, usable_l, usable_w, tuple(placements), trim))
        return sheets


def _placement(inst: PartInstance, it: dict) -> Placement:
    """Build a Placement, taking dims from the instance (exact) and position from
    the solver, with the rotation inferred by which orientation the solver used."""
    placed_l = it["w"] / _SCALE  # solver WIDTH -> CutNest x-extent (length axis)
    # rotated iff the solver's x-extent matches the part's width, not its length
    rotated = abs(placed_l - inst.length) > abs(placed_l - inst.width)
    length = inst.width if rotated else inst.length
    width = inst.length if rotated else inst.width
    return Placement(
        instance=inst,
        x=it["x"] / _SCALE,
        y=it["y"] / _SCALE,
        length=length,
        width=width,
        rotated=rotated,
    )


def _placement_free(inst: PartInstance, it: dict, gap: float) -> Placement:
    """Build a Placement from a rectangle-solver ITEM row.

    Items were inflated by ``gap`` (kerf + part spacing) before solving (the
    rectangle solver has no cut-thickness concept), so ``LX`` is the part's
    x-extent plus one gap; the real part sits at the cell's top-left ``(X, Y)``."""
    real_lx = it["lx"] / _SCALE - gap  # un-inflate to the part's true x-extent
    rotated = abs(real_lx - inst.length) > abs(real_lx - inst.width)
    length = inst.width if rotated else inst.length
    width = inst.length if rotated else inst.width
    return Placement(
        instance=inst,
        x=it["x"] / _SCALE,
        y=it["y"] / _SCALE,
        length=length,
        width=width,
        rotated=rotated,
    )


class PackSolverFreeStrategy:
    """Free (non-guillotine) nesting via PackingSolver's ``rectangle`` solver.

    For ``cut_method="free"`` (CNC / water jet / laser). Kerf is reserved by
    inflating items and bins before solving; placements are un-inflated back.
    Self-validates and degrades to all-unplaced on any failure.
    """

    name = "packsolver-free"

    def available(self) -> bool:
        return available_free()

    def solve(self, plan: Plan, options: Options) -> Solution:
        binary = _binary(FREE_BINARY_NAME)
        if binary is None or options.cut_method != "free":
            return Solution(strategy=self.name, sheets=(), unplaced=tuple(plan.instances))
        time_limit = resolve_time_limit(options)
        all_sheets: list[Sheet] = []
        try:
            for material, instances in plan.by_material.items():
                stocks = plan.stocks_by_material[material]
                parts = list(instances)
                budgets = [time_limit]
                if options.deep_budget == 0 and time_limit < _MAX_TIME_S:
                    budgets.append(_MAX_TIME_S)
                sheets: list[Sheet] = []
                for attempt, budget in enumerate(budgets):
                    if attempt:
                        logger.warning(
                            "packsolver-free: no %s parts placed within the automatic %.1f s "
                            "budget; retrying with up to %.1f s",
                            material,
                            time_limit,
                            budget,
                        )
                    try:
                        if _mixed_grain(stocks, parts, options):
                            sheets = _solve_mixed_grain(
                                self._solve_material,
                                binary,
                                parts,
                                stocks,
                                options,
                                budget,
                                additional_stock_ids=plan.additional_stock_ids,
                            )
                        elif any(stock.id in plan.additional_stock_ids for stock in stocks):
                            sheets = _solve_available_first(
                                self._solve_material,
                                binary,
                                parts,
                                stocks,
                                options,
                                budget,
                                plan.additional_stock_ids,
                            )
                        else:
                            sheets = self._solve_material(binary, parts, stocks, options, budget)
                    except (subprocess.SubprocessError, OSError, ValueError, KeyError) as e:
                        if not attempt:
                            raise
                        logger.warning(
                            "packsolver-free: retry for %s failed (%s); leaving it unplaced",
                            material,
                            e,
                        )
                        break
                    if sheets or not parts:
                        break
                all_sheets.extend(sheets)
        except (subprocess.SubprocessError, OSError, ValueError, KeyError) as e:
            logger.warning("packsolver-free: external solve failed (%s); degrading", e)
            return Solution(strategy=self.name, sheets=(), unplaced=tuple(plan.instances))

        reindexed = [
            Sheet(s.stock_id, i, s.length, s.width, s.placements, s.trim_edge)
            for i, s in enumerate(all_sheets)
        ]
        placed = {id(p.instance) for s in reindexed for p in s.placements}
        unplaced = tuple(i for i in plan.instances if id(i) not in placed)
        solution = Solution(strategy=self.name, sheets=tuple(reindexed), unplaced=unplaced)
        violations = validate_solution(solution, plan, options)
        if violations:
            logger.warning(
                "packsolver-free: infeasible layout (%d violations, first: %s); degrading",
                len(violations),
                violations[0],
            )
            return Solution(strategy=self.name, sheets=(), unplaced=tuple(plan.instances))
        return solution

    def _solve_material(
        self,
        binary: str,
        instances: list[PartInstance],
        stocks,
        options: Options,
        time_limit: float,
        *,
        partial: bool = False,
        profits: dict[int, int] | None = None,
    ) -> list[Sheet]:
        lock_fn = _grain_lock_fn(options, stocks)
        reps, members = _bucket(instances, lock_fn)
        trim = options.trim_edge
        gap = _gap(options)  # kerf + part spacing, reserved by inflation
        gap_i = _gap_i(options)
        with tempfile.TemporaryDirectory() as d:
            items_p, bins_p, cert_p = (Path(d) / n for n in (_ITEMS_CSV, _BINS_CSV, _CERT_CSV))
            with items_p.open("w", newline="") as f:
                w = csv.writer(f)
                header = ["ID", "WIDTH", "HEIGHT", "COPIES", "ORIENTED"]
                if partial:
                    header.append("PROFIT")
                w.writerow(header)
                for tid, rep in enumerate(reps):
                    lock = lock_fn(rep) if lock_fn else None
                    wdt, hgt, oriented = _oriented_dims(rep, lock, inflate=gap_i)
                    row = [tid, wdt, hgt, len(members[tid]), oriented]
                    if partial:
                        row.append(profits[id(rep)] if profits is not None else 1)
                    w.writerow(row)
            cost_mode = not partial and _use_variable_bins(stocks, options)
            with bins_p.open("w", newline="") as f:
                w = csv.writer(f)
                header = ["ID", "WIDTH", "HEIGHT", "COPIES"]
                if cost_mode:
                    header.append("COST")
                w.writerow(header)
                for bid, stk in enumerate(stocks):
                    row = [
                        bid,
                        _to_i_down(stk.length - 2 * trim) + gap_i,
                        _to_i_down(stk.width - 2 * trim) + gap_i,
                        stk.quantity,
                    ]
                    if cost_mode:
                        row.append(_bin_cost(stk, options))
                    w.writerow(row)
            cmd = [
                binary,
                "--items",
                str(items_p),
                "--bins",
                str(bins_p),
                "--objective",
                (
                    "knapsack"
                    if partial
                    else "variable-sized-bin-packing"
                    if cost_mode
                    else "bin-packing"
                ),
                "--certificate",
                str(cert_p),
                "--time-limit",
                str(time_limit),
                "--verbosity-level",
                "0",
            ]
            subprocess.run(cmd, check=True, capture_output=True, text=True)
            return self._parse_certificate(cert_p, members, stocks, trim, gap)

    def _parse_certificate(self, cert_p, members, stocks, trim, gap) -> list[Sheet]:
        """Decode the rectangle certificate. BIN rows give sheet type/copies;
        ITEM rows give placements. ``gap`` (kerf + spacing) un-inflates items."""
        items_by_bin: dict[int, list[dict]] = defaultdict(list)
        bin_type: dict[int, int] = {}
        bin_copies: dict[int, int] = {}
        with cert_p.open(newline="") as f:
            for row in csv.DictReader(f):
                if row["TYPE"] == "BIN":
                    b = int(row["BIN"])
                    bin_type[b] = int(row["ID"])
                    bin_copies[b] = int(row["COPIES"])
                elif row["TYPE"] == "ITEM":
                    items_by_bin[int(row["BIN"])].append(
                        {
                            "x": float(row["X"]),
                            "y": float(row["Y"]),
                            "lx": float(row["LX"]),
                            "ly": float(row["LY"]),
                            "type": int(row["ID"]),
                        }
                    )
        pools = [deque(m) for m in members]
        sheets: list[Sheet] = []
        for b, rows in items_by_bin.items():
            idx = bin_type.get(b, 0)
            stk = stocks[idx] if 0 <= idx < len(stocks) else stocks[0]
            usable_l, usable_w = stk.length - 2 * trim, stk.width - 2 * trim
            for _ in range(bin_copies.get(b, 1)):
                placements = [
                    _placement_free(pools[it["type"]].popleft(), it, gap)
                    for it in rows
                    if pools[it["type"]]
                ]
                if placements:
                    sheets.append(Sheet(stk.id, 0, usable_l, usable_w, tuple(placements), trim))
        return sheets


def _parse_plates(cert_p: Path) -> tuple[dict[int, list[dict]], dict[int, int], dict[int, int]]:
    """Parse a guillotine certificate into (items_by_plate, plate_bin, plate_copies).

    ``CUT=0`` rows: plate root (TYPE=bin-type, COPIES=sheet count).
    ``TYPE>=0, CUT>=1`` rows: item placements.
    """
    items_by_plate: dict[int, list[dict]] = defaultdict(list)
    plate_bin: dict[int, int] = {}
    plate_copies: dict[int, int] = {}
    with cert_p.open(newline="") as f:
        for row in csv.DictReader(f):
            plate, cut, type_id = int(row["PLATE_ID"]), int(row["CUT"]), int(row["TYPE"])
            if cut == 0:
                plate_bin[plate] = type_id
                plate_copies[plate] = int(row["COPIES"])
            elif type_id >= 0:
                items_by_plate[plate].append(
                    {
                        "x": float(row["X"]),
                        "y": float(row["Y"]),
                        "w": float(row["WIDTH"]),
                        "h": float(row["HEIGHT"]),
                        "type": type_id,
                    }
                )
    return items_by_plate, plate_bin, plate_copies


def knapsack_front(
    proto: list[PartInstance],
    bulk: list[PartInstance],
    stock,
    n_bins: int,
    options: Options,
    time_limit: float,
) -> tuple[list[Sheet], list[PartInstance], list[PartInstance]]:
    """Densely pack proto + bulk onto ``n_bins`` sheets via PackingSolver's knapsack objective.

    Proto parts carry ``_HIGH_PROFIT`` (guaranteed on front sheets); bulk parts
    carry their area (filling leftover space). Returns ``(front_sheets,
    leftover_bulk, leftover_proto)``; non-empty ``leftover_proto`` means the
    front pack fell short.
    """
    binary = _binary()
    if binary is None or not proto or n_bins <= 0:
        return [], list(bulk), list(proto)
    trim = options.trim_edge
    gap_i = _gap_i(options)
    usable_l, usable_w = stock.length - 2 * trim, stock.width - 2 * trim

    lock_fn = _grain_lock_fn(options, [stock])
    proto_reps, proto_members = _bucket(proto, lock_fn)
    bulk_reps, bulk_members = _bucket(bulk, lock_fn)
    members = proto_members + bulk_members
    n_proto = len(proto_reps)

    with tempfile.TemporaryDirectory() as d:
        items_p, bins_p, cert_p = (Path(d) / n for n in (_ITEMS_CSV, _BINS_CSV, _CERT_CSV))
        with items_p.open("w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["ID", "WIDTH", "HEIGHT", "COPIES", "PROFIT", "ORIENTED"])
            for tid, rep in enumerate(proto_reps):
                lock = lock_fn(rep) if lock_fn else None
                wi, hi, oriented = _oriented_dims(rep, lock)
                w.writerow([tid, wi, hi, len(proto_members[tid]), _HIGH_PROFIT, oriented])
            for j, rep in enumerate(bulk_reps):
                lock = lock_fn(rep) if lock_fn else None
                wi, hi, oriented = _oriented_dims(rep, lock)
                w.writerow([n_proto + j, wi, hi, len(bulk_members[j]), wi * hi, oriented])
        with bins_p.open("w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["ID", "WIDTH", "HEIGHT", "COPIES"])
            w.writerow([0, _to_i_down(usable_l), _to_i_down(usable_w), n_bins])
        cmd = [
            binary,
            "--items",
            str(items_p),
            "--bins",
            str(bins_p),
            "--objective",
            "knapsack",
            "--number-of-stages",
            str(options.cut_stages),
            "--cut-thickness",
            str(gap_i),
            "--certificate",
            str(cert_p),
            "--time-limit",
            str(time_limit),
            "--verbosity-level",
            "0",
        ]
        cmd += ["--first-stage-orientation", options.first_cut]
        subprocess.run(cmd, check=True, capture_output=True, text=True)
        items_by_plate, _plate_bin, plate_copies = _parse_plates(cert_p)

    pools = [deque(m) for m in members]
    sheets: list[Sheet] = []
    for plate, rows in items_by_plate.items():
        for _ in range(plate_copies.get(plate, 1)):
            placements = [
                _placement(pools[it["type"]].popleft(), it) for it in rows if pools[it["type"]]
            ]
            if placements:
                sheets.append(Sheet(stock.id, 0, usable_l, usable_w, tuple(placements), trim))
    leftover_bulk = [inst for pool in pools[n_proto:] for inst in pool]
    leftover_proto = [inst for pool in pools[:n_proto] for inst in pool]
    return sheets, leftover_bulk, leftover_proto
