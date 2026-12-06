"""Repeat-stop setting and saw-pass counts for manual guillotine cutting."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

from cutnest.expand import PartInstance
from cutnest.pack.base import Placement, Sheet
from cutnest.pack.cut_tree import (
    CutBranch,
    CutNode,
    EmptyLeaf,
    PartLeaf,
    build_cut_tree,
    count_cuts,
)

_EPS = 1e-6


@dataclass(frozen=True)
class ManualSettingSheet:
    """Part references associated with one sheet in a setting batch."""

    index: int
    stock_id: str
    parts: tuple[PartInstance, ...]


@dataclass(frozen=True)
class ManualSettingBatch:
    """A repeat-stop dimension and its sheet/part references."""

    axis: Literal["x", "y"]
    dimension: float
    sheets: tuple[ManualSettingSheet, ...]
    slice_cuts: int = 0


@dataclass(frozen=True)
class ManualCutMetrics:
    """Saw passes and direction-specific repeat-stop settings for a solution."""

    cuts: int = 0
    sheet_settings: tuple[int, ...] = ()
    job_settings: int = 0
    setting_batches: tuple[ManualSettingBatch, ...] = ()

    @property
    def settings_per_sheet(self) -> int:
        return sum(self.sheet_settings)


def estimate_manual_cut_metrics(sheets: Iterable[Sheet], *, kerf: float = 0.0) -> ManualCutMetrics:
    """Count distinct cut widths per sheet axis under the repeat-stop assumption.

    Parallel cuts in a region are treated as slices taken from one edge. The
    width of each slice containing parts is a setting; equal widths can reuse
    the same stop across the whole job only when the cut direction also matches.
    If every slice contains parts, the final slice falls away without a cut, so
    either end can be treated as last. Only floating-point noise is rounded away;
    different cut dimensions require different settings.
    """
    cuts = 0
    sheet_settings: list[int] = []
    job_batches: set[tuple[Literal["x", "y"], float]] = set()
    batch_placements: dict[
        tuple[Literal["x", "y"], float],
        dict[tuple[int, str], set[Placement]],
    ] = {}
    setting_uses: dict[tuple[Literal["x", "y"], float], int] = {}

    for sheet_index, sheet in enumerate(sheets, start=1):
        tree = build_cut_tree(sheet)
        cuts += count_cuts(tree, kerf=kerf)
        placements_by_setting: dict[tuple[Literal["x", "y"], float], set[Placement]] = {}
        _collect_settings(tree, kerf, placements_by_setting, setting_uses)
        sheet_batches = set(placements_by_setting)
        sheet_settings.append(len(sheet_batches))
        job_batches.update(sheet_batches)
        sheet_ref = (sheet_index, sheet.stock_id)
        for batch in sheet_batches:
            batch_placements.setdefault(batch, {}).setdefault(sheet_ref, set()).update(
                placements_by_setting[batch]
            )

    return ManualCutMetrics(
        cuts=cuts,
        sheet_settings=tuple(sheet_settings),
        job_settings=len(job_batches),
        setting_batches=tuple(
            ManualSettingBatch(
                axis,
                dimension,
                tuple(
                    ManualSettingSheet(
                        sheet_index,
                        stock_id,
                        tuple(
                            placement.instance
                            for placement in sorted(
                                placements,
                                key=lambda item: (item.y, item.x, item.instance.part_name),
                            )
                        ),
                    )
                    for (sheet_index, stock_id), placements in sorted(sheet_parts.items())
                ),
                setting_uses[(axis, dimension)],
            )
            for (axis, dimension), sheet_parts in sorted(
                batch_placements.items(), key=lambda item: (item[0][0], item[0][1])
            )
        ),
    )


def _collect_settings(
    node: CutNode,
    kerf: float,
    placements_by_setting: dict[tuple[Literal["x", "y"], float], set[Placement]],
    setting_uses: dict[tuple[Literal["x", "y"], float], int],
) -> None:
    if not isinstance(node, CutBranch):
        return

    slices = [
        (extent, segment)
        for extent, segment in _parallel_slices(node, node.axis)
        if not (isinstance(segment, EmptyLeaf) and extent <= kerf + _EPS)
    ]
    occupied = [(extent, segment) for extent, segment in slices if _contains_parts(segment)]
    widths = [_round_dimension(extent) for extent, _ in occupied]

    if len(occupied) == len(slices) and widths:
        # Either end can be the final slice; do not assume a middle slice falls
        # away just because its width occurs only once.
        cut_slices = min(
            (occupied[:-1], occupied[1:]),
            key=lambda items: len({_round_dimension(extent) for extent, _ in items}),
        )
    else:
        cut_slices = occupied
    setting_widths = {_round_dimension(extent) for extent, _ in cut_slices}
    for extent, _ in cut_slices:
        batch = (node.axis, _round_dimension(extent))
        setting_uses[batch] = setting_uses.get(batch, 0) + 1

    for extent, segment in occupied:
        dimension = _round_dimension(extent)
        if dimension in setting_widths:
            placements_by_setting.setdefault((node.axis, dimension), set()).update(
                _iter_placements(segment)
            )

    for _, segment in slices:
        _collect_settings(segment, kerf, placements_by_setting, setting_uses)


def _parallel_slices(node: CutNode, axis: str) -> list[tuple[float, CutNode]]:
    if isinstance(node, CutBranch) and node.axis == axis:
        return _parallel_slices(node.first, axis) + _parallel_slices(node.second, axis)
    extent = node.region.length if axis == "x" else node.region.width
    return [(extent, node)]


def _contains_parts(node: CutNode) -> bool:
    if isinstance(node, PartLeaf):
        return True
    if isinstance(node, EmptyLeaf):
        return False
    return _contains_parts(node.first) or _contains_parts(node.second)


def _iter_placements(node: CutNode) -> set[Placement]:
    if isinstance(node, PartLeaf):
        return {node.placement}
    if isinstance(node, EmptyLeaf):
        return set()
    return _iter_placements(node.first) | _iter_placements(node.second)


def _round_dimension(value: float) -> float:
    return round(value, 6)
