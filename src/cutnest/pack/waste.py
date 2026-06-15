"""Rectpack-backed guillotine packers.

This module wraps the ``rectpack`` library's guillotine algorithms as
:class:`~cutnest.pack.base.Strategy` objects. There are 18 guillotine
variants in rectpack (3 placement rules x 6 split rules), and the
output of each is sensitive to the input order, so we register them
across 5 standard part orderings -- 90 candidates in total. The
ranking key picks the best one per project; the rest add diversity
without affecting correctness.

:class:`WasteStrategy` is kept as a back-compat alias for
``RectpackStrategy(GuillotineBssfSas, _order_native, "waste")``: the
one specific (algorithm, order) combination that this module shipped
with originally.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Callable
from typing import Any

from rectpack import GuillotineBssfSas, newPacker  # type: ignore[import-untyped]

from cutnest.expand import PartInstance, Plan
from cutnest.model import Grain, Options
from cutnest.pack.base import Placement, Sheet, Solution, lock_rotation

logger = logging.getLogger(__name__)


# Input-order helpers ---------------------------------------------------------
#
# rectpack processes parts in the order they're added, and the choice
# of order is often the single biggest determinant of layout quality
# for a greedy packer. We feed each variant five canonical orderings;
# downstream ranking picks the best.
#
# All orderings tie-break on ``target_index`` so two parts of identical
# shape land in a deterministic order across runs.

_InputOrder = Callable[[list[PartInstance]], list[PartInstance]]


def _order_native(instances: list[PartInstance]) -> list[PartInstance]:
    """Preserve the caller's order (i.e. ``Plan.by_stock`` iteration order)."""
    return list(instances)


def _order_area(instances: list[PartInstance]) -> list[PartInstance]:
    """Largest area first."""
    return sorted(instances, key=lambda p: (-p.length * p.width, p.target_index))


def _order_long_side(instances: list[PartInstance]) -> list[PartInstance]:
    """Longest side first (classic Decreasing-Height ordering)."""
    return sorted(instances, key=lambda p: (-max(p.length, p.width), p.target_index))


def _order_short_side(instances: list[PartInstance]) -> list[PartInstance]:
    """Longest *short* side first -- favours less-sliver-like parts."""
    return sorted(instances, key=lambda p: (-min(p.length, p.width), p.target_index))


def _order_perimeter(instances: list[PartInstance]) -> list[PartInstance]:
    """Largest perimeter first -- mixes length and width into one signal."""
    return sorted(instances, key=lambda p: (-(p.length + p.width), p.target_index))


INPUT_ORDERS: dict[str, _InputOrder] = {
    "native": _order_native,
    "area": _order_area,
    "long": _order_long_side,
    "short": _order_short_side,
    "perim": _order_perimeter,
}


class RectpackStrategy:
    """Parametric wrapper around a single rectpack guillotine variant.

    Each instance is fully described by its ``(pack_algo, input_order,
    name)`` triple. Per-stock bucketing, kerf inflation, grain locking
    and rotation handling are all delegated to :func:`_pack_stock` so
    every variant shares the same plumbing; only the rectpack
    algorithm class and the input ordering differ.
    """

    def __init__(self, pack_algo: type[Any], input_order: _InputOrder, name: str) -> None:
        self.pack_algo = pack_algo
        self.input_order = input_order
        self.name = name

    def solve(self, plan: Plan, options: Options) -> Solution:
        _warn_unsupported(plan, options)

        all_sheets: list[Sheet] = []
        all_unplaced: list[PartInstance] = []

        for stock_id, instances in plan.by_stock.items():
            stock = plan.stocks[stock_id]
            ordered = self.input_order(list(instances))
            sheets, unplaced = _pack_stock(
                stock_id,
                stock.length,
                stock.width,
                stock.quantity,
                ordered,
                options,
                pack_algo=self.pack_algo,
                stock_grain=stock.grain,
            )
            all_sheets.extend(sheets)
            all_unplaced.extend(unplaced)

        return Solution(
            strategy=self.name,
            sheets=tuple(all_sheets),
            unplaced=tuple(all_unplaced),
        )


class WasteStrategy(RectpackStrategy):
    """Back-compat alias: ``GuillotineBssfSas`` with native input order.

    Preserved as a distinct class so existing imports (``from
    cutnest.pack.waste import WasteStrategy``) keep working and
    ``isinstance(s, WasteStrategy)`` in tests stays meaningful. The
    behaviour is identical to ``RectpackStrategy(GuillotineBssfSas,
    _order_native, \"waste\")``.
    """

    def __init__(self) -> None:
        super().__init__(GuillotineBssfSas, _order_native, "waste")


def _warn_unsupported(plan: Plan, options: Options) -> None:
    del plan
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
    instances: list[PartInstance],
    options: Options,
    *,
    pack_algo: type[Any],
    stock_grain: Grain | None = None,
) -> tuple[list[Sheet], list[PartInstance]]:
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
    # -- a conservative loss the user accepts by setting respect_grain.
    locks: list[bool | None] = [
        lock_rotation(inst, stock_grain) if options.respect_grain and inst.grain else None
        for inst in instances
    ]
    has_lock = any(lock is not None for lock in locks)
    if has_lock and options.allow_rotation:
        logger.warning(
            "respect_grain disabled rotation in the rectpack packer for stock %r; "
            "non-grain-locked parts in this bucket are also pinned.",
            stock_id,
        )
    rotation_enabled = options.allow_rotation and not has_lock

    packer: Any = newPacker(
        pack_algo=pack_algo,  # pyright: ignore[reportArgumentType]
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
            # occupies the top-left of that cell -- strip the kerf so the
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
