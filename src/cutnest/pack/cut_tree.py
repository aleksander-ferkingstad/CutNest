"""Recover a guillotine cut tree from a packed sheet.

A guillotine cut tree is the binary tree of saw cuts that turns a
sheet into its placements and offcuts. Internal nodes are cuts (each
splitting some region into two), and leaves are either parts
(``PartLeaf``) or empty waste regions (``EmptyLeaf``).

This module is a pure data structure plus a recovery algorithm — it
neither rearranges placements nor changes packer behaviour. It exists
so downstream code can:

* render the cuts in execution order in the PDF
  (``feat/pdf-cut-sequence``);
* score the *reachable* offcut — the actual leaf empty regions — as
  opposed to the naive ``1 - parts_area / sheet_area``
  (``feat/metric-recoverable-scrap``).

The shipped strategy pool produces guillotinable layouts by
construction (``cuts`` is shelf-based; ``waste`` and the curated
``rect-*`` variants use guillotine-safe rectpack algorithms), so the
recovery succeeds on every ranked candidate. If it ever doesn't, the
algorithm raises :class:`NonGuillotinableError`; the rank keys in
:mod:`cutnest.pack.metrics` catch it and sort the offending candidate
last rather than aborting the run, so an experimental strategy that
emits a non-guillotine layout can't take down the CLI.

The recovery is *shape-aware*: at every step it prefers to peel any
empty margin that spans the entire current region before splitting
between parts, and among competing margins it picks the one that
yields the largest empty leaf. This biases the tree toward fewer,
longer cuts and fewer, larger offcuts — which is what you want both
at the saw (fewer passes, more accurate full-sheet rips) and at the
offcut rack (one big reusable rectangle beats N small slivers of the
same total area).

Kerf handling is intentionally minimal here. Cuts are represented as
infinitely thin lines positioned at a part boundary; the kerf strip
between two adjacent parts ends up as a thin empty leaf attached to
the trailing side of one of them. That's accurate enough for
sequencing and offcut accounting; :func:`count_cuts` takes an
optional ``kerf`` parameter to discount such kerf-thin sliver peels
when reporting "how many saw passes does this layout take?".
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import Literal

from cutnest.pack.base import Placement, Sheet

_EPS = 1e-6

# The four sides of a region that, at the sheet's outer boundary, are true saw
# edges. As the recovery splits the sheet, a side that lands on an internal cut
# face is dropped from this set for the relevant child -- so a thin empty margin
# can be told apart from a between-parts kerf sliver (see ``_is_kerf_sliver_peel``).
_ALL_EDGES: frozenset[str] = frozenset({"left", "right", "top", "bottom"})


class NonGuillotinableError(RuntimeError):
    """Raised when a sheet's placements can't be separated by guillotine cuts."""


@dataclass(frozen=True)
class Region:
    """An axis-aligned rectangle within a sheet's usable area."""

    x: float
    y: float
    length: float  # extent along x
    width: float  # extent along y

    @property
    def area(self) -> float:
        return self.length * self.width

    @property
    def aspect_ratio(self) -> float:
        """Long-side / short-side. 1.0 = square; larger = more sliver-like.

        Cuttability proxy: a 1000x100 strip (ratio 10:1) is much less
        useful than a 500x400 piece (1.25:1) even though the area is
        comparable, because most cabinet parts don't fit a thin sliver.
        """
        long = max(self.length, self.width)
        short = min(self.length, self.width)
        if short <= 0:
            return float("inf")
        return long / short


@dataclass(frozen=True)
class PartLeaf:
    """A leaf containing exactly one placed part filling the region."""

    region: Region
    placement: Placement


@dataclass(frozen=True)
class EmptyLeaf:
    """A leaf containing no part — pure offcut waste."""

    region: Region


@dataclass(frozen=True)
class CutBranch:
    """An internal node: one guillotine cut splitting `region` in two.

    ``axis = "x"`` means a vertical cut at column ``region.x + position``
    (i.e. the cut runs along the y direction). ``axis = "y"`` means a
    horizontal cut at row ``region.y + position``.

    ``first`` is the left/top child, ``second`` the right/bottom child.
    """

    region: Region
    axis: Literal["x", "y"]
    position: float  # offset from region origin along `axis`
    first: CutNode
    second: CutNode
    # True when this branch peels an empty margin lying against a *true sheet
    # edge* (rather than an internal cut face). Such a peel is always a real saw
    # pass, so it is never discounted as a kerf sliver even when it is thin.
    boundary_peel: bool = False


