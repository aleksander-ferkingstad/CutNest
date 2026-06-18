"""Feasibility oracle for a packed :class:`~cutnest.pack.base.Solution`.

Every strategy must return a plan that is *physically buildable*: parts inside
their sheets, no two parts overlapping, every instance accounted for exactly
once, no more sheets of a stock than the shop owns, and -- for the guillotine
cut method -- a layout the saw can actually produce. The orchestrator ranks
strategies on ``(unplaced, sheets, ...)`` with no feasibility gate, so a buggy
engine that silently drops parts or overflows a sheet would look *cheaper* and
win. This module is the gate.

It is deliberately independent of any one packer's internals: it re-derives
every invariant from the :class:`~cutnest.pack.base.Solution` and the
:class:`~cutnest.expand.Plan` alone. Use it as a test oracle over the whole
strategy pool (see ``tests/test_validate.py``) and as an optional runtime
assertion. A clean solution returns ``[]``; :func:`assert_valid_solution`
raises :class:`InvalidSolutionError` when it doesn't.

The accounting check is by object **identity** (``id``): every shipped
strategy threads the *same* :class:`~cutnest.expand.PartInstance` objects from
the plan through to its placements (or back-maps to them, as the prototype
packer does), so a part that is missing, duplicated, or invented shows up as an
identity mismatch -- which is exactly the silent part-loss class this oracle
exists to catch.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass

from cutnest.expand import Plan
from cutnest.model import Options
from cutnest.pack.base import Placement, Solution, lock_rotation
from cutnest.pack.cut_tree import NonGuillotinableError, build_cut_tree

_EPS = 1e-6


class InvalidSolutionError(AssertionError):
    """A solution violated one or more feasibility invariants.

    Subclasses :class:`AssertionError` so a test that forgets to inspect the
    return value of :func:`validate_solution` and instead calls
    :func:`assert_valid_solution` still fails loudly.
    """


@dataclass(frozen=True)
class Violation:
    """One broken invariant.

    ``kind`` is a stable machine-readable tag (``bounds``, ``overlap``,
    ``accounting``, ``inventory``, ``guillotine``, ``grain``, ``bound``); ``where`` names
    the offending sheet (``"stock#index"``) or ``None`` for solution-wide
    checks; ``detail`` is a human-readable description.
    """

    kind: str
    where: str | None
    detail: str

    def __str__(self) -> str:
        loc = f" [{self.where}]" if self.where else ""
        return f"{self.kind}{loc}: {self.detail}"


def _overlaps(a: Placement, b: Placement) -> bool:
    """True iff two placements overlap (touching edges do not count)."""
    if a.x + a.length <= b.x + _EPS or b.x + b.length <= a.x + _EPS:
        return False
    return not (a.y + a.width <= b.y + _EPS or b.y + b.width <= a.y + _EPS)


def _kerf_gap_violation(a: Placement, b: Placement, kerf: float) -> bool:
    """True iff two non-overlapping parts are separated by a guillotine cut but
    sit closer than ``kerf`` apart -- i.e. the saw has no room for its pass.

    They are cut apart when they overlap on one axis and are adjacent on the
    other; that adjacent gap must be at least ``kerf``. A gap of exactly ``kerf``
    (what every packer reserves) passes; a flush (0) or sub-kerf gap fails.
    """
    if kerf <= 0:
        return False
    x_gap = max(b.x - (a.x + a.length), a.x - (b.x + b.length))
    y_gap = max(b.y - (a.y + a.width), a.y - (b.y + b.width))
    x_overlap = x_gap < -_EPS
    y_overlap = y_gap < -_EPS
    if x_overlap and -_EPS <= y_gap < kerf - _EPS:
        return True
    return bool(y_overlap and -_EPS <= x_gap < kerf - _EPS)


def _check_sheets(solution: Solution, options: Options) -> list[Violation]:
    """Per-sheet geometry: bounds, recorded-footprint, overlap, kerf clearance."""
    out: list[Violation] = []
    guillotine = options.cut_method == "guillotine"
    for sheet in solution.sheets:
        where = f"{sheet.stock_id}#{sheet.index}"
        for p in sheet.placements:
            if (
                p.x < -_EPS
                or p.y < -_EPS
                or p.x + p.length > sheet.length + _EPS
                or p.y + p.width > sheet.width + _EPS
            ):
                out.append(
                    Violation(
                        "bounds",
                        where,
                        f"part {p.instance.part_name!r} at ({p.x:.3f},{p.y:.3f}) "
                        f"size {p.length:.3f}x{p.width:.3f} exceeds usable "
                        f"{sheet.length:.3f}x{sheet.width:.3f}",
                    )
                )
            # The recorded footprint must equal the part's true size for its
            # rotation flag, re-derived from the instance -- a strategy that
            # shrank or transposed a part would otherwise validate clean.
            if abs(p.length - p.part_length) > _EPS or abs(p.width - p.part_width) > _EPS:
                out.append(
                    Violation(
                        "geometry",
                        where,
                        f"part {p.instance.part_name!r} recorded {p.length:.3f}x{p.width:.3f} "
                        f"but its footprint for rotated={p.rotated} is "
                        f"{p.part_length:.3f}x{p.part_width:.3f}",
                    )
                )
        placements = sheet.placements
        for i in range(len(placements)):
            for j in range(i + 1, len(placements)):
                a, b = placements[i], placements[j]
                if _overlaps(a, b):
                    out.append(
                        Violation(
                            "overlap",
                            where,
                            f"{a.instance.part_name!r} at ({a.x:.3f},{a.y:.3f}) overlaps "
                            f"{b.instance.part_name!r} at ({b.x:.3f},{b.y:.3f})",
                        )
                    )
                elif guillotine and _kerf_gap_violation(a, b, options.kerf):
                    out.append(
                        Violation(
                            "kerf",
                            where,
                            f"{a.instance.part_name!r} at ({a.x:.3f},{a.y:.3f}) and "
                            f"{b.instance.part_name!r} at ({b.x:.3f},{b.y:.3f}) are closer "
                            f"than kerf {options.kerf:.3f} where a cut must pass",
                        )
                    )
    return out


def _check_accounting(solution: Solution, plan: Plan) -> list[Violation]:
    """Placed + unplaced must partition the plan's instances exactly (by identity)."""
    out: list[Violation] = []
    all_ids = {id(inst) for inst in plan.instances}
    placed = Counter(id(p.instance) for s in solution.sheets for p in s.placements)
    unplaced = Counter(id(u) for u in solution.unplaced)

    def note(msg: str) -> None:
        out.append(Violation("accounting", None, msg))

    dup_placed = sum(1 for n in placed.values() if n > 1)
    if dup_placed:
        note(f"{dup_placed} instance(s) placed more than once")
    dup_unplaced = sum(1 for n in unplaced.values() if n > 1)
    if dup_unplaced:
        note(f"{dup_unplaced} instance(s) reported unplaced more than once")
    both = set(placed) & set(unplaced)
    if both:
        note(f"{len(both)} instance(s) both placed and unplaced")
    accounted = set(placed) | set(unplaced)
    missing = all_ids - accounted
    if missing:
        note(f"{len(missing)} instance(s) neither placed nor reported unplaced (silently dropped)")
    invented = accounted - all_ids
    if invented:
        note(f"{len(invented)} placed/unplaced instance(s) are not from this plan")
    return out


