"""Waste-minimizing packer built on top of `rectpack`."""

from __future__ import annotations

import logging
from collections import defaultdict
from typing import Any

from rectpack import GuillotineBssfSas, newPacker  # type: ignore[import-untyped]

from cutnest.expand import Plan
from cutnest.model import Options
from cutnest.pack.base import Placement, Sheet, Solution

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
                stock_id, stock.length, stock.width, stock.quantity, list(instances), options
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
        if options.respect_grain:
            logger.warning("respect_grain=True is not yet enforced.")
        if options.trim_edge > 0:
            logger.warning("trim_edge=%s is not yet applied.", options.trim_edge)
        for stock in plan.stocks.values():
            if stock.grain is not None:
                logger.warning(
                    "stock %r grain=%r is ignored by the v0 waste packer.", stock.id, stock.grain
                )
            if stock.cost is not None:
                logger.warning(
                    "stock %r cost=%s is ignored by the v0 waste packer.", stock.id, stock.cost
                )


def _pack_stock(
    stock_id: str,
    sheet_length: float,
    sheet_width: float,
    available_sheets: int,
    instances: list,
    options: Options,
) -> tuple[list[Sheet], list]:
    if not instances:
        return [], []

    kerf = options.kerf
    packer: Any = newPacker(
        pack_algo=GuillotineBssfSas,  # pyright: ignore[reportArgumentType]
        rotation=options.allow_rotation,
    )

    # Add rectangles. Inflate by kerf in both axes so adjacent parts have
    # clearance. rid is the index into `instances`.
    for i, inst in enumerate(instances):
        packer.add_rect(inst.length + kerf, inst.width + kerf, rid=i)

    # Add as many sheets of this stock as are available.
    for _ in range(available_sheets):
        packer.add_bin(sheet_length, sheet_width)

    packer.pack()

    # Group placements by bin index.
    bin_to_placements: dict[int, list[Placement]] = defaultdict(list)
    placed_rids: set[int] = set()
    for bin_idx, abin in enumerate(packer):
        for rect in abin:
            inst = instances[rect.rid]
            placed_rids.add(rect.rid)
            # rectpack reports (x, y, width, height) of the placed cell.
            # `rotated` is True when the placed orientation differs from the
            # part's declared (length, width).
            placed_l = rect.width
            placed_w = rect.height
            rotated = not _close(placed_l, inst.length + kerf)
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
                length=sheet_length,
                width=sheet_width,
                placements=placements,
            )
        )

    unplaced = [inst for i, inst in enumerate(instances) if i not in placed_rids]
    return sheets, unplaced


def _close(a: float, b: float, tol: float = 1e-6) -> bool:
    return abs(a - b) < tol
