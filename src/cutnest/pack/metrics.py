"""Solution-level metrics used by the strategy picker.

The CLI runs every strategy implemented for the project's ``cut_method``
and ranks the resulting solutions. Sheet count (or cost) is always the
primary key. At equal sheet count the *total* waste area is fixed (same
parts, same sheets), so the only economic lever left is the **shape** of
the leftover. Both objectives therefore share a lead consolidation key:

1. **reusable value** (:func:`reusable_value`) -- every offcut's area
   scaled by a reusability factor ``f in [0, 1]``: ``0`` for slivers below
   ``min_reusable_side``, rising toward ``1`` for big, square-ish pieces.
   Summing the *weighted* area means the ranking neither over-rewards many
   marginal strips (low ``f``) nor ignores total area for one photogenic
   big piece (it sums) -- a near-full recovered sheet wins naturally
   (``f ~ 1`` times a huge area). It's a deliberately simple, demand-free
   heuristic; the curve constants are tunable and ``f`` can later be
   replaced by a job-history demand estimate.
2. **single largest reusable offcut** -- a deterministic tiebreaker when
   the weighted values match, since one big piece is a strict superset of
   many small ones.

The objectives then differ only in the tail, selected with
``--objective`` / ``options.objective`` via :func:`rank_key_for`:

* :func:`ease_rank_key`  -- ``(sheets, -reuse_value, -largest, ops, cuts, len)``
* :func:`yield_rank_key` -- ``(sheets, -reuse_value, -largest, -fit)``

Consolidation sits above the cut-ease terms on purpose: recovering usable
material is worth far more than shaving a handful of saw setups.
``part_fit_count`` is deliberately the *lowest*-priority key -- it counts
(template x offcut) pairs, so it rewards many small fragments over one
big piece, the opposite of what a material-cost-conscious shop wants.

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
from collections.abc import Callable
from dataclasses import dataclass

from cutnest.model import Grain, Objective, Options, Project, Stock
from cutnest.pack.base import Solution
from cutnest.pack.cut_tree import (
    NonGuillotinableError,
    count_cuts_per_sheet,
    count_operations_per_sheet,
    largest_offcut_per_sheet,
    recoverable_offcuts_per_sheet,
    total_cut_length_per_sheet,
)

# A rank key turns a solution into a sortable tuple (smaller is better).
# All keys keep sheets/cost primary; they differ only in the secondary
# (objective-specific) tiebreak terms, so the tuple lengths can vary.
RankKey = Callable[[Solution, Project, Options], tuple[float, ...]]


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


def _primary_cost_or_sheets(solution: Solution, project: Project) -> float:
    """Primary rank value: total cost when stock is priced, else sheet count.

    Per the architecture (docs/optimizer-architecture.md §4.4), sheet count is
    primary *unless* every stock is priced, in which case **cost** is the true
    objective -- a plan with more cheap sheets can be strictly cheaper than one
    with fewer expensive sheets, and ranking on sheets alone would pick the
    pricier plan. The choice is derived from the project's stock table, so it is
    identical for every candidate in a run and the rank tuples stay comparable
    (all-cost or all-sheets, never mixed).
    """
    if project.stock and all(s.cost is not None for s in project.stock.values()):
        cost = solution.total_cost(project.stock)
        if cost is not None:
            return cost
    return float(solution.sheets_used)


def yield_rank_key(
    solution: Solution, project: Project, options: Options
) -> tuple[float, ...]:
    """Yield-objective rank key for ``sorted()``: smaller is better.

    Tuple is ``(primary, -reuse_value, -largest_reusable, -fit)`` where
    ``primary`` is total cost when stock is priced, else sheet count
    -- the trailing terms negated so a single ascending sort puts the
    best candidate first. Sheet count stays primary (at equal sheets the
    placed area is identical, so material "yield" can only differ in the
    *shape* of the leftover); the lead consolidation key is the
    reusability-weighted offcut value (:func:`reusable_value`); the single
    largest piece breaks weighted-value ties; ``part_fit_count`` is only
    the final, lowest-priority tiebreaker because it rewards fragmentation
    (see module docstring). Equal tuples preserve the caller's insertion
    order under Python's stable sort.

    Selected by ``objective="yield"`` / ``--objective yield``. Crash-safe:
    a non-reconstructable layout sorts last among same-primary candidates
    (see module docstring).
    """
    primary = _primary_cost_or_sheets(solution, project)
    try:
        value = reusable_value(solution, options)
        area = largest_reusable_offcut_area(solution, options)
        fit = part_fit_count(solution, project, options)
    except NonGuillotinableError:
        return (primary, math.inf, math.inf, math.inf)
    return (primary, -value, -area, -fit)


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
) -> tuple[float, ...]:
    """Default rank key: consolidate waste, then prefer easy cutting.

    Tuple is
    ``(primary, -reuse_value, -largest_reusable_area, total_operations,
       total_cuts, total_cut_length_mm)`` -- smaller is better, where
    ``primary`` is total cost when stock is priced, else sheet count.

    The primary key is never traded for any secondary gain. The next two keys
    are the consolidation signals shared
    with :func:`yield_rank_key` -- the reusability-weighted offcut value
    (:func:`reusable_value`), then the single largest piece as a tiebreaker
    -- because recovering usable material is worth far more than the
    saw-time the ease terms measure. Only when consolidation ties do the
    cut-ease terms decide: fewer operations, then fewer cuts, then less
    saw travel.

    Operations is the structural-easiness signal that distinguishes
    shelf-shaped layouts from deep guillotine layouts even when they
    tie on cut count. It sits above raw cut count because setup time
    dominates cut time at every human-operated saw.

    Use case: the default objective for a track-saw shop that cares about
    both reclaiming material and keeping the job quick at the saw. Pass
    ``--objective yield`` to push reusable-scrap signals harder instead.
    Crash-safe: a non-reconstructable layout sorts last among same-primary
    candidates.
    """
    primary = _primary_cost_or_sheets(solution, project)
    try:
        value = reusable_value(solution, options)
        area = largest_reusable_offcut_area(solution, options)
        ops = total_operations_count(solution, options)
        cuts = total_cuts_count(solution, options)
        length = total_cut_length_mm(solution, options)
    except NonGuillotinableError:
        return (primary, math.inf, math.inf, math.inf, math.inf, math.inf)
    return (primary, -value, -area, ops, cuts, length)


# Maps the secondary optimization objective to its rank key. Sheet count
# (or cost) is always the primary key inside each; the objective only
# decides how sheet-count ties are broken. This is the single place the
# orchestrator consults to turn ``options.objective`` into a sort key --
# add a new objective here and in :data:`cutnest.model.Objective`.
_RANK_KEYS: dict[Objective, RankKey] = {
    "ease": ease_rank_key,
    "yield": yield_rank_key,
    "sequential": ease_rank_key,  # single candidate; key is a no-op tiebreaker
}


def rank_key_for(objective: Objective) -> RankKey:
    """Return the rank key function for the given secondary objective."""
    return _RANK_KEYS[objective]


def free_rank_key(solution: Solution, project: Project, options: Options) -> tuple[float, ...]:
    """Rank key for ``free`` (non-guillotine / CNC) layouts: the primary only.

    The ease and yield secondary metrics are built on the guillotine cut tree,
    which a free nest has no equivalent of, so for ``cut_method="free"`` the
    only meaningful key is the primary one -- total cost when stock is priced,
    else fewest sheets. (A free-specific secondary, e.g. largest maximal empty
    rectangle, is a future refinement; see docs/optimizer-architecture.md.)
    """
    del options
    return (_primary_cost_or_sheets(solution, project),)
