"""Solution-level metrics used by the strategy picker.

The CLI runs every strategy implemented for the project's ``cut_method``
and ranks the resulting solutions. Sheet count is always the primary
key; ties are broken either by *ease* of cutting (the default) or by
*reuse* of the leftover scrap, selected with ``--tiebreak``:

* :func:`ease_rank_key` -- ``(sheets, operations, cuts, cut_length, ...)``
* :func:`reuse_rank_key` -- ``(sheets, -part_fit_count, -largest_reusable)``

Each metric here scores a single solution against the project so the
orchestrator can sort cheaply. Keeping them in one module makes the
ranking keys trivially auditable: if you want to change how the system
breaks ties, this is the only file to edit.

The two rank keys are crash-safe: a layout the guillotine cut tree
cannot reconstruct (``NonGuillotinableError``) sorts *after* every
well-formed candidate with the same sheet count, rather than aborting
the whole run. The shipped strategy pool never produces such a layout,
but the guard keeps an experimental strategy from taking down the CLI.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from cutnest.model import Grain, Options, Project
from cutnest.pack.base import Solution
from cutnest.pack.cut_tree import (
    NonGuillotinableError,
    count_cuts_per_sheet,
    count_operations_per_sheet,
    largest_offcut_per_sheet,
    recoverable_offcuts_per_sheet,
    total_cut_length_per_sheet,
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
            # placement aligns it with the stock's length.
            upright_ok = False
            if not options.allow_rotation:
                return False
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

    Tertiary lex-rank key after ``sheets_used`` and ``part_fit_count``:
    when both higher keys tie, prefer the layout that leaves the
    single biggest piece of usable scrap.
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


def reuse_rank_key(
    solution: Solution, project: Project, options: Options
) -> tuple[int, float, float]:
    """Reuse-tiebreak rank key for ``sorted()``: smaller is better.

    Tuple is ``(sheets_used, -part_fit_count, -largest_reusable_area)``
    -- negating the latter two so a single ascending sort puts the
    best candidate first. Sheet count stays primary; ties prefer the
    layout whose leftovers cover more of the project's part variety,
    then the one with the biggest single reusable offcut. Equal tuples
    preserve the caller's insertion order under Python's stable sort.

    Pair with ``--tiebreak reuse``. Crash-safe: a non-reconstructable
    layout sorts last among same-sheet candidates (see module docstring).
    """
    sheets = solution.sheets_used
    try:
        fit = part_fit_count(solution, project, options)
        area = largest_reusable_offcut_area(solution, options)
    except NonGuillotinableError:
        return (sheets, math.inf, math.inf)
    return (sheets, -fit, -area)


def total_cuts_count(solution: Solution, options: Options) -> int:
    """Sum of saw passes across all sheets, kerf-sliver discounted.

    Second ease-tiebreaker in :func:`ease_rank_key` after sheet count
    and setup operations: when two layouts tie on sheets and ops, the
    one with fewer physical cuts wins. ``options.kerf`` is passed
    through so the count reflects real saw passes rather than
    tree-node bookkeeping.
    """
    return sum(c for _, c in count_cuts_per_sheet(solution.sheets, kerf=options.kerf))


def total_operations_count(solution: Solution, options: Options) -> int:
    """Sum of distinct setup operations across all sheets.

    First ease-tiebreaker in :func:`ease_rank_key` after sheet count.
    An *operation* is a maximal subtree of the guillotine cut tree
    whose internal cuts all share an axis -- physically, one fence
    setup followed by one or more parallel rips. Setup time dominates
    cut time on every human-operated saw, so operations is the
    strongest operator-effort signal we have.

    Ordering choice: operations sits *above* :func:`total_cuts_count`
    in the ease key because a shelf layout with 30 cuts and 5
    operations is much easier at the saw than a deep guillotine
    layout with 25 cuts and 12 operations, even though the latter
    has fewer cuts. ``options.kerf`` is forwarded so kerf-thin
    sliver peels don't fake up phantom operations.
    """
    return sum(ops for _, ops in count_operations_per_sheet(solution.sheets, kerf=options.kerf))


def total_cut_length_mm(solution: Solution, options: Options) -> float:
    """Sum of saw travel (mm) across all sheets, kerf-sliver discounted.

    Third ease-tiebreaker in :func:`ease_rank_key`. Two layouts can
    tie on cut count but differ in travel: a layout that rips the
    full sheet length to make strips first costs less saw travel
    than one that interleaves short crosscuts with long rips, even
    when the cut count is identical.
    """
    return sum(
        length for _, length in total_cut_length_per_sheet(solution.sheets, kerf=options.kerf)
    )


def ease_rank_key(
    solution: Solution, project: Project, options: Options
) -> tuple[int, float, float, float, float, float]:
    """Default rank key: prioritises ease of cutting over scrap shape.

    Tuple is
    ``(sheets_used, total_operations, total_cuts, total_cut_length_mm,
       -part_fit_count, -largest_reusable_area)`` -- smaller is better.

    Sheet count stays the primary key: this never trades material for
    cut-ease. It only changes how ties on sheets are broken, swapping
    in (fewer operations, fewer cuts, less saw travel) ahead of the
    scrap-shape signals.

    Operations is the structural-easiness signal that distinguishes
    shelf-shaped layouts from deep guillotine layouts even when they
    tie on cut count. It sits above raw cut count because setup time
    dominates cut time at every human-operated saw.

    Use case: when several strategies pack onto the same number of
    sheets, the operator usually prefers the layout that's faster and
    less error-prone at the saw. This is the default; pass
    ``--tiebreak reuse`` for the scrap-reuse key instead. Crash-safe:
    a non-reconstructable layout sorts last among same-sheet candidates.
    """
    sheets = solution.sheets_used
    try:
        ops = total_operations_count(solution, options)
        cuts = total_cuts_count(solution, options)
        length = total_cut_length_mm(solution, options)
        fit = part_fit_count(solution, project, options)
        area = largest_reusable_offcut_area(solution, options)
    except NonGuillotinableError:
        return (sheets, math.inf, math.inf, math.inf, math.inf, math.inf)
    return (sheets, ops, cuts, length, -fit, -area)