def _check_inventory(solution: Solution, plan: Plan) -> list[Violation]:
    """No stock used more times than its ``quantity``; no unknown stock id."""
    out: list[Violation] = []
    for stock_id, n in Counter(s.stock_id for s in solution.sheets).items():
        stock = plan.stocks.get(stock_id)
        if stock is None:
            out.append(Violation("inventory", None, f"sheet uses unknown stock id {stock_id!r}"))
        elif n > stock.quantity:
            out.append(
                Violation(
                    "inventory",
                    None,
                    f"stock {stock_id!r} used {n} times but only {stock.quantity} available",
                )
            )
    return out


def _check_guillotine(solution: Solution, options: Options) -> list[Violation]:
    """For ``cut_method="guillotine"``, every sheet must decompose into a cut tree."""
    if options.cut_method != "guillotine":
        return []
    out: list[Violation] = []
    for sheet in solution.sheets:
        try:
            build_cut_tree(sheet)
        except NonGuillotinableError as e:
            out.append(Violation("guillotine", f"{sheet.stock_id}#{sheet.index}", str(e)))
    return out


def _check_grain(solution: Solution, plan: Plan, options: Options) -> list[Violation]:
    """For ``respect_grain``, every grained part must sit in its required
    orientation: a part whose grain matches the stock grain stays unrotated, one
    whose grain runs the other way must be rotated 90°. Square parts are exempt
    (orientation is geometrically meaningless)."""
    if not options.respect_grain:
        return []
    out: list[Violation] = []
    for sheet in solution.sheets:
        stock = plan.stocks.get(sheet.stock_id)
        stock_grain = stock.grain if stock else None
        for p in sheet.placements:
            inst = p.instance
            required = lock_rotation(inst, stock_grain)
            if required is None or abs(inst.length - inst.width) <= _EPS:
                continue
            if p.rotated != required:
                out.append(
                    Violation(
                        "grain",
                        f"{sheet.stock_id}#{sheet.index}",
                        f"part {inst.part_name!r} (grain={inst.grain}) on stock "
                        f"grain={stock_grain!r}: rotated={p.rotated}, "
                        f"required rotated={required}",
                    )
                )
    return out


