"""Solution-level metrics, reported in the CLI summary and the PDF.

The packing engine (PackingSolver) minimizes sheet count / cost with
leftover consolidation directly, so CutNest no longer ranks a pool of
strategies. These functions are now purely **descriptive** -- they
characterise the chosen layout's recoverable scrap for the result report:

* :func:`reusable_value` -- every offcut's area scaled by a reusability
  factor ``f in [0, 1]`` (``0`` below ``min_reusable_side``, rising toward
  ``1`` for big square-ish pieces); a near-full recovered sheet scores high.
* :func:`largest_reusable_offcut_area` / :func:`total_reusable_offcut_area`
  -- the single biggest and the total recoverable scrap area.
* :func:`part_fit_count` -- how many project part shapes fit the leftovers.
* :func:`reusable_cost_savings` -- the priced value of recoverable scrap.
* :func:`total_cuts_count` -- guillotine saw passes (a workflow-cost signal).

All are read off the guillotine cut tree; they apply only to guillotine
layouts (the cut method the engine serves today).
"""

from __future__ import annotations

from dataclasses import dataclass

from cutnest.model import Grain, Options, Project, Stock
from cutnest.pack.base import Solution
from cutnest.pack.cut_tree import (
    NonGuillotinableError,
    count_cuts_per_sheet,
    largest_offcut_per_sheet,
    recoverable_offcuts_per_sheet,
)


@dataclass(frozen=True)
class _Template:
    """A unique part shape: post-oversize dimensions plus optional grain.

    Dimensions match what the packer sees (raw part + 2 * oversize on
    each axis) so the fit check answers the practical question "could
    the saw actually produce this part from this offcut?" rather than
    a nominal-dimension approximation.
    """

    length: float
    width: float
    grain: Grain | None


def _unique_templates(project: Project) -> list[_Template]:
    """Distinct (length, width, grain) tuples across all assemblies.

    Two parts with identical shape and grain count once -- the metric
    is "how many distinct shapes could be cut from the leftovers", not
    "how many parts could be cut". A project with 10 copies of one
    door is no more or less reusable-scrap-friendly than a project
    with 1.
    """
    seen: set[_Template] = set()
    out: list[_Template] = []
    for asm in project.assembly.values():
        for part in asm.parts:
            ol = part.oversize.length if part.oversize else 0.0
            ow = part.oversize.width if part.oversize else 0.0
            tmpl = _Template(part.length + 2 * ol, part.width + 2 * ow, part.grain)
            if tmpl not in seen:
                seen.add(tmpl)
                out.append(tmpl)
    return out


def _template_fits(
    tmpl: _Template,
    offcut_length: float,
    offcut_width: float,
    stock_grain: Grain | None,
    options: Options,
) -> bool:
    """Can ``tmpl`` be cut from a rectangle of (offcut_length, offcut_width)?

    Honours ``options.allow_rotation`` and -- when ``options.respect_grain``
    is on and the template has a declared grain -- aligns the template's
    grain with the parent stock's grain. Stocks with no declared grain
    are treated as ``"length"``, matching the convention in
    :func:`cutnest.pack.base.lock_rotation`.
    """
    upright_ok = True
    rotated_ok = options.allow_rotation
    if options.respect_grain and tmpl.grain is not None:
        effective = stock_grain or "length"
        if tmpl.grain == effective:
            # Template's grain already runs along its own length, which
            # lands along the stock's length when placed upright.
            # Rotated would misalign, so forbid rotation.
            rotated_ok = False
        else:
            # Template's grain runs along its own width; only a rotated
            # placement aligns it with the stock's length. Grain lock
            # overrides ``allow_rotation`` here -- the packer always rotates
            # to honour grain (see ``base.lock_rotation`` / ``cuts._orientations``)
            # -- so the fit check must allow rotation too, else it would
            # under-count offcuts the saw could actually use.
            upright_ok = False
            rotated_ok = True
    if upright_ok and tmpl.length <= offcut_length and tmpl.width <= offcut_width:
        return True
    return rotated_ok and tmpl.width <= offcut_length and tmpl.length <= offcut_width


def part_fit_count(solution: Solution, project: Project, options: Options) -> int:
    """How many (part_template, recoverable_offcut) pairs admit a fit.

    For every unique part template in the project, count the number of
    recoverable offcuts (filtered by ``min_reusable_side`` /
    ``max_reusable_side``) it could be cut from -- honouring rotation
    and grain. Sum across all templates.

    Use as the secondary lex-rank key after ``sheets_used``: when two
    layouts tie on sheets, prefer the one whose leftovers cover more
    of the project's part variety. The project's *next* job is likely
    to draw from the same template set, so scrap shaped like a
    template is more valuable than scrap of arbitrary geometry.

    The count is symmetric in template/offcut count: a project with 10
    templates and 3 offcuts can score up to 30; a project with 3
    templates and 10 offcuts can also score up to 30. Both regimes
    are equally good when the metric saturates.
    """
    templates = _unique_templates(project)
    if not templates:
        return 0
    count = 0
    for sheet, regions in recoverable_offcuts_per_sheet(
        solution.sheets,
        min_side=options.min_reusable_side,
        max_side=options.max_reusable_side,
    ):
        stock = project.stock.get(sheet.stock_id)
        stock_grain: Grain | None = stock.grain if stock is not None else None
        for region in regions:
            for tmpl in templates:
                if _template_fits(tmpl, region.length, region.width, stock_grain, options):
                    count += 1
    return count


