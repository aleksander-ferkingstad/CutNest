"""Prototype-first packing: a full prototype set on dense front sheets.

The PackingSolver knapsack path (the production behaviour) is gated on the
binary; the NaiveStrategy fallback path runs binary-free.
"""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path

import pytest

from cutnest.expand import PartInstance, Plan, expand
from cutnest.loader import load_project
from cutnest.model import Grain, Options, Stock
from cutnest.pack import packsolver
from cutnest.pack.packsolver import PackSolverStrategy
from cutnest.pack.prototype import PrototypeFirstStrategy, with_all_prototypes
from cutnest.pack.validate import validate_solution
from tests.conftest import NaiveStrategy

REPO = Path(__file__).resolve().parents[1]
KITCHEN = REPO / "benchmarks" / "projects" / "kitchen.toml"

needs_binary = pytest.mark.skipif(
    not packsolver.available(),
    reason="PackingSolver binary not available ($CUTNEST_PACKINGSOLVER_BIN)",
)


def _inst(aid: str, idx: int, name: str, length: float, width: float) -> PartInstance:
    return PartInstance(
        assembly_id=aid,
        assembly_index=idx,
        target_index=0,
        part_id=None,
        part_name=name,
        material="m",
        length=length,
        width=width,
    )


def _proto_on_front(sol, is_proto) -> bool:
    """Every prototype part is placed, and per stock the sheets holding
    prototype parts are the lowest-indexed ones (a contiguous front prefix)."""
    proto_idx_by_stock: dict[str, set[int]] = defaultdict(set)
    seen = 0
    for sheet in sol.sheets:
        for p in sheet.placements:
            if is_proto(p.instance):
                proto_idx_by_stock[sheet.stock_id].add(sheet.index)
                seen += 1
    if seen == 0:
        return False
    return all(idxs == set(range(len(idxs))) for idxs in proto_idx_by_stock.values())


# ---------------------------------------------------------------------------
# PackingSolver knapsack path (production)
# ---------------------------------------------------------------------------


@needs_binary
def test_prototype_kitchen_is_feasible_dense_and_front_loaded() -> None:
    project = load_project(KITCHEN)
    plan = expand(project)
    # The dense knapsack-front path is guillotine-only, so pin the cut method
    # here rather than depending on whatever kitchen.toml currently sets.
    options = project.options.model_copy(update={"cut_method": "guillotine"})
    proto_ids = frozenset(a for a, asm in project.assembly.items() if asm.prototype)
    assert proto_ids, "kitchen.toml should declare a prototype assembly"

    def is_proto(inst: PartInstance) -> bool:
        return inst.assembly_id in proto_ids and inst.assembly_index == 0

    plain = PackSolverStrategy().solve(plan, options)
    proto = PrototypeFirstStrategy(PackSolverStrategy(), proto_ids).solve(plan, options)

    assert not validate_solution(proto, plan, options)
    assert proto.parts_placed == len(plan)  # nothing dropped
    assert _proto_on_front(proto, is_proto)  # a full set on the front sheets
    # Joint knapsack fill keeps the overhead small: at most one extra front
    # sheet per material (kitchen has 3 materials), vs the old +2 / -10pp.
    assert proto.sheets_used <= plain.sheets_used + 3


@needs_binary
def test_prototype_knapsack_respects_grain() -> None:
    # The dense knapsack-front co-pack must honour grain too. Build a grained,
    # prototype-bearing guillotine plan and assert the assembled solution passes
    # the oracle (which now checks grain) with a full prototype set on the front.
    stock = Stock(
        id="s",
        material="m",
        length=2000.0,
        width=1000.0,
        thickness=18.0,
        quantity=10,
        grain="length",
    )

    def mk(idx: int, name: str, length: float, width: float, grain: Grain) -> PartInstance:
        return PartInstance(
            assembly_id="box",
            assembly_index=idx,
            target_index=0,
            part_id=None,
            part_name=name,
            material="m",
            length=length,
            width=width,
            grain=grain,
        )

    instances = tuple(
        p
        for idx in range(3)
        for p in (
            mk(idx, "side", 800.0, 300.0, "length"),  # grain matches stock -> no rotate
            mk(idx, "shelf", 700.0, 250.0, "width"),  # grain crosses stock -> must rotate
        )
    )
    plan = Plan(
        instances=instances,
        stocks={"s": stock},
        by_material={"m": instances},
        stocks_by_material={"m": [stock]},
    )
    options = Options(cut_method="guillotine")

    sol = PrototypeFirstStrategy(PackSolverStrategy(), frozenset({"box"})).solve(plan, options)

    assert not validate_solution(sol, plan, options)  # includes the grain check
    assert sol.parts_placed == len(instances)
    assert _proto_on_front(sol, lambda i: i.assembly_id == "box" and i.assembly_index == 0)


