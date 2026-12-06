"""Shared test helpers."""

from __future__ import annotations

from pathlib import Path

from cutnest.expand import Plan
from cutnest.model import Options
from cutnest.pack.base import Placement, Sheet, Solution, lock_rotation

REPO_ROOT = Path(__file__).resolve().parents[1]
SAMPLE_CUTLIST = REPO_ROOT / "tests" / "fixtures" / "sample_cutlist.toml"

_EPS = 1e-9


class NaiveStrategy:
    """A tiny deterministic shelf packer — TEST INFRASTRUCTURE ONLY.

    The shipped engine is PackingSolver (an external binary). This pure-Python
    packer exists so the front-end tests (export / render / cut-tree / prototype
    geometry) can produce a *valid* :class:`~cutnest.pack.base.Solution` without
    the binary present, deterministically and fast. It is intentionally simple:
    decreasing-height-free first-fit shelves, rotating only grain-locked parts; it
    honours kerf, trim, grain, and ``stock.quantity`` and is guillotine by
    construction, so its output passes
    :func:`cutnest.pack.validate.validate_solution`. It is *not* a quality
    packer and must never be used to assert sheet counts.
    """

    name = "naive"

    def available(self) -> bool:
        return True  # pure-Python; no external binary

    def solve(self, plan: Plan, options: Options) -> Solution:
        kerf, trim = options.kerf, options.trim_edge
        all_sheets: list[Sheet] = []
        all_unplaced = []
        for material, instances in plan.by_material.items():
            remaining = list(instances)
            stocks = sorted(plan.stocks_by_material[material], key=lambda s: s.length * s.width)
            for stock in stocks:
                if not remaining:
                    break
                usable_l = stock.length - 2 * trim
                usable_w = stock.width - 2 * trim
                used = 0
                while remaining and used < stock.quantity:
                    placements, leftover = self._pack_one_sheet(
                        remaining, usable_l, usable_w, kerf, stock.grain
                    )
                    if not placements:
                        break  # nothing else fits a fresh sheet
                    all_sheets.append(
                        Sheet(stock.id, 0, usable_l, usable_w, tuple(placements), trim)
                    )
                    used += 1
                    remaining = leftover
            all_unplaced.extend(remaining)
        reindexed = [
            Sheet(s.stock_id, i, s.length, s.width, s.placements, s.trim_edge)
            for i, s in enumerate(all_sheets)
        ]
        return Solution(strategy=self.name, sheets=tuple(reindexed), unplaced=tuple(all_unplaced))

    @staticmethod
    def _pack_one_sheet(insts, usable_l, usable_w, kerf, stock_grain=None):
        placements: list[Placement] = []
        leftover = []
        shelf_y = shelf_h = cursor_x = 0.0
        opened = False
        for inst in insts:
            rot = bool(lock_rotation(inst, stock_grain))
            pl, pw = (inst.width, inst.length) if rot else (inst.length, inst.width)
            if pl > usable_l + _EPS or pw > usable_w + _EPS:
                leftover.append(inst)
                continue
            if opened and cursor_x + pl <= usable_l + _EPS and pw <= shelf_h + _EPS:
                placements.append(Placement(inst, cursor_x, shelf_y, pl, pw, rot))
                cursor_x += pl + kerf
                continue
            new_y = (shelf_y + shelf_h + kerf) if opened else 0.0
            if new_y + pw <= usable_w + _EPS:
                shelf_y, shelf_h, cursor_x, opened = new_y, pw, 0.0, True
                placements.append(Placement(inst, cursor_x, shelf_y, pl, pw, rot))
                cursor_x += pl + kerf
            else:
                leftover.append(inst)
        return placements, leftover
