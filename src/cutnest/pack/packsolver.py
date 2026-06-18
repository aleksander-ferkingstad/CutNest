"""PackingSolver-backed guillotine strategy (optional, external SOTA engine).

Wraps `fontanf/PackingSolver <https://github.com/fontanf/packingsolver>`_ (MIT) —
an anytime tree-search solver that won the 2018 ROADEF/EURO glass-cutting
challenge — as a CutNest :class:`~cutnest.pack.base.Strategy`. It is the
strongest available engine for hard guillotine jobs: on the benchmark suite it
matches or beats the in-tree pool on every project and reaches 3-stage layouts
the two-stage ``colgen`` engine cannot, in well under a second even at ~1200
parts.

It is **opt-in and external**: CutNest shells out to the prebuilt
``packingsolver_rectangleguillotine`` binary (it is C++, with heavy LP-solver
dependencies, so it is never a base install dependency). The binary is resolved
from ``$CUTNEST_PACKINGSOLVER_BIN``, from a venv-independent user-data
directory (``~/.local/share/cutnest/bin``, populated by the
``cutnest-install-packsolver`` console script), or from ``cutnest/_bin/``
inside the installed package (reserved for future prebuilt wheels); when none
of these resolve :func:`available` is ``False`` and the CLI omits it from the
pool.

Integration is a self-validating round-trip: per material we emit the
items/bins CSV PackingSolver expects, run it, parse the placement certificate
back into :class:`~cutnest.pack.base.Sheet` geometry with the *real* part
instances, then run :func:`cutnest.pack.validate.validate_solution` on the
result. If anything fails (binary missing, solver error, or a layout that does
not pass the feasibility oracle) we return a degraded all-unplaced solution so
the ranker discards it rather than ever shipping a bad plan.

Two cut methods are wired: :class:`PackSolverStrategy` (guillotine) wraps the
``rectangleguillotine`` solver, and :class:`PackSolverFreeStrategy` (free / CNC)
wraps the ``rectangle`` solver. Both honour grain lock via PackingSolver's
per-item ``ORIENTED`` column (see :func:`_oriented_dims`).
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
from importlib.resources import files
from pathlib import Path

from cutnest.expand import PartInstance, Plan
from cutnest.model import Options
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
# Per-material time budget when the project leaves ``[options].deep_budget``
# at the default of 0. PackingSolver reaches its best in <0.1 s even on the
# 1200-part bench job, so 1 s of headroom is plenty and keeps the default
# CLI run snappy (otherwise we burn the full ``_MAX_TIME_S`` cap per
# material on every invocation, ~10 s extra wall-clock for nothing).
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


def user_bin_dir() -> Path:
    """Return the venv-independent install directory for the PackingSolver binary.

    Resolving here (rather than inside any one Python environment) lets the
    installer and the runtime agree on the same location regardless of whether
    ``cutnest`` was installed via ``uv tool install``, ``pip install -e .``,
    or a project-local ``uv sync``.

    macOS / Linux: ``$XDG_DATA_HOME/cutnest/bin`` (default
    ``~/.local/share/cutnest/bin``). Windows: ``%LOCALAPPDATA%/cutnest/bin``.
    """
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "cutnest" / "bin"
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg) if xdg else Path.home() / ".local" / "share"
    return base / "cutnest" / "bin"


def _binary(name: str = BINARY_NAME) -> str | None:
    """Resolve a PackingSolver binary by name, or ``None`` if unavailable.

    Search order: ``$CUTNEST_PACKINGSOLVER_BIN`` (the guillotine binary; its
    sibling in the same directory is used for other names), the user-data dir
    (where ``cutnest-install-packsolver`` writes), then a binary bundled inside
    the installed ``cutnest`` package (reserved for future prebuilt wheels).
    """
    env = os.environ.get("CUTNEST_PACKINGSOLVER_BIN")
    if env:
        p = Path(env)
        cand = p if p.name == name else p.parent / name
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


def _to_i(value: float) -> int:
    return round(value * _SCALE)


def _grain_lock_fn(options: Options, stocks) -> Callable[[PartInstance], bool | None] | None:
    """A per-instance grain orientation lock, or ``None`` when grain is free.

    With ``respect_grain`` on, returns a function mapping an instance to its
    required orientation per :func:`cutnest.pack.base.lock_rotation` (``None`` =
    unconstrained, ``False`` = keep natural length-along-stock-length, ``True`` =
    rotate 90° so the part's grain follows the stock grain). Grain is a material
    property, so the material's first stock supplies the stock grain. Returns
    ``None`` when ``respect_grain`` is off, so callers skip orientation locking.
    """
    if not options.respect_grain:
        return None
    stock_grain = stocks[0].grain if stocks else None
    return lambda inst: lock_rotation(inst, stock_grain)


def _oriented_dims(
    rep: PartInstance, lock: bool | None, allow_rotation: bool, inflate: int = 0
) -> tuple[int, int, int]:
    """``(WIDTH, HEIGHT, ORIENTED)`` for one items-CSV row.

    PackingSolver's x-axis is the stock-length axis, so the natural orientation
    writes the part's length as WIDTH. A ``lock`` of ``True`` pre-rotates the
    part (width along x). ``ORIENTED=1`` forbids the solver from rotating the
    item — set whenever the part is grain-locked (``lock`` is not ``None``) or
    rotation is globally disabled. ``inflate`` adds a kerf margin to both axes
    (the free solver reserves kerf by inflation; guillotine passes ``0``).
    """
    if lock is True:
        wdt, hgt = _to_i(rep.width), _to_i(rep.length)
    else:
        wdt, hgt = _to_i(rep.length), _to_i(rep.width)
    oriented = 1 if (lock is not None or not allow_rotation) else 0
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

    def __init__(self, stages: int = _DEFAULT_STAGES) -> None:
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
                all_sheets.extend(
                    self._solve_material(binary, list(instances), stocks, options, time_limit)
                )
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
    ) -> list[Sheet]:
        lock_fn = _grain_lock_fn(options, stocks)
        reps, members = _bucket(instances, lock_fn)
        trim = options.trim_edge
        kerf_i = _to_i(options.kerf)

        with tempfile.TemporaryDirectory() as d:
            items_p, bins_p, cert_p = (Path(d) / n for n in ("items.csv", "bins.csv", "cert.csv"))
            with items_p.open("w", newline="") as f:
                w = csv.writer(f)
                w.writerow(["ID", "WIDTH", "HEIGHT", "COPIES", "ORIENTED"])
                for tid, rep in enumerate(reps):
                    lock = lock_fn(rep) if lock_fn else None
                    wdt, hgt, oriented = _oriented_dims(rep, lock, options.allow_rotation)
                    w.writerow([tid, wdt, hgt, len(members[tid]), oriented])
            with bins_p.open("w", newline="") as f:
                w = csv.writer(f)
                w.writerow(["ID", "WIDTH", "HEIGHT", "COPIES"])
                for bid, stk in enumerate(stocks):
                    w.writerow(
                        [
                            bid,
                            _to_i(stk.length - 2 * trim),
                            _to_i(stk.width - 2 * trim),
                            stk.quantity,
                        ]
                    )
            cmd = [
                binary,
                "--items",
                str(items_p),
                "--bins",
                str(bins_p),
                "--objective",
                "bin-packing",
                "--number-of-stages",
                str(self._stages),
                "--cut-thickness",
                str(kerf_i),
                "--certificate",
                str(cert_p),
                "--time-limit",
                str(time_limit),
                "--verbosity-level",
                "0",
            ]
            # Rotation is controlled per item via the ORIENTED column (grain lock
            # and global no-rotation both fold into it), so no global flag here.
            subprocess.run(cmd, check=True, capture_output=True, text=True)
            return self._parse_certificate(cert_p, members, stocks, trim)

    def _parse_certificate(self, cert_p: Path, members, stocks, trim: float) -> list[Sheet]:
        """Decode the placement certificate into Sheets with real instances.

        Certificate columns: PLATE_ID,COPIES,NODE_ID,X,Y,WIDTH,HEIGHT,TYPE,CUT,PARENT.
        The ``CUT == 0`` row is the plate root: its ``TYPE`` is the *bin-type
        index* (into the bins file = ``stocks``) and ``COPIES`` is how many
        identical physical sheets that pattern stands for. Item placements are
        the ``TYPE >= 0`` rows with ``CUT >= 1`` (TYPE = item-type id);
        ``TYPE < 0`` rows are guillotine branch / residual-waste nodes.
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


def _placement_free(inst: PartInstance, it: dict, kerf: float) -> Placement:
    """Build a Placement from a rectangle-solver ITEM row.

    Items were inflated by ``kerf`` before solving (the rectangle solver has no
    cut-thickness concept), so ``LX`` is the part's x-extent plus one kerf; the
    real part sits at the cell's top-left ``(X, Y)``."""
    real_lx = it["lx"] / _SCALE - kerf  # un-inflate to the part's true x-extent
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

    The engine for ``cut_method="free"`` (CNC / water jet / laser), where parts
    may be nested arbitrarily. The rectangle solver has no cut-thickness option,
    so kerf is reserved by inflating every item (and the bin) by ``kerf`` before
    solving; packed parts then keep a kerf gap. With ``kerf=0`` (e.g. a laser)
    parts may touch. Self-validates and degrades to all-unplaced on any failure,
    exactly like the guillotine strategy.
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
                all_sheets.extend(
                    self._solve_material(binary, list(instances), stocks, options, time_limit)
                )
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
    ) -> list[Sheet]:
        lock_fn = _grain_lock_fn(options, stocks)
        reps, members = _bucket(instances, lock_fn)
        trim = options.trim_edge
        kerf_i = _to_i(options.kerf)
        with tempfile.TemporaryDirectory() as d:
            items_p, bins_p, cert_p = (Path(d) / n for n in ("items.csv", "bins.csv", "cert.csv"))
            with items_p.open("w", newline="") as f:
                w = csv.writer(f)
                w.writerow(["ID", "WIDTH", "HEIGHT", "COPIES", "ORIENTED"])
                for tid, rep in enumerate(reps):
                    lock = lock_fn(rep) if lock_fn else None
                    # inflate by kerf so packed parts keep a saw gap
                    wdt, hgt, oriented = _oriented_dims(
                        rep, lock, options.allow_rotation, inflate=kerf_i
                    )
                    w.writerow([tid, wdt, hgt, len(members[tid]), oriented])
            with bins_p.open("w", newline="") as f:
                w = csv.writer(f)
                w.writerow(["ID", "WIDTH", "HEIGHT", "COPIES"])
                for bid, stk in enumerate(stocks):
                    # one trailing kerf back, matching the inflated items
                    w.writerow([
                        bid,
                        _to_i(stk.length - 2 * trim) + kerf_i,
                        _to_i(stk.width - 2 * trim) + kerf_i,
                        stk.quantity,
                    ])
            cmd = [
                binary, "--items", str(items_p), "--bins", str(bins_p),
                "--objective", "bin-packing", "--certificate", str(cert_p),
                "--time-limit", str(time_limit), "--verbosity-level", "0",
            ]
            # Rotation handled per item via the ORIENTED column (grain lock and
            # global no-rotation both fold into it), so no global flag here.
            subprocess.run(cmd, check=True, capture_output=True, text=True)
            return self._parse_certificate(cert_p, members, stocks, trim, options.kerf)

    def _parse_certificate(self, cert_p, members, stocks, trim, kerf) -> list[Sheet]:
        """Decode the rectangle certificate (TYPE,ID,COPIES,BIN,X,Y,LX,LY,...).

        ``TYPE == "BIN"`` rows give the sheet's bin-type ``ID`` and ``COPIES``;
        ``TYPE == "ITEM"`` rows give item-type ``ID``, sheet ``BIN``, position,
        and placed extent ``LX``/``LY``.
        """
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
                    _placement_free(pools[it["type"]].popleft(), it, kerf)
                    for it in rows
                    if pools[it["type"]]
                ]
                if placements:
                    sheets.append(Sheet(stk.id, 0, usable_l, usable_w, tuple(placements), trim))
        return sheets