def _check_lower_bound(solution: Solution) -> list[Violation]:
    """A reported bound must be a non-negative int not exceeding the sheet count."""
    lb = solution.lower_bound
    if lb is None:
        return []
    if lb < 0:
        return [Violation("bound", None, f"negative lower_bound {lb}")]
    if lb > solution.sheets_used:
        return [
            Violation(
                "bound",
                None,
                f"lower_bound {lb} exceeds achieved sheet count {solution.sheets_used} "
                "(an unsound bound that would falsely report a gap or worse)",
            )
        ]
    return []


def validate_solution(solution: Solution, plan: Plan, options: Options) -> list[Violation]:
    """Return every feasibility invariant ``solution`` breaks (``[]`` if valid).

    Checks:

    * **bounds** -- every placement lies inside its sheet's usable area;
    * **geometry** -- the recorded footprint matches the part's true size for
      its rotation flag (re-derived from the instance);
    * **overlap** -- no two placements on a sheet overlap;
    * **kerf** -- adjacent guillotine parts are at least ``kerf`` apart where a
      cut must pass;
    * **accounting** -- placed and unplaced instances partition the plan's
      instances exactly (none missing, duplicated, or invented), by identity;
    * **inventory** -- no stock is used more times than its ``quantity``;
    * **guillotine** -- for ``cut_method="guillotine"``, every sheet decomposes
      into a guillotine cut tree;
    * **grain** -- for ``respect_grain``, every grained part sits in the
      orientation its grain requires relative to the stock grain;
    * **bound** -- a reported ``lower_bound`` is a non-negative integer not
      exceeding the achieved sheet count.
    """
    return [
        *_check_sheets(solution, options),
        *_check_accounting(solution, plan),
        *_check_inventory(solution, plan),
        *_check_guillotine(solution, options),
        *_check_grain(solution, plan, options),
        *_check_lower_bound(solution),
    ]


def assert_valid_solution(solution: Solution, plan: Plan, options: Options) -> None:
    """Raise :class:`InvalidSolutionError` if ``solution`` breaks any invariant."""
    violations = validate_solution(solution, plan, options)
    if violations:
        listed = "\n  - ".join(str(v) for v in violations)
        raise InvalidSolutionError(
            f"strategy {solution.strategy!r} produced an infeasible solution:\n  - {listed}"
        )