CutNode = CutBranch | PartLeaf | EmptyLeaf


def build_cut_tree(sheet: Sheet) -> CutNode:
    """Recover the guillotine cut tree for a single packed sheet."""
    root = Region(0.0, 0.0, sheet.length, sheet.width)
    return _build(root, list(sheet.placements), _ALL_EDGES)


def iter_leaves(node: CutNode) -> Iterator[CutNode]:
    """Yield the leaves of `node` in depth-first (first-then-second) order."""
    if isinstance(node, CutBranch):
        yield from iter_leaves(node.first)
        yield from iter_leaves(node.second)
    else:
        yield node


def largest_offcut(
    tree: CutNode, *, min_side: float = 0.0, max_side: float | None = None
) -> Region | None:
    """Return the largest empty region in the cut tree, or None if perfectly packed.

    This is the biggest single piece of waste the cutter can save without
    re-stacking offcuts — it falls out naturally from the guillotine cuts
    the saw already has to make. As a "recoverable scrap" signal it
    complements the yield number: a sheet with one big offcut yields more
    reusable material than a sheet with the same total waste fragmented
    across many small pieces, even though both have the same yield %.

    ``min_side`` (mm) filters out offcuts whose *shorter* edge is below
    the threshold — a 1000x10 mm sliver is technically a big offcut but
    not usable for anything, so it shouldn't count as recoverable. The
    short-side test (rather than area) matches the real constraint: any
    woodworking part has a minimum width.

    ``max_side`` (mm, optional) caps the same shorter edge from above:
    pieces big enough to be re-stocked as sheet material rather than
    tracked as scrap. Default ``None`` = no upper bound.

    Note that small kerf-thin slivers between adjacent parts also show up
    as empty leaves; with ``min_side > 0`` they're filtered out, otherwise
    they're simply never the largest so they don't affect the result.
    """
    largest: Region | None = None
    for leaf in iter_leaves(tree):
        if not isinstance(leaf, EmptyLeaf):
            continue
        short = min(leaf.region.length, leaf.region.width)
        if min_side > 0 and short < min_side:
            continue
        if max_side is not None and short > max_side:
            continue
        if largest is None or leaf.region.area > largest.area:
            largest = leaf.region
    return largest


def largest_offcut_per_sheet(
    sheets: Iterable[Sheet],
    *,
    min_side: float = 0.0,
    max_side: float | None = None,
) -> list[tuple[Sheet, Region | None]]:
    """Apply :func:`largest_offcut` to every sheet, preserving input order.

    Builds the cut tree once per sheet. Returns ``(sheet, region | None)``
    pairs so callers can format per-sheet output without having to thread
    the sheet handle through themselves.
    """
    return [
        (sheet, largest_offcut(build_cut_tree(sheet), min_side=min_side, max_side=max_side))
        for sheet in sheets
    ]


def recoverable_offcuts(
    tree: CutNode, *, min_side: float = 0.0, max_side: float | None = None
) -> list[Region]:
    """Every empty leaf in ``tree`` whose short side is within the bounds.

    Complementary to :func:`largest_offcut`: that one returns the single
    biggest reusable rectangle, this one returns *all* of them. Both
    use the same ``min_side`` / ``max_side`` filters so the largest leaf
    is always contained in this list whenever it exists.

    Use cases:

    - Total recoverable scrap area (sum of ``r.area`` across the list)
      as a complement to overall yield -- two layouts with identical
      yield can have very different reusable-scrap totals once kerf
      slivers are filtered out.
    - Recoverable scrap count: fewer, bigger pieces beat many small
      pieces at the offcut rack even when total area is equal.

    Returned in tree-traversal order, which has no shop-floor meaning;
    callers that care about ordering should sort by ``area`` or
    position themselves.
    """
    out: list[Region] = []
    for leaf in iter_leaves(tree):
        if not isinstance(leaf, EmptyLeaf):
            continue
        short = min(leaf.region.length, leaf.region.width)
        if min_side > 0 and short < min_side:
            continue
        if max_side is not None and short > max_side:
            continue
        out.append(leaf.region)
    return out


