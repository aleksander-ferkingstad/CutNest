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

Both packers produce guillotinable layouts by construction
(``cuts`` is shelf-based; ``waste`` uses rectpack's ``GuillotineBssfSas``),
so the recovery always succeeds. If it ever doesn't, the algorithm
raises :class:`NonGuillotinableError` — a strong signal that the
packer has regressed and is producing a layout no saw can actually
execute as a sequence of full-length cuts.

Kerf handling is intentionally minimal here. Cuts are represented as
infinitely thin lines positioned at a part boundary; the kerf strip
between two adjacent parts ends up as a thin empty leaf attached to
the trailing side of one of them. That's accurate enough for
sequencing and offcut accounting; a future PR can promote cuts to
fat strips of width ``kerf`` if needed for richer rendering.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import Literal

from cutnest.pack.base import Placement, Sheet

_EPS = 1e-6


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


CutNode = CutBranch | PartLeaf | EmptyLeaf


def build_cut_tree(sheet: Sheet) -> CutNode:
    """Recover the guillotine cut tree for a single packed sheet."""
    root = Region(0.0, 0.0, sheet.length, sheet.width)
    return _build(root, list(sheet.placements))


def iter_leaves(node: CutNode) -> Iterator[CutNode]:
    """Yield the leaves of `node` in depth-first (first-then-second) order."""
    if isinstance(node, CutBranch):
        yield from iter_leaves(node.first)
        yield from iter_leaves(node.second)
    else:
        yield node


def largest_offcut(tree: CutNode, *, min_side: float = 0.0) -> Region | None:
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

    Note that small kerf-thin slivers between adjacent parts also show up
    as empty leaves; with ``min_side > 0`` they're filtered out, otherwise
    they're simply never the largest so they don't affect the result.
    """
    largest: Region | None = None
    for leaf in iter_leaves(tree):
        if not isinstance(leaf, EmptyLeaf):
            continue
        if min_side > 0 and min(leaf.region.length, leaf.region.width) < min_side:
            continue
        if largest is None or leaf.region.area > largest.area:
            largest = leaf.region
    return largest


def largest_offcut_per_sheet(
    sheets: Iterable[Sheet], *, min_side: float = 0.0
) -> list[tuple[Sheet, Region | None]]:
    """Apply :func:`largest_offcut` to every sheet, preserving input order.

    Builds the cut tree once per sheet. Returns ``(sheet, region | None)``
    pairs so callers can format per-sheet output without having to thread
    the sheet handle through themselves.
    """
    return [(sheet, largest_offcut(build_cut_tree(sheet), min_side=min_side)) for sheet in sheets]


def count_cuts(tree: CutNode) -> int:
    """Count the guillotine cuts (``CutBranch`` nodes) in ``tree``.

    Each internal node in a guillotine cut tree corresponds to exactly one
    saw cut that splits a region in two, so the count is a faithful proxy
    for "how many saw passes does this sheet take?". It includes the
    margin-trim cuts that peel empty waste off a single part as well as
    the separating cuts between multiple parts; both cost the cutter a
    real saw pass.

    Returns 0 for sheets that are a single leaf (perfectly filled or
    completely empty), which matches the saw-pass interpretation: nothing
    to cut.
    """
    if isinstance(tree, CutBranch):
        return 1 + count_cuts(tree.first) + count_cuts(tree.second)
    return 0


def count_cuts_per_sheet(sheets: Iterable[Sheet]) -> list[tuple[Sheet, int]]:
    """Apply :func:`count_cuts` to every sheet, preserving input order.

    Builds the cut tree once per sheet. Returns ``(sheet, count)`` pairs.
    """
    return [(sheet, count_cuts(build_cut_tree(sheet))) for sheet in sheets]


def _build(region: Region, placements: list[Placement]) -> CutNode:
    if not placements:
        return EmptyLeaf(region)

    # Multiple parts: find the first separating cut that doesn't cross any
    # placement. Try every candidate cut coordinate from part boundaries
    # along both axes; the first one that cleanly partitions the parts is
    # used.
    if len(placements) >= 2:
        branch = _try_separating_cut(region, placements, "x") or _try_separating_cut(
            region, placements, "y"
        )
        if branch is not None:
            return branch
        raise NonGuillotinableError(
            f"could not find a guillotine cut for region {region} with {len(placements)} placements"
        )

    # Single part: peel any empty margin off the leading edges first
    # (top/left), then the trailing edges (bottom/right). Each peel is
    # one guillotine cut producing an EmptyLeaf + a smaller region.
    part = placements[0]
    if part.x - region.x > _EPS:
        cut = part.x - region.x
        left = EmptyLeaf(Region(region.x, region.y, cut, region.width))
        right_region = Region(part.x, region.y, region.length - cut, region.width)
        return CutBranch(region, "x", cut, left, _build(right_region, placements))
    if part.y - region.y > _EPS:
        cut = part.y - region.y
        top = EmptyLeaf(Region(region.x, region.y, region.length, cut))
        bottom_region = Region(region.x, part.y, region.length, region.width - cut)
        return CutBranch(region, "y", cut, top, _build(bottom_region, placements))
    if (region.x + region.length) - (part.x + part.length) > _EPS:
        cut = part.length
        left_region = Region(region.x, region.y, cut, region.width)
        right = EmptyLeaf(Region(region.x + cut, region.y, region.length - cut, region.width))
        return CutBranch(region, "x", cut, _build(left_region, placements), right)
    if (region.y + region.width) - (part.y + part.width) > _EPS:
        cut = part.width
        top_region = Region(region.x, region.y, region.length, cut)
        bottom = EmptyLeaf(Region(region.x, region.y + cut, region.length, region.width - cut))
        return CutBranch(region, "y", cut, _build(top_region, placements), bottom)

    # No margin left — the part exactly fills the region.
    return PartLeaf(region, part)


def _try_separating_cut(
    region: Region, placements: list[Placement], axis: Literal["x", "y"]
) -> CutBranch | None:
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
                first_side.clear()  # part straddles the cut → not separating
                break
        if not first_side or not second_side:
            continue
        if axis == "x":
            first_region = Region(region.x, region.y, local, region.width)
            second_region = Region(region.x + local, region.y, region.length - local, region.width)
        else:
            first_region = Region(region.x, region.y, region.length, local)
            second_region = Region(region.x, region.y + local, region.length, region.width - local)
        return CutBranch(
            region,
            axis,
            local,
            _build(first_region, first_side),
            _build(second_region, second_side),
        )
    return None