def _parse_plates(cert_p: Path) -> tuple[dict[int, list[dict]], dict[int, int], dict[int, int]]:
    """Parse a PackingSolver certificate into (items_by_plate, plate_bin, plate_copies).

    The ``CUT == 0`` row is the plate root: its ``TYPE`` is the bin-type index
    and ``COPIES`` is how many identical physical sheets the pattern stands for.
    Item placements are ``TYPE >= 0`` rows with ``CUT >= 1`` (TYPE = item-type id).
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
    stages: int = _DEFAULT_STAGES,
) -> tuple[list[Sheet], list[PartInstance], list[PartInstance]]:
    """Densely pack the prototype set + as much bulk as fits onto ``n_bins`` sheets.

    Runs PackingSolver's knapsack objective over ``n_bins`` sheets of ``stock``:
    every ``proto`` part carries :data:`_HIGH_PROFIT` (so all are kept -- a full
    prototype set is guaranteed on these front sheets), and ``bulk`` parts carry
    their area (so the solver fills the leftover space with as much bulk as fits,
    rather than leaving the fragmented offcuts a separate proto-only pack would).

    Returns ``(front_sheets, leftover_bulk, leftover_proto)``. ``leftover_proto``
    is normally empty (the front-sheet count was derived from a proto-only pack,
    so the set fits); a non-empty result signals the front pack fell short and
    the caller should surface it as unplaced.
    """
    binary = _binary()
    if binary is None or not proto or n_bins <= 0:
        return [], list(bulk), list(proto)
    trim = options.trim_edge
    kerf_i = _to_i(options.kerf)
    usable_l, usable_w = stock.length - 2 * trim, stock.width - 2 * trim

    lock_fn = _grain_lock_fn(options, [stock])
    proto_reps, proto_members = _bucket(proto, lock_fn)
    bulk_reps, bulk_members = _bucket(bulk, lock_fn)
    members = proto_members + bulk_members
    n_proto = len(proto_reps)

    with tempfile.TemporaryDirectory() as d:
        items_p, bins_p, cert_p = (Path(d) / n for n in ("items.csv", "bins.csv", "cert.csv"))
        with items_p.open("w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["ID", "WIDTH", "HEIGHT", "COPIES", "PROFIT", "ORIENTED"])
            for tid, rep in enumerate(proto_reps):
                lock = lock_fn(rep) if lock_fn else None
                wi, hi, oriented = _oriented_dims(rep, lock, options.allow_rotation)
                w.writerow([tid, wi, hi, len(proto_members[tid]), _HIGH_PROFIT, oriented])
            for j, rep in enumerate(bulk_reps):
                lock = lock_fn(rep) if lock_fn else None
                wi, hi, oriented = _oriented_dims(rep, lock, options.allow_rotation)
                w.writerow([n_proto + j, wi, hi, len(bulk_members[j]), wi * hi, oriented])
        with bins_p.open("w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["ID", "WIDTH", "HEIGHT", "COPIES"])
            w.writerow([0, _to_i(usable_l), _to_i(usable_w), n_bins])
        cmd = [
            binary, "--items", str(items_p), "--bins", str(bins_p),
            "--objective", "knapsack", "--number-of-stages", str(stages),
            "--cut-thickness", str(kerf_i), "--certificate", str(cert_p),
            "--time-limit", str(time_limit), "--verbosity-level", "0",
        ]
        # Rotation handled per item via ORIENTED (grain lock + global
        # no-rotation both fold into it), so no global flag here.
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