def recoverable_offcuts_per_sheet(
    sheets: Iterable[Sheet],
    *,
    min_side: float = 0.0,
    max_side: float | None = None,
) -> list[tuple[Sheet, list[Region]]]:
    """Apply :func:`recoverable_offcuts` to every sheet, preserving input order.

    Builds the cut tree once per sheet. Returns ``(sheet, regions)``
    pairs; the inner list is empty for sheets with no offcuts above
    the threshold (perfectly packed sheets, or sheets whose leftovers
    are all kerf slivers).
    """
    return [
        (
            sheet,
            recoverable_offcuts(build_cut_tree(sheet), min_side=min_side, max_side=max_side),
        )
        for sheet in sheets
    ]


def count_cuts(tree: CutNode, *, kerf: float = 0.0) -> int:
    """Count the physical saw passes represented by ``tree``.

    Each ``CutBranch`` in a guillotine cut tree corresponds to a region
    being split in two, but not every branch is a separate saw pass.
    When two parts sit kerf-distance apart, the cut that separates them
    already removes the kerf material; the kerf-thin empty leaf the
    recovery puts on the trailing side of one part is bookkeeping
    rather than a real second pass.

    With ``kerf > 0`` such phantom branches are discounted: a branch
    whose one child is an :class:`EmptyLeaf` no wider than ``kerf``
    along the cut axis doesn't increment the count. The default
    ``kerf=0.0`` preserves the raw tree-node count for callers that
    want it (and for the perfectly-packed and empty-sheet edge cases,
    where there are no phantom branches anyway).

    Returns 0 for sheets that are a single leaf (perfectly filled or
    completely empty), which matches the saw-pass interpretation:
    nothing to cut.
    """
    if not isinstance(tree, CutBranch):
        return 0
    inner = count_cuts(tree.first, kerf=kerf) + count_cuts(tree.second, kerf=kerf)
    if kerf > 0 and _is_kerf_sliver_peel(tree, kerf):
        return inner
    return 1 + inner


def count_cuts_per_sheet(sheets: Iterable[Sheet], *, kerf: float = 0.0) -> list[tuple[Sheet, int]]:
    """Apply :func:`count_cuts` to every sheet, preserving input order.

    Builds the cut tree once per sheet. Returns ``(sheet, count)`` pairs.
    Pass ``kerf`` from the project options to get a true saw-pass count
    (kerf-thin sliver peels between adjacent parts are discounted).
    """
    return [(sheet, count_cuts(build_cut_tree(sheet), kerf=kerf)) for sheet in sheets]


def total_cut_length(tree: CutNode, *, kerf: float = 0.0) -> float:
    """Total saw travel (mm) represented by ``tree``.

    Sums the cut span across every :class:`CutBranch`. For axis ``"x"``
    the cut runs along the y direction so its length is the parent
    region's width; for axis ``"y"`` the length is the parent region's
    length.

    With ``kerf > 0`` the same sliver-peel discount as
    :func:`count_cuts` applies — a branch that just isolates a
    kerf-thin empty sliver doesn't add to the travel because its
    blade pass was already made by the parent separating cut.

    Returns ``0.0`` for sheets that are a single leaf (perfectly
    filled or completely empty), matching :func:`count_cuts`.
    """
    if not isinstance(tree, CutBranch):
        return 0.0
    inner = total_cut_length(tree.first, kerf=kerf) + total_cut_length(tree.second, kerf=kerf)
    if kerf > 0 and _is_kerf_sliver_peel(tree, kerf):
        return inner
    span = tree.region.width if tree.axis == "x" else tree.region.length
    return span + inner


def total_cut_length_per_sheet(
    sheets: Iterable[Sheet], *, kerf: float = 0.0
) -> list[tuple[Sheet, float]]:
    """Apply :func:`total_cut_length` to every sheet, preserving input order.

    Builds the cut tree once per sheet. Returns ``(sheet, length_mm)``
    pairs. Pass ``kerf`` from the project options to discount the
    kerf-thin sliver peels between adjacent parts.
    """
    return [(sheet, total_cut_length(build_cut_tree(sheet), kerf=kerf)) for sheet in sheets]


