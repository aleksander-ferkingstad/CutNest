"""Prototype-first packing with stub fill.

Packs one copy of each prototype assembly first (sheets appear at the
front), then greedily fills any remaining space on those sheets with
bulk parts before opening new sheets for the overflow.

Workflow:
  Phase 1 : pack prototype index-0 instances → proto sheets
  Phase 1.5: for each proto sheet's largest free region, try to fit
             bulk instances of the same stock type into that region
             (virtual sub-plan, no trim, inner strategy)
  Phase 2 : pack remaining bulk instances on fresh sheets

Sheet overhead vs pure yield = only the space that genuinely can't be
filled by bulk parts in the stub regions.  A stub region that fits one
or more bulk parts reclaims that space; a stub too small for any bulk
part remains wasted — but that was always the case for that offcut.

The packer re-sorts parts on every beam step, so instance ordering alone
cannot enforce early placement; the two-phase split is the only way to
guarantee prototype sheets appear first.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import replace

from cutnest.expand import PartInstance, Plan
from cutnest.model import Options, Stock
from cutnest.pack.base import Placement, Sheet, Solution, Strategy
from cutnest.pack.cut_tree import NonGuillotinableError, Region, largest_offcut_per_sheet

_EPS = 1e-6


def _kerf_inset(region: Region, sheet: Sheet, kerf: float) -> Region | None:
    """Shrink an offcut region by ``kerf`` on each side that borders an internal
    cut face (a placed part), leaving sides at the sheet's usable edge un-inset.

    The cut tree recovers an offcut flush against the prototype part it abuts
    (placements carry no kerf), so packing a bulk part at the raw region origin
    leaves a zero gap where the saw needs a full kerf pass. Insetting reserves
    that gap on the part-facing sides only -- sheet edges need none. Returns
    ``None`` if the region degenerates to nothing.
    """
    if kerf <= 0:
        return region
    x0, y0 = region.x, region.y
    x1, y1 = region.x + region.length, region.y + region.width
    if x0 > _EPS:  # left side abuts a part, not the sheet edge
        x0 += kerf
    if y0 > _EPS:  # bottom side abuts a part
        y0 += kerf
    if x1 < sheet.length - _EPS:  # right side abuts a part
        x1 -= kerf
    if y1 < sheet.width - _EPS:  # top side abuts a part
        y1 -= kerf
    if x1 - x0 <= _EPS or y1 - y0 <= _EPS:
        return None
    return Region(x0, y0, x1 - x0, y1 - y0)


def _sub_plan(
    instances: list[PartInstance],
    stocks: dict,
    stocks_by_material: dict | None = None,
) -> Plan:
    by_material: dict[str, list[PartInstance]] = defaultdict(list)
    for inst in instances:
        by_material[inst.material].append(inst)
    if stocks_by_material is None:
        sbm: dict = defaultdict(list)
        for stk in stocks.values():
            sbm[stk.material].append(stk)
        stocks_by_material = dict(sbm)
    return Plan(
        instances=tuple(instances),
        stocks=stocks,
        by_material={mat: tuple(parts) for mat, parts in by_material.items()},
        stocks_by_material=stocks_by_material,
    )


def _offset_sheets(sheets: tuple[Sheet, ...], offsets: dict[str, int]) -> list[Sheet]:
    return [
        Sheet(
            stock_id=s.stock_id,
            index=s.index + offsets.get(s.stock_id, 0),
            length=s.length,
            width=s.width,
            placements=s.placements,
            trim_edge=s.trim_edge,
        )
        for s in sheets
    ]


def _fill_stubs(
    proto_sol: Solution,
    bulk_insts: list[PartInstance],
    stocks: dict,
    options: Options,
    inner: Strategy,
) -> tuple[list[Sheet], list[PartInstance]]:
    """Pack bulk instances into leftover space on prototype sheets.

    Returns (updated_proto_sheets, remaining_bulk) — updated sheets have
    extra placements wherever bulk parts fit; remaining_bulk holds those
    that didn't fit in any stub.
    """
    if not bulk_insts:
        return list(proto_sol.sheets), []

    try:
        stub_candidates = [
            (sheet, region)
            for sheet, region in largest_offcut_per_sheet(proto_sol.sheets, min_side=0)
            if region is not None and region.area > 0
        ]
    except NonGuillotinableError:
        return list(proto_sol.sheets), bulk_insts

    stub_candidates.sort(key=lambda sr: sr[1].area, reverse=True)

    remaining = list(bulk_insts)
    sheet_map: dict[tuple[str, int], Sheet] = {
        (s.stock_id, s.index): s for s in proto_sol.sheets
    }
    stub_options = options.model_copy(update={"trim_edge": 0.0})

    for stub_sheet, region in stub_candidates:
        if not remaining:
            break

        # Reserve a kerf gap on the sides where the offcut abuts the prototype
        # part, so bulk parts don't land flush against it (un-cuttable).
        inset = _kerf_inset(region, stub_sheet, options.kerf)
        if inset is None:
            continue

        original_stock = stocks[stub_sheet.stock_id]
        stub_material = original_stock.material
        matching = [inst for inst in remaining if inst.material == stub_material]
        if not matching:
            continue

        stub_id = f"__stub_{stub_sheet.stock_id}_{stub_sheet.index}"

        stub_stock = Stock.model_validate({
            "id": stub_id,
            "material": stub_id,  # unique key so inner packer routes only to this stub
            "length": inset.length,
            "width": inset.width,
            "thickness": original_stock.thickness,
            "quantity": 1,
            # Preserve the real stock's grain so grain-locked parts dropped into
            # the stub are oriented the same way they would be on a full sheet.
            "grain": original_stock.grain,
        })

        # Remap material so the inner packer routes instances to the stub stock.
        # Key the back-map by object identity: two physically distinct bulk
        # parts of the same shape are value-equal (PartInstance is a frozen
        # dataclass), so a value-keyed map would collapse them and a placed
        # part would evict its unplaced sibling from `remaining` too.
        remap: dict[int, PartInstance] = {}
        remapped: list[PartInstance] = []
        for inst in matching:
            r = replace(inst, material=stub_id)
            remap[id(r)] = inst
            remapped.append(r)

        stub_plan = _sub_plan(remapped, {stub_id: stub_stock})
        stub_sol = inner.solve(stub_plan, stub_options)

        if not stub_sol.sheets:
            continue

        filled = stub_sol.sheets[0]
        new_placements = tuple(
            Placement(
                instance=remap.get(id(p.instance), p.instance),
                x=inset.x + p.x,
                y=inset.y + p.y,
                length=p.length,
                width=p.width,
                rotated=p.rotated,
            )
            for p in filled.placements
        )

        key = (stub_sheet.stock_id, stub_sheet.index)
        current = sheet_map[key]
        sheet_map[key] = Sheet(
            stock_id=current.stock_id,
            index=current.index,
            length=current.length,
            width=current.width,
            placements=current.placements + new_placements,
            trim_edge=current.trim_edge,
        )

        placed_ids = {id(remap.get(id(p.instance), p.instance)) for p in filled.placements}
        remaining = [inst for inst in remaining if id(inst) not in placed_ids]

    updated = [sheet_map.get((s.stock_id, s.index), s) for s in proto_sol.sheets]
    return updated, remaining


class PrototypeFirstStrategy:
    """Pack prototype copy-0 instances first, fill stubs, then overflow bulk.

    Phase 1: prototype instances get dedicated sheets at the front.
    Phase 1.5: bulk instances fill any remaining space on those sheets.
    Phase 2: leftover bulk instances pack onto fresh sheets after the protos.
    """

    def __init__(self, inner: Strategy, prototype_ids: frozenset[str]) -> None:
        self._inner = inner
        self._prototype_ids = prototype_ids
        self.name = inner.name

    def solve(self, plan: Plan, options: Options) -> Solution:
        proto_insts = [
            inst for inst in plan.instances
            if inst.assembly_id in self._prototype_ids and inst.assembly_index == 0
        ]
        bulk_insts = [
            inst for inst in plan.instances
            if not (inst.assembly_id in self._prototype_ids and inst.assembly_index == 0)
        ]

        if not proto_insts:
            return self._inner.solve(plan, options)

        proto_sol = self._inner.solve(
            _sub_plan(proto_insts, plan.stocks, plan.stocks_by_material), options
        )

        # Fill remaining space on proto sheets with bulk parts
        proto_sheets, remaining_bulk = _fill_stubs(
            proto_sol, bulk_insts, plan.stocks, options, self._inner
        )

        if not remaining_bulk:
            return Solution(
                strategy=self.name,
                sheets=tuple(proto_sheets),
                unplaced=tuple(proto_sol.unplaced),
            )

        # Offset overflow sheets to come after the proto sheets
        offsets: dict[str, int] = defaultdict(int)
        for sheet in proto_sheets:
            offsets[sheet.stock_id] = max(offsets[sheet.stock_id], sheet.index + 1)

        # The proto phase already consumed sheets of these stocks; the overflow
        # solve must see the *remaining* inventory, or it would re-open each
        # stock up to its full quantity again and emit more sheets than the shop
        # owns. Stocks fully consumed by the proto phase are dropped, so their
        # overflow parts strand as unplaced rather than over-allocating.
        proto_used = Counter(s.stock_id for s in proto_sheets)
        reduced_stocks = {
            sid: stk.model_copy(update={"quantity": stk.quantity - proto_used.get(sid, 0)})
            for sid, stk in plan.stocks.items()
            if stk.quantity - proto_used.get(sid, 0) > 0
        }
        reduced_sbm = {
            mat: [reduced_stocks[s.id] for s in stocks if s.id in reduced_stocks]
            for mat, stocks in plan.stocks_by_material.items()
        }

        bulk_sol = self._inner.solve(
            _sub_plan(remaining_bulk, reduced_stocks, reduced_sbm), options
        )
        overflow_sheets = _offset_sheets(bulk_sol.sheets, offsets)
        all_unplaced = list(proto_sol.unplaced) + list(bulk_sol.unplaced)

        return Solution(
            strategy=self.name,
            sheets=tuple(proto_sheets) + tuple(overflow_sheets),
            unplaced=tuple(all_unplaced),
        )
