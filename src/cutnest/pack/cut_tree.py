"""Recover a guillotine cut tree from a packed sheet.

Internal nodes are ``CutBranch`` (a saw pass splitting a region); leaves are
``PartLeaf`` or ``EmptyLeaf``. Used for cut counts and recoverable offcut
extraction. Raises ``NonGuillotinableError`` if the layout can't be decomposed.

Recovery is shape-aware: it peels the largest empty margin first, biasing toward
fewer, longer cuts and bigger offcuts. Kerf strips appear as thin ``EmptyLeaf``
nodes and are discounted by ``count_cuts`` / ``count_operations`` when ``kerf > 0``.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from functools import lru_cache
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
    return _cached_cut_tree(sheet, tuple(id(p) for p in sheet.placements))


@lru_cache(maxsize=128)
def _cached_cut_tree(sheet: Sheet, placement_ids: tuple[int, ...]) -> CutNode:
    # Equal-looking parts from another plan must retain their own leaf identities.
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

    ``min_side`` filters out offcuts whose shorter edge is below the threshold
    (kerf slivers, unusable strips). ``max_side`` caps the short edge from above
    (pieces big enough to re-stock as sheet material).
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
    """Every empty leaf in ``tree`` whose short side is within [min_side, max_side]."""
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


def iter_saw_cuts(tree: CutNode, *, kerf: float = 0.0) -> Iterator[CutBranch]:
    """Yield branches that are physical saw passes, matching :func:`count_cuts`."""
    if not isinstance(tree, CutBranch):
        return
    if not (kerf > 0 and _is_kerf_sliver_peel(tree, kerf)):
        yield tree
    yield from iter_saw_cuts(tree.first, kerf=kerf)
    yield from iter_saw_cuts(tree.second, kerf=kerf)


def count_cuts(tree: CutNode, *, kerf: float = 0.0) -> int:
    """Count physical saw passes in ``tree``.

    With ``kerf > 0``, branches that only isolate a kerf-thin sliver between
    parts are discounted (the parent cut's blade already removed that material).
    Returns 0 for a single-leaf tree.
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
    """Total saw travel (mm) across all branches. Kerf-sliver peels discounted when ``kerf > 0``."""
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
    """Count distinct setup operations (fence configurations) needed to execute ``tree``.

    An operation is a maximal subtree sharing the same axis — one fence setup
    followed by parallel passes. A branch whose axis flips vs its parent starts
    a new operation. With ``kerf > 0`` kerf-sliver branches are discounted.
    Returns 0 for a single-leaf tree.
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

    # Peel the empty margin that yields the *largest* empty leaf first.
    # "Largest first" keeps offcuts whole before subsequent cuts chop them down,
    # and produces one full-region rip instead of N per-column rips when parts
    # share a flush edge.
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

    Scores each valid cut by the largest empty margin peelable from either
    sub-region; returns the highest-scoring branch. Ties break toward axis
    ``"x"`` then smaller offset for determinism.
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
    """A scored-but-not-yet-built separating cut candidate."""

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
    """Area of the biggest full-region empty strip in ``region``. Used to score separating cuts."""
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