def count_operations(tree: CutNode, *, kerf: float = 0.0) -> int:
    """Count distinct setup operations needed to execute ``tree``.

    An *operation* is a maximal subtree whose internal cuts all share
    the same axis. Physically: one fence setup followed by one or
    more parallel rip cuts. Concretely we count branches whose axis
    differs from their parent's (the root always starts an operation
    since it has no parent).

    Worked examples:

    * **Strict two-stage shelf.** Root is a y-cut splitting the sheet
      into strips; each strip's internal cuts are all x-cuts. Total
      ops = ``1`` (root + same-axis children) ``+ S`` where ``S`` is
      the number of strips that contain more than one part (each
      such strip flips the axis once when its first within-strip
      cut appears).
    * **Deep n-stage guillotine.** A layout that alternates ``y -> x
      -> y -> x`` along a single root-to-leaf path racks up an
      operation at every flip, easily exceeding the cut count.

    This is the *structural* easiness signal that distinguishes
    shelf-shaped layouts from deep guillotine layouts even when they
    tie on cut count: setup time dominates cut time at every human-
    operated saw, so fewer operations is a stronger preference than
    fewer cuts.

    With ``kerf > 0`` the same sliver-peel discount as
    :func:`count_cuts` applies — a branch that just isolates a
    kerf-thin empty sliver isn't a real saw pass, so it can't be a
    real operation either. The branch is skipped and its surviving
    child inherits the parent's axis for the recursion (so the
    discounted branch doesn't accidentally introduce a phantom flip).

    Returns 0 for sheets that are a single leaf (perfectly filled
    or completely empty), matching :func:`count_cuts`: nothing to
    cut, nothing to set up.
    """
    return _count_operations(tree, parent_axis=None, kerf=kerf)


def count_operations_per_sheet(
    sheets: Iterable[Sheet], *, kerf: float = 0.0
) -> list[tuple[Sheet, int]]:
    """Apply :func:`count_operations` to every sheet, preserving input order.

    Builds the cut tree once per sheet. Returns ``(sheet, ops)`` pairs.
    Pass ``kerf`` from the project options to discount the kerf-thin
    sliver peels that don't represent real saw operations.
    """
    return [(sheet, count_operations(build_cut_tree(sheet), kerf=kerf)) for sheet in sheets]


def _count_operations(tree: CutNode, *, parent_axis: Literal["x", "y"] | None, kerf: float) -> int:
    if not isinstance(tree, CutBranch):
        return 0
    if kerf > 0 and _is_kerf_sliver_peel(tree, kerf):
        # The sliver-peel branch isn't a real saw pass; recurse into
        # the surviving child with the *parent's* axis still in
        # effect so we don't synthesize a flip out of bookkeeping.
        return _count_operations(
            tree.first, parent_axis=parent_axis, kerf=kerf
        ) + _count_operations(tree.second, parent_axis=parent_axis, kerf=kerf)
    new_op = 1 if tree.axis != parent_axis else 0
    return (
        new_op
        + _count_operations(tree.first, parent_axis=tree.axis, kerf=kerf)
        + _count_operations(tree.second, parent_axis=tree.axis, kerf=kerf)
    )


def _is_kerf_sliver_peel(branch: CutBranch, kerf: float) -> bool:
    """True iff the branch just isolates a kerf-thin empty sliver *between parts*.

    Such a branch represents the trailing-side kerf strip after a separating
    cut, not a fresh saw pass — the parent cut's own blade removed that
    material. A thin empty margin against a true *sheet edge* is excluded: with
    no neighbour on the far side, isolating it is a genuine rip, so
    ``boundary_peel`` branches are never discounted no matter how thin.
    """
    if branch.boundary_peel:
        return False
    threshold = kerf + _EPS
    for child in (branch.first, branch.second):
        if not isinstance(child, EmptyLeaf):
            continue
        extent = child.region.length if branch.axis == "x" else child.region.width
        if extent <= threshold:
            return True
    return False


