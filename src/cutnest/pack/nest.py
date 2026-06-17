"""Free (non-guillotine) nesting packer for CNC / water jet / laser.

When the machine can cut arbitrary outlines there's no full-pass guillotine
constraint, so parts can be nested freely. ``rectpack``'s MaxRects/Skyline
algorithms produce tight non-guillotine layouts -- but each only fills a
*fixed* set of bins greedily; none tries to *minimize* the number of sheets.

:class:`NestStrategy` adds that: per stock it searches the sheet count upward
from the area lower bound and, at each count ``k``, tries several
(algorithm, input-order) combinations packing into exactly ``k`` bins. The
first ``k`` at which some combination fits every part is the fewest sheets the
greedy family can achieve -- a real improvement over filling ``quantity`` bins
and accepting whatever falls out. If even the full stock can't hold everything,
it falls back to the layout that leaves the fewest parts unplaced.

This is the ``free`` cut method's solver. Layout quality is bounded by the
greedy packers; a stronger nester (LNS, or wrapping PackingSolver) is a
documented future step (see ``docs/optimizer-architecture.md``).
"""

from __future__ import annotations

import logging
import math

from rectpack import (  # type: ignore[import-untyped]
    MaxRectsBaf,
    MaxRectsBl,
    MaxRectsBlsf,
    MaxRectsBssf,
    SkylineBl,
    SkylineMwfl,
)

from cutnest.expand import PartInstance, Plan
from cutnest.model import Options
from cutnest.pack.base import Sheet, Solution
from cutnest.pack.waste import INPUT_ORDERS, _pack_stock, grain_lock_disables_rotation

logger = logging.getLogger(__name__)

# Non-guillotine packers tried at each candidate sheet count. MaxRects is the
# strongest general free packer; Skyline adds cheap diversity. More variants =
# a better chance of fitting into fewer sheets, at a small, bounded time cost
# (rectpack is fast and each pack is independent).
_NEST_ALGOS = (
    MaxRectsBssf,
    MaxRectsBaf,
    MaxRectsBl,
    MaxRectsBlsf,
    SkylineMwfl,
    SkylineBl,
)


class NestStrategy:
    """Sheet-count-minimizing free nester. See module docstring."""

    name = "nest"

    def solve(self, plan: Plan, options: Options) -> Solution:
        all_sheets: list[Sheet] = []
        all_unplaced: list[PartInstance] = []
        for material, instances in plan.by_material.items():
            pool = sorted(plan.stocks_by_material[material], key=lambda s: s.length * s.width)
            remaining = list(instances)
            for stock in pool:
                if not remaining:
                    break
                sheets, remaining = _nest_stock(
                    stock_id=stock.id,
                    sheet_length=stock.length,
                    sheet_width=stock.width,
                    quantity=stock.quantity,
                    trim=options.trim_edge,
                    instances=remaining,
                    options=options,
                    stock_grain=stock.grain,
                )
                all_sheets.extend(sheets)
            all_unplaced.extend(remaining)

        reindexed = [
            Sheet(
                stock_id=s.stock_id,
                index=i,
                length=s.length,
                width=s.width,
                placements=s.placements,
                trim_edge=s.trim_edge,
            )
            for i, s in enumerate(all_sheets)
        ]
        return Solution(strategy=self.name, sheets=tuple(reindexed), unplaced=tuple(all_unplaced))


def _nest_stock(
    *,
    stock_id: str,
    sheet_length: float,
    sheet_width: float,
    quantity: int,
    trim: float,
    instances: list[PartInstance],
    options: Options,
    stock_grain,
) -> tuple[list[Sheet], list[PartInstance]]:
    """Pack one stock into the fewest sheets the greedy nesters can manage."""
    if not instances:
        return [], []

    # The nester tries dozens of (algo, order, sheet-count) combinations per
    # stock, each of which would otherwise re-log the grain-lock warning. Emit
    # it once here and suppress it in the inner packs.
    if grain_lock_disables_rotation(instances, options):
        logger.warning(
            "respect_grain disabled rotation in the free nester for stock %r; "
            "non-grain-locked parts in this bucket are also pinned.",
            stock_id,
        )

    usable_area = (sheet_length - 2 * trim) * (sheet_width - 2 * trim)
    part_area = sum(p.length * p.width for p in instances)
    k0 = max(1, math.ceil(part_area / usable_area)) if usable_area > 0 else 1

    # Search the sheet count upward from the area lower bound; the first count
    # at which any (algo, order) fits everything is the greedy minimum.
    for k in range(k0, quantity + 1):
        fit = _best_fit_into(
            stock_id, sheet_length, sheet_width, k, instances, options, stock_grain
        )
        if fit is not None:
            return fit, []

    # Can't fit everything even using the whole stock: keep the attempt that
    # strands the fewest parts.
    best: tuple[list[Sheet], list[PartInstance]] | None = None
    for algo in _NEST_ALGOS:
        for order_fn in INPUT_ORDERS.values():
            sheets, unplaced = _pack_stock(
                stock_id,
                sheet_length,
                sheet_width,
                quantity,
                order_fn(instances),
                options,
                pack_algo=algo,
                stock_grain=stock_grain,
                warn_on_grain_lock=False,
            )
            if best is None or len(unplaced) < len(best[1]):
                best = (sheets, unplaced)
    assert best is not None
    return best


def _best_fit_into(
    stock_id: str,
    sheet_length: float,
    sheet_width: float,
    k: int,
    instances: list[PartInstance],
    options: Options,
    stock_grain,
) -> list[Sheet] | None:
    """Tightest layout that fits all parts into ``k`` bins, or None if none do."""
    best: list[Sheet] | None = None
    for algo in _NEST_ALGOS:
        for order_fn in INPUT_ORDERS.values():
            sheets, unplaced = _pack_stock(
                stock_id,
                sheet_length,
                sheet_width,
                k,
                order_fn(instances),
                options,
                pack_algo=algo,
                stock_grain=stock_grain,
                warn_on_grain_lock=False,
            )
            if not unplaced and (best is None or len(sheets) < len(best)):
                best = sheets
    return best
