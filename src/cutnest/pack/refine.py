"""Consolidate gaps and repeated strips without changing parts, stock, or staging."""

from __future__ import annotations

import logging
from collections import Counter
from dataclasses import dataclass, replace
from typing import Literal

from cutnest.expand import Plan
from cutnest.model import Options
from cutnest.pack.base import Placement, Sheet, Solution, Strategy
from cutnest.pack.cut_metrics import estimate_manual_cut_metrics
from cutnest.pack.cut_tree import Region, recoverable_offcuts_per_sheet
from cutnest.pack.human_strip import human_strip_candidates
from cutnest.pack.validate import validate_solution

Axis = Literal["x", "y"]
_EPS = 1e-6
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Leftovers:
    regions: tuple[Region, ...]

    @property
    def largest(self) -> Region | None:
        return max(self.regions, key=lambda region: region.area, default=None)

    @property
    def concentration(self) -> float:
        return sum(region.area**2 for region in self.regions)


def leftovers(sheets: tuple[Sheet, ...], options: Options) -> Leftovers:
    """Recovered leftover rectangles, excluding blade/spacing-width slivers."""
    return Leftovers(
        tuple(
            region
            for _, regions in recoverable_offcuts_per_sheet(sheets)
            for region in regions
            if min(region.length, region.width) > options.kerf + options.part_spacing + _EPS
        )
    )


def useful_leftovers(scrap: Leftovers, options: Options) -> Leftovers:
    """Default to 100 mm short sides; retain an explicit positive minimum."""
    minimum = options.min_reusable_side or 100.0
    return Leftovers(
        tuple(region for region in scrap.regions if min(region.length, region.width) >= minimum)
    )


def _bands(placements: tuple[Placement, ...], axis: Axis) -> list[tuple[Placement, ...]]:
    groups: list[list[Placement]] = []
    end = float("-inf")
    for placement in sorted(placements, key=lambda p: p.x if axis == "x" else p.y):
        start = placement.x if axis == "x" else placement.y
        finish = start + (placement.length if axis == "x" else placement.width)
        if start >= end - _EPS:
            groups.append([])
        groups[-1].append(placement)
        end = max(end, finish)
    return [tuple(group) for group in groups]


def supports_stages(sheet: Sheet, options: Options) -> bool:
    """Check a parallel-strip decomposition under PackingSolver's non-exact cuts.

    Non-exact staging permits a final trim on an isolated part, not another
    multi-part subdivision. Projection groups test that distinction explicitly.
    """

    def separate(placements: tuple[Placement, ...], axis: Axis, remaining: int) -> bool:
        if len(placements) <= 1:
            return True
        if remaining == 0:
            return False
        return all(
            separate(group, "y" if axis == "x" else "x", remaining - 1)
            for group in _bands(placements, axis)
        )

    axes: tuple[Axis, ...] = (
        ("x", "y")
        if options.first_cut == "any"
        else ("y",)
        if options.first_cut == "horizontal"
        else ("x",)
    )
    return any(separate(sheet.placements, axis, options.cut_stages) for axis in axes)


def _compact(sheet: Sheet, axis: Axis, options: Options) -> Sheet:
    transverse: Axis = "y" if axis == "x" else "x"
    changed: dict[int, Placement] = {}
    gap = options.kerf + options.part_spacing
    for group in _bands(sheet.placements, transverse):
        starts = [p.y if axis == "x" else p.x for p in group]
        if max(starts) - min(starts) > _EPS:
            continue
        cursor = 0.0
        for placement in sorted(group, key=lambda p: p.x if axis == "x" else p.y):
            changed[id(placement)] = (
                replace(placement, x=cursor) if axis == "x" else replace(placement, y=cursor)
            )
            cursor += (placement.length if axis == "x" else placement.width) + gap
    return replace(sheet, placements=tuple(changed.get(id(p), p) for p in sheet.placements))