def _build(region: Region, placements: list[Placement], edges: frozenset[str]) -> CutNode:
    if not placements:
        return EmptyLeaf(region)

    # Peel any empty margin that spans the entire current region first,
    # picking the margin that yields the *largest* empty leaf. This
    # matters in two ways:
    #
    # 1. **Fewer cuts.** When multiple parts share a flush edge (e.g.
    #    a top row of side-panels with empty space underneath), peeling
    #    the shared margin produces one full-region rip instead of N
    #    per-column rips inside each separated sub-region.
    # 2. **More useful offcuts.** "Largest first" keeps the biggest
    #    empty leaf as one whole rectangle, before subsequent margin
    #    peels (or separating cuts) chop the region down. For the
    #    canonical case of a row of parts at the top-left, peeling
    #    the bottom strip first gives an offcut of `region.length x
    #    bottom`, whereas peeling the right strip first followed by
    #    the bottom strip would only give `(region.length - right) x
    #    bottom` — a smaller, more sliver-like piece.
    #
    # The single-part case is just the same logic applied repeatedly
    # until no margins remain.
    min_x = min(p.x for p in placements)
    min_y = min(p.y for p in placements)
    max_x = max(p.x + p.length for p in placements)
    max_y = max(p.y + p.width for p in placements)
    left = min_x - region.x
    right = (region.x + region.length) - max_x
    top = min_y - region.y
    bottom = (region.y + region.width) - max_y

    # Each candidate is (side, amount, leaf_area). The leaf area is what
    # we'd produce by peeling that side now, while the region still
    # spans the full perpendicular extent.
    candidates: list[tuple[str, float, float]] = []
    if left > _EPS:
        candidates.append(("left", left, left * region.width))
    if right > _EPS:
        candidates.append(("right", right, right * region.width))
    if top > _EPS:
        candidates.append(("top", top, top * region.length))
    if bottom > _EPS:
        candidates.append(("bottom", bottom, bottom * region.length))

    if candidates:
        # Largest leaf wins; ties broken alphabetically so the choice is
        # deterministic across runs (and easy to reason about in tests).
        candidates.sort(key=lambda t: (-t[2], t[0]))
        side, amount, _ = candidates[0]
        # A margin against a true sheet edge is a genuine offcut peel (real saw
        # pass). A margin against an internal cut face is the trailing kerf of a
        # prior separating cut. The kept sub-region's peeled side becomes an
        # internal face for its own recursion.
        at_edge = side in edges
        if side == "left":
            empty = EmptyLeaf(Region(region.x, region.y, amount, region.width))
            rest = Region(region.x + amount, region.y, region.length - amount, region.width)
            child = _build(rest, placements, edges - {"left"})
            return CutBranch(region, "x", amount, empty, child, boundary_peel=at_edge)
        if side == "right":
            keep = region.length - amount
            kept = Region(region.x, region.y, keep, region.width)
            empty = EmptyLeaf(Region(region.x + keep, region.y, amount, region.width))
            child = _build(kept, placements, edges - {"right"})
            return CutBranch(region, "x", keep, child, empty, boundary_peel=at_edge)
        if side == "top":
            empty = EmptyLeaf(Region(region.x, region.y, region.length, amount))
            rest = Region(region.x, region.y + amount, region.length, region.width - amount)
            child = _build(rest, placements, edges - {"top"})
            return CutBranch(region, "y", amount, empty, child, boundary_peel=at_edge)
        # side == "bottom"
        keep = region.width - amount
        kept = Region(region.x, region.y, region.length, keep)
        empty = EmptyLeaf(Region(region.x, region.y + keep, region.length, amount))
        child = _build(kept, placements, edges - {"bottom"})
        return CutBranch(region, "y", keep, child, empty, boundary_peel=at_edge)

    # No margins left. Either we're down to a single part that exactly
    # fills the region, or we need to split between several adjacent
    # parts.
    if len(placements) == 1:
        return PartLeaf(region, placements[0])

    branch = _best_separating_cut(region, placements, edges)
    if branch is not None:
        return branch
    raise NonGuillotinableError(
        f"could not find a guillotine cut for region {region} with {len(placements)} placements"
    )