def largest_reusable_offcut_area(solution: Solution, options: Options) -> float:
    """Area (mm^2) of the biggest recoverable offcut, or 0.0 if none.

    The **consolidation** signal and the second lex-rank key (after
    ``sheets_used``) in *both* objectives: when sheet count ties, prefer
    the layout that concentrates its waste into the single biggest piece
    of usable scrap. A near-full recovered sheet scores highest here,
    which is exactly the economically valuable outcome.
    """
    best = 0.0
    for _, region in largest_offcut_per_sheet(
        solution.sheets,
        min_side=options.min_reusable_side,
        max_side=options.max_reusable_side,
    ):
        if region is not None and region.area > best:
            best = region.area
    return best


def total_reusable_offcut_area(solution: Solution, options: Options) -> float:
    """Total area (mm^2) of *all* recoverable offcuts across the solution.

    Yield-objective tiebreaker after the single-largest-piece key: with
    the biggest piece tied, prefer the layout that keeps the most total
    material in reusable (above ``min_reusable_side``) pieces rather than
    bleeding it away as sub-threshold slivers. At equal sheet count the
    raw waste area is fixed, so a higher total here means deeper
    consolidation, not less cutting.
    """
    total = 0.0
    for _, regions in recoverable_offcuts_per_sheet(
        solution.sheets,
        min_side=options.min_reusable_side,
        max_side=options.max_reusable_side,
    ):
        for region in regions:
            total += region.area
    return total


def reusable_cost_savings(
    solution: Solution, stocks: dict[str, Stock], options: Options
) -> float | None:
    """Cost value (same currency as ``Stock.cost``) of recoverable offcuts.

    Returns ``None`` when any stock used in the solution has no cost, or when
    the layout is non-guillotine (no cut-tree offcut analysis available).
    Returns ``0.0`` when no offcuts qualify as reusable.
    """
    reusable_by_stock: dict[str, float] = {}
    try:
        for sheet, regions in recoverable_offcuts_per_sheet(
            solution.sheets,
            min_side=options.min_reusable_side,
            max_side=options.max_reusable_side,
        ):
            for region in regions:
                reusable_by_stock[sheet.stock_id] = (
                    reusable_by_stock.get(sheet.stock_id, 0.0) + region.area
                )
    except NonGuillotinableError:
        return None

    if not reusable_by_stock:
        return 0.0

    total_area_by_stock: dict[str, float] = {}
    for sheet in solution.sheets:
        total_area_by_stock[sheet.stock_id] = (
            total_area_by_stock.get(sheet.stock_id, 0.0) + sheet.total_area
        )
    sheets_per_stock = solution.sheets_per_stock()

    savings = 0.0
    for stock_id, reusable_area in reusable_by_stock.items():
        stock = stocks.get(stock_id)
        if stock is None or stock.cost is None:
            return None
        total_area = total_area_by_stock.get(stock_id, 0.0)
        n_sheets = sheets_per_stock.get(stock_id, 0)
        if total_area > 0:
            total_stock_cost = stock.cost * n_sheets
            savings += total_stock_cost * (reusable_area / total_area)

    return savings


# Reusability weighting for `reusable_value` (see module docstring). An
# offcut's value is its area times f = size_factor * aspect_factor, both in
# [0, 1]:
#   size_factor ramps 0 -> 1 over [min_reusable_side, min_reusable_side + RAMP],
#     so a piece reaches full size-credit RAMP mm above the floor;
#   aspect_factor decays as the piece gets thinner (long/short ratio).
# A deliberately simple, demand-free curve -- tune these two constants, or
# (later) swap f for a job-history demand estimate. With RAMP -> 0 and K = 0
# this degenerates to a binary gate (plain usable-area total).
_REUSE_RAMP_MM = 300.0
_REUSE_ASPECT_K = 0.2


def _reuse_factor(short_side: float, long_side: float, floor: float) -> float:
    """Reusability weight ``f in [0, 1]`` for one offcut. See module docstring."""
    size = 0.0 if short_side <= floor else min(1.0, (short_side - floor) / _REUSE_RAMP_MM)
    aspect = long_side / short_side if short_side > 0 else 1.0
    aspect_factor = 1.0 / (1.0 + _REUSE_ASPECT_K * (aspect - 1.0))
    return size * aspect_factor


def reusable_value(solution: Solution, options: Options) -> float:
    """Reusability-weighted offcut value -- the lead consolidation rank key.

    Sums ``area * f`` over every recoverable offcut, where ``f`` (see
    :func:`_reuse_factor`) discounts thin or barely-above-floor pieces and
    saturates at 1 for big square-ish ones. The result is an mm^2-scaled
    *score*, not a raw area: it is meaningful only for comparing layouts that
    tie on sheet count, which is exactly how the rank keys use it. Maximised
    (negated in the key tuples so a single ascending sort wins).
    """
    floor = options.min_reusable_side
    total = 0.0
    for _, regions in recoverable_offcuts_per_sheet(
        solution.sheets,
        min_side=options.min_reusable_side,
        max_side=options.max_reusable_side,
    ):
        for region in regions:
            short = min(region.length, region.width)
            long_side = max(region.length, region.width)
            total += region.area * _reuse_factor(short, long_side, floor)
    return total


def total_cuts_count(solution: Solution, options: Options) -> int:
    """Sum of saw passes (guillotine cuts) across all sheets, kerf-sliver
    discounted. Reported in the CLI summary as a workflow-cost signal;
    ``options.kerf`` is passed through so the count reflects real passes."""
    return sum(c for _, c in count_cuts_per_sheet(solution.sheets, kerf=options.kerf))
