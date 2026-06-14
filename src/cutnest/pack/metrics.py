"""Solution-level metrics used by the lex-rank strategy picker.

The CLI runs every strategy implemented for the project's ``cut_method``
and ranks the resulting solutions by
``(sheets_used, -part_fit_count, -largest_reusable_offcut_area)``.

Each metric here scores a single solution against the project so the
orchestrator can sort cheaply. Keeping them in one module makes the
ranking key trivially auditable: if you want to change how the system
breaks ties, this is the only file to edit.
"""

from __future__ import annotations

from dataclasses import dataclass

from cutnest.model import Grain, Options, Project
from cutnest.pack.base import Solution
from cutnest.pack.cut_tree import (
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


def lex_rank_key(solution: Solution, project: Project, options: Options) -> tuple[int, int, float]:
    """Lex-rank key for ``sorted()``: smaller is better.

    Tuple is ``(sheets_used, -part_fit_count, -largest_reusable_area)``
    -- negating the latter two so a single ascending sort puts the
    best candidate first. Equal tuples preserve the caller's
    insertion order under Python's stable sort.
    """
    return (
        solution.sheets_used,
        -part_fit_count(solution, project, options),
        -largest_reusable_offcut_area(solution, options),
    )
