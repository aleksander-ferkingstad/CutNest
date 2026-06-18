"""Solution-level metrics for the CLI summary and PDF.

Descriptive metrics over the guillotine cut tree: recoverable offcuts, part-fit
count, cost savings, and saw-pass count. All apply only to guillotine layouts.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

from cutnest.model import Banding, Grain, Options, Project, Stock
from cutnest.pack.base import Solution
from cutnest.pack.cut_tree import (
    NonGuillotinableError,
    count_cuts_per_sheet,
    largest_offcut_per_sheet,
    recoverable_offcuts_per_sheet,
)


@dataclass(frozen=True)
class BandTotal:
    """Edge-banding usage for one band type across the placed parts."""

    band_id: str
    name: str | None
    meters: float
    cost: float | None  # None when the band declares no per-meter cost


def banding_bom(solution: Solution, catalog: dict[str, Banding]) -> list[BandTotal]:
    """Linear meters (and cost) of edge banding for the *placed* parts, per band
    id. Empty when no part is banded. Sorted by band id for stable output."""
    millimeters: dict[str, float] = defaultdict(float)
    for sheet in solution.sheets:
        for placement in sheet.placements:
            for band in placement.instance.banding:
                millimeters[band.band_id] += band.run
    totals: list[BandTotal] = []
    for bid, total_mm in millimeters.items():
        band = catalog.get(bid)
        meters = total_mm / 1000.0
        cost = band.cost * meters if (band and band.cost is not None) else None
        totals.append(BandTotal(bid, band.name if band else None, meters, cost))
    return sorted(totals, key=lambda b: b.band_id)


@dataclass(frozen=True)
class _Template:
    """Unique part shape: (length, width, grain) post-oversize, matching packer dimensions."""

    length: float
    width: float
    grain: Grain | None


def _unique_templates(project: Project) -> list[_Template]:
    """Distinct (length, width, grain) shapes across all assemblies (each shape counted once)."""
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
    """True iff ``tmpl`` fits in (offcut_length, offcut_width), honouring rotation and grain."""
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
    """Number of (part_template, recoverable_offcut) pairs that admit a fit.

    For each unique part shape, count offcuts it could be cut from (honouring
    rotation and grain). Sum across all templates.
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
    """Area (mm^2) of the biggest recoverable offcut, or 0.0 if none."""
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
    """Total area (mm^2) of all recoverable offcuts across the solution."""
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
    """Reusability-weighted offcut score: sum of ``area * f`` where ``f``
    discounts thin/small pieces."""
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
