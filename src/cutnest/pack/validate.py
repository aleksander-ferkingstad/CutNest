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
from cutnest.pack.base import Placement, Solution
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
    ``accounting``, ``inventory``, ``guillotine``, ``bound``); ``where`` names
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


def validate_solution(solution: Solution, plan: Plan, options: Options) -> list[Violation]:
    """Return every feasibility invariant ``solution`` breaks (``[]`` if valid).

    Checks, in order:

    * **bounds** -- every placement lies inside its sheet's usable area;
    * **overlap** -- no two placements on a sheet overlap (kerf-exclusive);
    * **accounting** -- the placed and unplaced instances partition the plan's
      instances exactly (none missing, duplicated, or invented), by identity;
    * **inventory** -- no stock is used more times than its ``quantity``;
    * **guillotine** -- for ``cut_method="guillotine"``, every sheet decomposes
      into a guillotine cut tree;
    * **bound** -- a reported ``lower_bound`` is a non-negative integer not
      exceeding the achieved sheet count (a valid bound never claims more
      sheets are needed than were used).
    """
    violations: list[Violation] = []

    # --- bounds + overlap (per sheet) --------------------------------------
    for sheet in solution.sheets:
        where = f"{sheet.stock_id}#{sheet.index}"
        for p in sheet.placements:
            if (
                p.x < -_EPS
                or p.y < -_EPS
                or p.x + p.length > sheet.length + _EPS
                or p.y + p.width > sheet.width + _EPS
            ):
                violations.append(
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
            if (
                abs(p.length - p.part_length) > _EPS
                or abs(p.width - p.part_width) > _EPS
            ):
                violations.append(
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
                if _overlaps(placements[i], placements[j]):
                    a, b = placements[i], placements[j]
                    violations.append(
                        Violation(
                            "overlap",
                            where,
                            f"{a.instance.part_name!r} at ({a.x:.3f},{a.y:.3f}) overlaps "
                            f"{b.instance.part_name!r} at ({b.x:.3f},{b.y:.3f})",
                        )
                    )

    # --- accounting (by identity) ------------------------------------------
    all_ids = {id(inst) for inst in plan.instances}
    placed_counts = Counter(id(p.instance) for s in solution.sheets for p in s.placements)
    unplaced_counts = Counter(id(u) for u in solution.unplaced)

    duplicated = [pid for pid, n in placed_counts.items() if n > 1]
    if duplicated:
        violations.append(
            Violation("accounting", None, f"{len(duplicated)} instance(s) placed more than once")
        )
    dup_unplaced = [pid for pid, n in unplaced_counts.items() if n > 1]
    if dup_unplaced:
        violations.append(
            Violation(
                "accounting",
                None,
                f"{len(dup_unplaced)} instance(s) reported unplaced more than once",
            )
        )
    both = set(placed_counts) & set(unplaced_counts)
    if both:
        violations.append(
            Violation("accounting", None, f"{len(both)} instance(s) both placed and unplaced")
        )
    accounted = set(placed_counts) | set(unplaced_counts)
    missing = all_ids - accounted
    if missing:
        violations.append(
            Violation(
                "accounting",
                None,
                f"{len(missing)} instance(s) neither placed nor reported unplaced "
                "(silently dropped)",
            )
        )
    invented = accounted - all_ids
    if invented:
        violations.append(
            Violation(
                "accounting",
                None,
                f"{len(invented)} placed/unplaced instance(s) are not from this plan",
            )
        )

    # --- inventory ---------------------------------------------------------
    used = Counter(s.stock_id for s in solution.sheets)
    for stock_id, n in used.items():
        stock = plan.stocks.get(stock_id)
        if stock is None:
            violations.append(
                Violation("inventory", None, f"sheet uses unknown stock id {stock_id!r}")
            )
        elif n > stock.quantity:
            violations.append(
                Violation(
                    "inventory",
                    None,
                    f"stock {stock_id!r} used {n} times but only {stock.quantity} available",
                )
            )

    # --- guillotine decomposability ----------------------------------------
    if options.cut_method == "guillotine":
        for sheet in solution.sheets:
            try:
                build_cut_tree(sheet)
            except NonGuillotinableError as e:
                violations.append(
                    Violation("guillotine", f"{sheet.stock_id}#{sheet.index}", str(e))
                )

    # --- lower-bound soundness ---------------------------------------------
    lb = solution.lower_bound
    if lb is not None:
        if lb < 0:
            violations.append(Violation("bound", None, f"negative lower_bound {lb}"))
        elif lb > solution.sheets_used:
            violations.append(
                Violation(
                    "bound",
                    None,
                    f"lower_bound {lb} exceeds achieved sheet count {solution.sheets_used} "
                    "(an unsound bound that would falsely report a gap or worse)",
                )
            )

    return violations


def assert_valid_solution(solution: Solution, plan: Plan, options: Options) -> None:
    """Raise :class:`InvalidSolutionError` if ``solution`` breaks any invariant."""
    violations = validate_solution(solution, plan, options)
    if violations:
        listed = "\n  - ".join(str(v) for v in violations)
        raise InvalidSolutionError(
            f"strategy {solution.strategy!r} produced an infeasible solution:\n  - {listed}"
        )