def _best_separating_cut(
    region: Region, placements: list[Placement], edges: frozenset[str]
) -> CutBranch | None:
    """Pick the separating cut whose sub-regions allow the biggest next peel.

    Enumerates every valid guillotine cut on both axes, scores each by
    the largest empty margin that could be peeled from either side
    after the split, and returns the highest-scoring branch. Ties
    break first toward axis ``"x"`` (so 2x2-grid-style tests stay
    deterministic) and then toward the smaller cut offset.

    The "first valid cut" approach this replaced was buggy for the
    canonical L-shaped layout (a row of identical parts at the top of
    a region with a taller part beside them): the earliest valid cut
    peeled the leftmost column off by itself, forcing each subsequent
    column to grow its own per-column bottom margin instead of sharing
    one full-width strip. Scoring the next-level peel area surfaces
    the better split point automatically.

    Only the winning candidate's sub-trees are built — we score from
    the partition alone — so the cost stays linear-per-candidate
    rather than recursing into every option.
    """
    candidates: list[tuple[float, str, float, _SplitPlan]] = []
    for axis in ("x", "y"):
        for plan in _enumerate_separating_cuts(region, placements, axis):
            candidates.append((-plan.score, axis, plan.local, plan))
    if not candidates:
        return None
    candidates.sort(key=lambda c: (c[0], c[1], c[2]))
    plan = candidates[0][3]
    # The cut face is internal: the first (left/top) sub-region's far side and
    # the second (right/bottom) sub-region's near side are no longer sheet edges.
    if plan.axis == "x":
        first_edges, second_edges = edges - {"right"}, edges - {"left"}
    else:
        first_edges, second_edges = edges - {"bottom"}, edges - {"top"}
    return CutBranch(
        region,
        plan.axis,
        plan.local,
        _build(plan.first_region, plan.first_side, first_edges),
        _build(plan.second_region, plan.second_side, second_edges),
    )


@dataclass(frozen=True)
class _SplitPlan:
    """A scored-but-not-yet-built separating cut.

    Holds everything :func:`_best_separating_cut` needs to materialise
    the winning :class:`CutBranch` after the scoring pass, without
    forcing every loser to also recurse into its sub-trees.
    """

    axis: Literal["x", "y"]
    local: float
    first_region: Region
    first_side: list[Placement]
    second_region: Region
    second_side: list[Placement]
    score: float


def _enumerate_separating_cuts(
    region: Region, placements: list[Placement], axis: Literal["x", "y"]
) -> Iterator[_SplitPlan]:
    """Yield a scored :class:`_SplitPlan` for every viable cut on ``axis``."""
    if axis == "x":
        candidates = sorted({p.x for p in placements} | {p.x + p.length for p in placements})
        origin, extent = region.x, region.length
    else:
        candidates = sorted({p.y for p in placements} | {p.y + p.width for p in placements})
        origin, extent = region.y, region.width

    for absolute in candidates:
        local = absolute - origin
        if local <= _EPS or local >= extent - _EPS:
            continue
        first_side: list[Placement] = []
        second_side: list[Placement] = []
        straddled = False
        for p in placements:
            if axis == "x":
                p_lo, p_hi = p.x, p.x + p.length
            else:
                p_lo, p_hi = p.y, p.y + p.width
            if p_hi <= absolute + _EPS:
                first_side.append(p)
            elif p_lo >= absolute - _EPS:
                second_side.append(p)
            else:
                straddled = True
                break
        if straddled or not first_side or not second_side:
            continue
        if axis == "x":
            first_region = Region(region.x, region.y, local, region.width)
            second_region = Region(region.x + local, region.y, region.length - local, region.width)
        else:
            first_region = Region(region.x, region.y, region.length, local)
            second_region = Region(region.x, region.y + local, region.length, region.width - local)
        score = max(
            _largest_peelable_margin(first_region, first_side),
            _largest_peelable_margin(second_region, second_side),
        )
        yield _SplitPlan(
            axis=axis,
            local=local,
            first_region=first_region,
            first_side=first_side,
            second_region=second_region,
            second_side=second_side,
            score=score,
        )


def _largest_peelable_margin(region: Region, placements: list[Placement]) -> float:
    """Return the area of the biggest full-region empty strip in ``region``.

    Mirrors the margin-peeling step at the top of :func:`_build`: it
    finds the bounding box of ``placements`` inside ``region`` and
    returns the largest of the four ``side x perpendicular extent``
    rectangles that would be peeled next. Used to score separating
    cuts by how much "clean" empty material the resulting sub-regions
    would yield.
    """
    if not placements:
        return region.area
    min_x = min(p.x for p in placements)
    min_y = min(p.y for p in placements)
    max_x = max(p.x + p.length for p in placements)
    max_y = max(p.y + p.width for p in placements)
    left = max(0.0, min_x - region.x) * region.width
    right = max(0.0, region.x + region.length - max_x) * region.width
    top = max(0.0, min_y - region.y) * region.length
    bottom = max(0.0, region.y + region.width - max_y) * region.length
    return max(left, right, top, bottom)
