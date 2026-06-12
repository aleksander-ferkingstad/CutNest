"""Track-saw-friendly packer using First-Fit Decreasing Height shelves.

This strategy produces strict two-stage guillotine layouts:

1. Horizontal cuts at shelf boundaries separate the sheet into strips
   (each cut spans the full sheet length).
2. Vertical cuts within each strip separate the parts in it (each cut
   spans the full strip height).

That trades a few percent of yield against the `waste` strategy for
*dramatically* simpler cutting on a track saw or table saw.

Algorithm (FFDH):

    sort parts by their larger dimension, descending
    for each part:
        try to fit on an existing shelf (first that fits, in either
            orientation if rotation is allowed)
        otherwise open a new shelf at the bottom of the unused area
        otherwise move the part to the next sheet
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from cutnest.expand import PartInstance, Plan
from cutnest.model import Options
from cutnest.pack.base import Placement, Sheet, Solution

logger = logging.getLogger(__name__)

_EPS = 1e-6


@dataclass
class _Shelf:
    """A horizontal strip on the current sheet."""

    y: float  # top edge of the shelf
    height: float
    cursor_x: float = 0.0  # next free x within the shelf


class CutsStrategy:
    """Shelf-based packer optimized for ease of cutting."""

    name = "cuts"

    def solve(self, plan: Plan, options: Options) -> Solution:
        _warn_unsupported(plan, options)

        all_sheets: list[Sheet] = []
        all_unplaced: list[PartInstance] = []

        for stock_id, instances in plan.by_stock.items():
            stock = plan.stocks[stock_id]
            sheets, unplaced = _shelf_pack_stock(
                stock_id=stock_id,
                sheet_length=stock.length,
                sheet_width=stock.width,
                available=stock.quantity,
                instances=list(instances),
                options=options,
            )
            all_sheets.extend(sheets)
            all_unplaced.extend(unplaced)

        return Solution(
            strategy=self.name,
            sheets=tuple(all_sheets),
            unplaced=tuple(all_unplaced),
        )


def _shelf_pack_stock(
    *,
    stock_id: str,
    sheet_length: float,
    sheet_width: float,
    available: int,
    instances: list[PartInstance],
    options: Options,
) -> tuple[list[Sheet], list[PartInstance]]:
    kerf = options.kerf
    allow_rotation = options.allow_rotation

    # Sort by the larger inflated dimension descending. Big parts go first
    # and define each shelf's height; smaller parts then backfill.
    def sort_key(inst: PartInstance) -> float:
        return -max(inst.length + kerf, inst.width + kerf)

    remaining = sorted(instances, key=sort_key)
    sheets: list[Sheet] = []

    sheet_index = 0
    while remaining and sheet_index < available:
        placements, leftover = _pack_one_sheet(
            remaining, sheet_length, sheet_width, kerf, allow_rotation
        )
        if not placements:
            # Nothing fits on a fresh sheet — give up.
            break
        sheets.append(
            Sheet(
                stock_id=stock_id,
                index=sheet_index,
                length=sheet_length,
                width=sheet_width,
                placements=tuple(placements),
            )
        )
        sheet_index += 1
        remaining = leftover

    return sheets, remaining


def _pack_one_sheet(
    parts: list[PartInstance],
    sheet_length: float,
    sheet_width: float,
    kerf: float,
    allow_rotation: bool,
) -> tuple[list[Placement], list[PartInstance]]:
    shelves: list[_Shelf] = []
    placements: list[Placement] = []
    leftover: list[PartInstance] = []
    used_y = 0.0

    for inst in parts:
        orientations = _orientations(inst, kerf, allow_rotation)
        if _try_existing_shelves(inst, orientations, shelves, sheet_length, placements):
            continue
        new_used_y = _try_new_shelf(
            inst, orientations, shelves, used_y, sheet_length, sheet_width, placements
        )
        if new_used_y is not None:
            used_y = new_used_y
        else:
            leftover.append(inst)

    return placements, leftover


def _orientations(
    inst: PartInstance, kerf: float, allow_rotation: bool
) -> list[tuple[float, float, bool]]:
    """Return (length, height, rotated) tuples to try, biggest-shelf-fit first."""
    base = (inst.length + kerf, inst.width + kerf, False)
    if not allow_rotation or inst.length == inst.width:
        return [base]
    rotated = (inst.width + kerf, inst.length + kerf, True)
    # Prefer the orientation whose height (shelf-direction extent) is smaller,
    # so small offcuts stay small.
    return sorted([base, rotated], key=lambda o: o[1])


def _try_existing_shelves(
    inst: PartInstance,
    orientations: list[tuple[float, float, bool]],
    shelves: list[_Shelf],
    sheet_length: float,
    placements: list[Placement],
) -> bool:
    for w, h, rotated in orientations:
        for shelf in shelves:
            if h <= shelf.height + _EPS and shelf.cursor_x + w <= sheet_length + _EPS:
                placements.append(
                    Placement(
                        instance=inst,
                        x=shelf.cursor_x,
                        y=shelf.y,
                        length=w,
                        width=h,
                        rotated=rotated,
                    )
                )
                shelf.cursor_x += w
                return True
    return False


def _try_new_shelf(
    inst: PartInstance,
    orientations: list[tuple[float, float, bool]],
    shelves: list[_Shelf],
    used_y: float,
    sheet_length: float,
    sheet_width: float,
    placements: list[Placement],
) -> float | None:
    """Open a new shelf for this part. Returns the new `used_y` or `None`."""
    # When opening a new shelf, prefer the orientation that uses up the
    # *least* vertical space — leaves the most room for further shelves.
    for w, h, rotated in sorted(orientations, key=lambda o: o[1]):
        if w <= sheet_length + _EPS and used_y + h <= sheet_width + _EPS:
            shelves.append(_Shelf(y=used_y, height=h, cursor_x=w))
            placements.append(
                Placement(
                    instance=inst,
                    x=0.0,
                    y=used_y,
                    length=w,
                    width=h,
                    rotated=rotated,
                )
            )
            return used_y + h
    return None


def _warn_unsupported(plan: Plan, options: Options) -> None:
    if options.respect_grain:
        logger.warning("respect_grain=True is not yet enforced.")
    if options.trim_edge > 0:
        logger.warning("trim_edge=%s is not yet applied.", options.trim_edge)
    for stock in plan.stocks.values():
        if stock.grain is not None:
            logger.warning(
                "stock %r grain=%r is ignored by the cuts packer.", stock.id, stock.grain
            )