@needs_binary
def test_prototype_tracks_unplaced_parts_when_inventory_is_insufficient() -> None:
    stock = Stock(id="s", material="m", length=600, width=600, thickness=18, quantity=1)
    instances = (
        _inst("box", 0, "panel", 580, 580),
        _inst("box", 0, "panel", 580, 580),
        _inst("box", 1, "panel", 580, 580),
    )
    plan = Plan(instances, {"s": stock}, {"m": instances}, {"m": [stock]})
    options = Options(cut_method="guillotine")

    sol = PrototypeFirstStrategy(PackSolverStrategy(), frozenset({"box"})).solve(plan, options)

    assert not validate_solution(sol, plan, options)
    assert sol.sheets_used == 1
    assert sol.parts_placed == 1
    assert len(sol.unplaced) == 2
    assert any(part.assembly_index == 0 for part in sol.unplaced)


# ---------------------------------------------------------------------------
# NaiveStrategy fallback path (binary-free)
# ---------------------------------------------------------------------------


def test_prototype_fallback_is_feasible_and_front_loaded() -> None:
    stock = Stock(id="s", material="m", length=1000.0, width=1000.0, thickness=18.0, quantity=10)
    proto = [_inst("box", 0, "side", 300.0, 300.0), _inst("box", 0, "back", 200.0, 200.0)]
    bulk = [_inst("box", i, "side", 300.0, 300.0) for i in range(1, 4)]
    bulk += [_inst("box", i, "back", 200.0, 200.0) for i in range(1, 4)]
    instances = tuple(proto + bulk)
    plan = Plan(
        instances=instances,
        stocks={"s": stock},
        by_material={"m": instances},
        stocks_by_material={"m": [stock]},
    )
    options = Options(cut_method="guillotine")

    sol = PrototypeFirstStrategy(NaiveStrategy(), frozenset({"box"})).solve(plan, options)

    assert not validate_solution(sol, plan, options)
    assert sol.parts_placed == len(instances)
    assert _proto_on_front(sol, lambda i: i.assembly_id == "box" and i.assembly_index == 0)


def test_prototype_fallback_respects_inventory() -> None:
    # quantity=1: the proto sheet is the only sheet; the overflow bulk cannot
    # open a second sheet and must strand as unplaced, not over-allocate.
    stock = Stock(id="s", material="m", length=600.0, width=600.0, thickness=18.0, quantity=1)
    proto = [_inst("box", 0, "panel", 580.0, 580.0)]
    bulk = [_inst("box", 1, "panel", 580.0, 580.0)]
    instances = tuple(proto + bulk)
    plan = Plan(
        instances=instances,
        stocks={"s": stock},
        by_material={"m": instances},
        stocks_by_material={"m": [stock]},
    )
    options = Options(cut_method="guillotine")

    sol = PrototypeFirstStrategy(NaiveStrategy(), frozenset({"box"})).solve(plan, options)

    assert not validate_solution(sol, plan, options)
    assert sol.sheets_used == 1
    assert len(sol.unplaced) == 1


def test_prototype_without_fill_keeps_bulk_off_front_sheets() -> None:
    # Two 400x400 parts per copy; one copy fits with room to spare on a
    # 1000x1000 sheet, so the default gap fill would pull bulk parts forward.
    stock = Stock(id="s", material="m", length=1000, width=1000, thickness=18, quantity=5)
    proto = [_inst("a", 0, "p", 400, 400) for _ in range(2)]
    bulk = [_inst("a", i, "p", 400, 400) for i in (1, 2) for _ in range(2)]
    instances = tuple(proto + bulk)
    plan = Plan(
        instances=instances,
        stocks={"s": stock},
        by_material={"m": instances},
        stocks_by_material={"m": [stock]},
    )
    options = Options(cut_method="guillotine")
    inner = PackSolverStrategy() if packsolver.available() else NaiveStrategy()

    sol = PrototypeFirstStrategy(inner, frozenset({"a"}), fill_gaps=False).solve(plan, options)

    assert not validate_solution(sol, plan, options)
    assert sol.parts_placed == len(plan)
    front = sol.sheets[0]
    assert {p.instance.assembly_index for p in front.placements} == {0}
    assert {id(p.instance) for p in front.placements} == {id(i) for i in proto}


def test_with_all_prototypes_marks_every_assembly() -> None:
    project = load_project(KITCHEN)
    marked = with_all_prototypes(project)

    assert all(asm.prototype for asm in marked.assembly.values())
    assert not all(asm.prototype for asm in project.assembly.values())
