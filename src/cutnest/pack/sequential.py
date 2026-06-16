"""Sequential assembly packer.

Packs each assembly group onto dedicated sheets in declaration order so
parts for assembly A are fully cut before any sheet is opened for
assembly B.  Workflow: cut A → assemble A → cut B → assemble B → …

Sheet count is equal to or higher than the global optimum; the trade is
workflow safety for yield.
"""

from __future__ import annotations

from collections import defaultdict

from cutnest.expand import PartInstance, Plan
from cutnest.model import Options
from cutnest.pack.base import Sheet, Solution
from cutnest.pack.cuts import CutsStrategy

_inner = CutsStrategy()


class SequentialStrategy:
    """Pack each assembly group onto dedicated sheets, in declaration order."""

    name = "sequential"

    def solve(self, plan: Plan, options: Options) -> Solution:
        # Group instances by (assembly_id, assembly_index) so each individual
        # copy of an assembly is its own batch.  Preserves declaration order.
        assembly_order: list[tuple[str, int]] = []
        groups: dict[tuple[str, int], list[PartInstance]] = defaultdict(list)
        for inst in plan.instances:
            key = (inst.assembly_id, inst.assembly_index)
            if key not in groups:
                assembly_order.append(key)
            groups[key].append(inst)

        sheet_offset: dict[str, int] = defaultdict(int)
        all_sheets: list[Sheet] = []
        all_unplaced: list[PartInstance] = []

        for aid in assembly_order:
            instances = groups[aid]
            sub_buckets: dict[str, list[PartInstance]] = defaultdict(list)
            for inst in instances:
                sub_buckets[inst.stock_id].append(inst)
            sub_plan = Plan(
                instances=tuple(instances),
                stocks=plan.stocks,
                by_stock={sid: tuple(parts) for sid, parts in sub_buckets.items()},
            )
            sub_sol = _inner.solve(sub_plan, options)

            for sheet in sub_sol.sheets:
                all_sheets.append(
                    Sheet(
                        stock_id=sheet.stock_id,
                        index=sheet.index + sheet_offset[sheet.stock_id],
                        length=sheet.length,
                        width=sheet.width,
                        placements=sheet.placements,
                        trim_edge=sheet.trim_edge,
                    )
                )
            for stock_id, count in sub_sol.sheets_per_stock().items():
                sheet_offset[stock_id] += count

            all_unplaced.extend(sub_sol.unplaced)

        return Solution(
            strategy=self.name,
            sheets=tuple(all_sheets),
            unplaced=tuple(all_unplaced),
        )
