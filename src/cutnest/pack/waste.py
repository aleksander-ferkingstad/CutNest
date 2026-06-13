"""Waste-minimizing packer built on top of `rectpack`."""

from __future__ import annotations

import logging
from collections import defaultdict
from typing import Any

from rectpack import GuillotineBssfSas, newPacker  # type: ignore[import-untyped]

from cutnest.expand import Plan
from cutnest.model import Grain, Options
from cutnest.pack.base import Placement, Sheet, Solution, lock_rotation

logger = logging.getLogger(__name__)


class WasteStrategy:
    """Minimize material waste using rectpack's guillotine algorithm.

    This is the v0 packer: per-stock bucketing, kerf added to part dimensions
    as a simple over-approximation, optional 90° rotation.
    """

    name = "waste"

    def solve(self, plan: Plan, options: Options) -> Solution:
        self._warn_unsupported(plan, options)

        all_sheets: list[Sheet] = []
        all_unplaced = []

        for stock_id, instances in plan.by_stock.items():
            stock = plan.stocks[stock_id]
            sheets, unplaced = _pack_stock(
                stock_id,
                stock.length,
                stock.width,
                stock.quantity,
                list(instances),
                options,
                stock_grain=stock.grain,
            )
            all_sheets.extend(sheets)
            all_unplaced.extend(unplaced)

        return Solution(
            strategy=self.name,
            sheets=tuple(all_sheets),
            unplaced=tuple(all_unplaced),
        )

    @staticmethod
    def _warn_unsupported(plan: Plan, options: Options) -> None:
        if options.cut_method != "guillotine":
            logger.warning(
                "cut_method=%r is not yet supported; using guillotine.",
                options.cut_method,
            )


def _pack_stock(
    stock_id: str,
    sheet_length: float,
    sheet_width: float,
    available_sheets: int,
    instances: list,
    options: Options,
    *,
    stock_grain: Grain | None = None,
) -> tuple[list[Sheet], list]:
    if not instances:
        return [], []

    kerf = options.kerf
    trim = options.trim_edge
    usable_length = sheet_length - 2 * trim
    usable_width = sheet_width - 2 * trim

    # Decide per-instance whether grain forces a rotation. rectpack only
    # exposes rotation as a global flag, so if *any* instance is grain-locked
    # we have to disable rotation entirely and pre-orient the locked parts
    # ourselves. Non-locked parts in the same bucket then also can't rotate
    # — a conservative loss the user accepts by setting respect_grain.
    locks: list[bool | None] = [
        lock_rotation(inst, stock_grain) if options.respect_grain and inst.grain else None
        for inst in instances
    ]
    has_lock = any(lock is not None for lock in locks)
    if has_lock and options.allow_rotation:
        logger.warning(
            "respect_grain disabled rotation in the waste packer for stock %r; "
            "non-grain-locked parts in this bucket are also pinned.",
            stock_id,
        )
    rotation_enabled = options.allow_rotation and not has_lock

    packer: Any = newPacker(
        pack_algo=GuillotineBssfSas,  # pyright: ignore[reportArgumentType]
        rotation=rotation_enabled,
    )

    # Add rectangles. Inflate by kerf in both axes so adjacent parts have
    # clearance. rid is the index into `instances`. When a part is
    # grain-locked we swap (length, width) up front so rectpack sees it in
    # the correct orientation.
    for i, inst in enumerate(instances):
        if locks[i]:  # True == must rotate
            part_l, part_w = inst.width, inst.length
        else:
            part_l, part_w = inst.length, inst.width
        packer.add_rect(part_l + kerf, part_w + kerf, rid=i)

    # Add as many sheets of this stock as are available.
    for _ in range(available_sheets):
        packer.add_bin(usable_length, usable_width)

    packer.pack()

    # Group placements by bin index.
    bin_to_placements: dict[int, list[Placement]] = defaultdict(list)
    placed_rids: set[int] = set()
    for bin_idx, abin in enumerate(packer):
        for rect in abin:
            inst = instances[rect.rid]
            placed_rids.add(rect.rid)
            # rectpack reports (x, y, width, height) of the placed cell,
            # which is inflated by kerf on both axes. The actual part
            # occupies the top-left of that cell — strip the kerf so the
            # placement records the real part dimensions; the trailing
            # kerf strip is implicit empty space until the next part.
            placed_l = rect.width - kerf
            placed_w = rect.height - kerf
            if locks[rect.rid] is not None:
                # Grain-locked: rotation reflects the pre-orientation we
                # forced, not anything rectpack did.
                rotated = bool(locks[rect.rid])
            else:
                rotated = not _close(placed_l, inst.length)
            bin_to_placements[bin_idx].append(
                Placement(
                    instance=inst,
                    x=rect.x,
                    y=rect.y,
                    length=placed_l,
                    width=placed_w,
                    rotated=rotated,
                )
            )

    sheets: list[Sheet] = []
    for used_index, bin_idx in enumerate(sorted(bin_to_placements)):
        placements = tuple(bin_to_placements[bin_idx])
        sheets.append(
            Sheet(
                stock_id=stock_id,
                index=used_index,
                length=usable_length,
                width=usable_width,
                placements=placements,
                trim_edge=trim,
            )
        )

    unplaced = [inst for i, inst in enumerate(instances) if i not in placed_rids]
    return sheets, unplaced


def _close(a: float, b: float, tol: float = 1e-6) -> bool:
    return abs(a - b) < tol