def _compact_aligned(sheet: Sheet, axis: Axis, options: Options) -> Sheet:
    groups: dict[tuple[float, float], list[Placement]] = {}
    gap = options.kerf + options.part_spacing
    extent = sheet.length if axis == "x" else sheet.width
    for p in sheet.placements:
        key = (p.y, p.width) if axis == "x" else (p.x, p.length)
        groups.setdefault(key, []).append(p)
    for (cross_start, cross_size), group in groups.items():
        if len(group) < 2:
            continue
        moving = {id(p.instance) for p in group}
        blocked = []
        for p in sheet.placements:
            if id(p.instance) in moving:
                continue
            start, size = (p.y, p.width) if axis == "x" else (p.x, p.length)
            if (
                start < cross_start + cross_size + gap - _EPS
                and start + size + gap > cross_start + _EPS
            ):
                lo, length = (p.x, p.length) if axis == "x" else (p.y, p.width)
                blocked.append((max(0.0, lo - gap), min(extent, lo + length + gap)))
        free = []
        cursor = 0.0
        for lo, hi in sorted(blocked):
            if lo > cursor + _EPS:
                free.append((cursor, lo))
            cursor = max(cursor, hi)
        if cursor < extent - _EPS:
            free.append((cursor, extent))
        changed = {}
        slot = 0
        cursor = free[0][0] if free else extent
        for p in sorted(group, key=lambda p: p.x if axis == "x" else p.y):
            size = p.length if axis == "x" else p.width
            while slot < len(free) and cursor + size > free[slot][1] + _EPS:
                slot += 1
                if slot < len(free):
                    cursor = free[slot][0]
            if slot == len(free):
                break
            changed[id(p.instance)] = replace(p, x=cursor) if axis == "x" else replace(p, y=cursor)
            cursor += size + gap
        if len(changed) == len(group):
            sheet = replace(
                sheet,
                placements=tuple(changed.get(id(p.instance), p) for p in sheet.placements),
            )
    return sheet


def _consolidate_sheet(
    original: Sheet, plan: Plan, options: Options, other_settings: set[tuple[str, float]]
) -> Sheet:
    def rank(sheet: Sheet) -> tuple[int, int, float, int]:
        work = estimate_manual_cut_metrics((sheet,), kerf=options.kerf)
        scrap = leftovers((sheet,), options)
        settings = other_settings | {
            (batch.axis, batch.dimension) for batch in work.setting_batches
        }
        return len(settings), work.cuts, -scrap.concentration, len(scrap.regions)

    selected = original
    baseline = rank(original)
    selected_rank = baseline

    def consider(candidate: Sheet) -> None:
        nonlocal selected, selected_rank
        if candidate != selected and supports_stages(candidate, options):
            score = rank(candidate)
            if score[0] <= baseline[0] and score[1] <= baseline[1] and score < selected_rank:
                selected = candidate
                selected_rank = score

    sequences: tuple[tuple[Axis, ...], ...] = (("x", "y", "x"), ("y", "x", "y"))
    for sequence in sequences:
        candidate = original
        for axis in sequence:
            candidate = _compact(candidate, axis, options)
            consider(candidate)
            candidate = _compact_aligned(candidate, axis, options)
            consider(candidate)

    stock = plan.stocks[original.stock_id].model_copy(
        update={
            "quantity": 1,
            "length": original.nominal_length,
            "width": original.nominal_width,
        }
    )
    instances = tuple(p.instance for p in original.placements)
    local_plan = Plan(
        instances,
        {stock.id: stock},
        {stock.material: instances},
        {stock.material: [stock]},
    )
    for packed in human_strip_candidates(local_plan, options):
        if packed.unplaced or len(packed.sheets) != 1:
            continue
        violations = validate_solution(packed, local_plan, options)
        if violations:
            logger.warning("sheet strip regrouping rejected: %s", violations[0])
            continue
        consider(replace(packed.sheets[0], index=original.index))
    return selected


def consolidate(solution: Solution, plan: Plan, options: Options) -> Solution:
    if options.cut_method != "guillotine":
        return solution
    sheets = list(solution.sheets)
    sheet_settings = [
        {
            (batch.axis, batch.dimension)
            for batch in estimate_manual_cut_metrics((sheet,), kerf=options.kerf).setting_batches
        }
        for sheet in sheets
    ]
    usage = Counter(key for settings in sheet_settings for key in settings)
    for index, original in enumerate(solution.sheets):
        usage.subtract(sheet_settings[index])
        other_settings = {key for key, count in usage.items() if count > 0}
        sheets[index] = _consolidate_sheet(original, plan, options, other_settings)
        usage.update(
            {
                (batch.axis, batch.dimension)
                for batch in estimate_manual_cut_metrics(
                    (sheets[index],), kerf=options.kerf
                ).setting_batches
            }
        )
    result = replace(solution, sheets=tuple(sheets))
    violations = validate_solution(result, plan, options)
    if violations:
        logger.warning("offcut consolidation rejected: %s", violations[0])
        return solution
    before = estimate_manual_cut_metrics(solution.sheets, kerf=options.kerf)
    after = estimate_manual_cut_metrics(result.sheets, kerf=options.kerf)
    if after.job_settings > before.job_settings or after.cuts > before.cuts:
        return solution
    return result


class ConsolidationStrategy:
    def __init__(self, inner: Strategy) -> None:
        self._inner = inner
        self.name = inner.name

    def available(self) -> bool:
        return self._inner.available()

    def solve(self, plan: Plan, options: Options) -> Solution:
        return consolidate(self._inner.solve(plan, options), plan, options)
