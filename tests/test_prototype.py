"""Prototype-first packing: a full prototype set on dense front sheets.

The PackingSolver knapsack path (the production behaviour) is gated on the
binary; the NaiveStrategy fallback path runs binary-free.
"""

from __future__ import annotations

import subprocess
from collections import defaultdict
from dataclasses import replace
from pathlib import Path

import pytest

from cutnest.expand import PartInstance, Plan, expand
from cutnest.loader import load_project
from cutnest.model import Grain, Options, Stock
from cutnest.pack import packsolver
from cutnest.pack.base import Placement, Sheet
from cutnest.pack.cut_metrics import estimate_manual_cut_metrics
from cutnest.pack.packsolver import PackSolverStrategy
from cutnest.pack.prototype import PrototypeFirstStrategy, _front_load, with_all_prototypes
from cutnest.pack.validate import validate_solution
from tests.conftest import NaiveStrategy

REPO = Path(__file__).resolve().parents[1]
KITCHEN = REPO / "benchmarks" / "projects" / "kitchen.toml"

needs_binary = pytest.mark.skipif(
    not packsolver.available(),
    reason="PackingSolver binary not available ($CUTNEST_PACKINGSOLVER_BIN)",
)


def _inst(
    aid: str, idx: int, name: str, length: float, width: float, *, material: str = "m"
) -> PartInstance:
    return PartInstance(
        assembly_id=aid,
        assembly_index=idx,
        target_index=0,
        part_id=None,
        part_name=name,
        material=material,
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
def test_prototype_fill_compares_the_whole_material_plan(monkeypatch: pytest.MonkeyPatch) -> None:
    stock = Stock(
        id="sheet", material="m", length=100, width=100, thickness=18, quantity=3, grain="length"
    )
    proto, a, b, c = (
        replace(_inst("box", index, name, length, width), grain="length")
        for index, name, length, width in (
            (0, "prototype", 60, 60),
            (1, "a", 40, 100),
            (1, "b", 60, 40),
            (1, "c", 60, 70),
        )
    )
    instances = (proto, a, b, c)
    plan = Plan(instances, {stock.id: stock}, {"m": instances}, {"m": [stock]})

    def candidate(_proto, _bulk, selected_stock, _n_bins, _options, _time_limit, *, profit_floor=0):
        if profit_floor:
            part, x, y, remaining = b, 0, 60, [a, c]
        else:
            part, x, y, remaining = a, 60, 0, [b, c]
        sheet = Sheet(
            selected_stock.id,
            0,
            100,
            100,
            (
                Placement(proto, 0, 0, 60, 60, False),
                Placement(part, x, y, part.length, part.width, False),
            ),
        )
        return [sheet], remaining, []

    monkeypatch.setattr(packsolver, "knapsack_front", candidate)
    options = Options(cut_method="guillotine", objective="sheets")

    solution = PrototypeFirstStrategy(PackSolverStrategy(), frozenset({"box"})).solve(plan, options)

    assert not validate_solution(solution, plan, options)
    assert solution.parts_placed == len(instances)
    assert solution.sheets_used == 2
    assert {placement.instance.part_name for placement in solution.sheets[0].placements} == {
        "prototype",
        "b",
    }


@needs_binary
def test_whole_material_saves_a_sheet_with_a_larger_prototype_front() -> None:
    # Two 40 strips on a dedicated front strand the two 60 strips on separate
    # sheets. Two 40+60 pairs fit the actual inventory, alongside one full panel.
    stock = Stock(id="s", material="m", length=100, width=100, thickness=18, quantity=3)
    instances = tuple(
        replace(_inst("box", idx, "panel", length, 100), grain="length")
        for idx, length in [(1, 100), (0, 40), (0, 40), (1, 60), (1, 60)]
    )
    plan = Plan(instances, {"s": stock}, {"m": instances}, {"m": [stock]})
    options = Options()
    solution = PrototypeFirstStrategy(PackSolverStrategy(), frozenset({"box"})).solve(plan, options)

    assert not validate_solution(solution, plan, options)
    assert not solution.unplaced
    assert [s.index for s in solution.sheets] == [0, 1, 2]
    assert [p.instance.length for p in solution.sheets[2].placements] == [100]
    for sheet in solution.sheets[:2]:
        assert sorted(p.instance.length for p in sheet.placements) == [40, 60]


def test_front_load_matches_quantities_and_preserves_instance_identity() -> None:
    # Two distinct instances compare equal. Neither a grain-locked replacement
    # nor a single spare is enough to group both prototypes on one sheet.
    a, b = (_inst("box", 0, "side", 40, 100) for _ in range(2))
    x, y = (_inst("box", 1, "side", 40, 100) for _ in range(2))
    locked = replace(x, grain="length")

    def sheet(index: int, *parts: PartInstance) -> Sheet:
        placements = tuple(Placement(p, 40 * i, 0, 40, 100, False) for i, p in enumerate(parts))
        return Sheet("s", index, 100, 100, placements)

    sheets = (sheet(0, a, locked), sheet(1, b), sheet(2, x, y))
    fronts, rest = _front_load(sheets, [a, b])

    assert [s.index for s in fronts] == [2]
    assert [s.index for s in rest] == [0, 1]
    assert {id(p.instance) for p in fronts[0].placements} == {id(a), id(b)}
    assert rest[0].placements[1].instance is locked
    assert {id(p.instance) for s in rest for p in s.placements} == {id(x), id(y), id(locked)}
    assert sheets[0].placements[0].instance is a


@needs_binary
def test_prototype_priority_exceeds_total_bulk_profit() -> None:
    stock = Stock(id="sheet", material="m", length=200_000, width=200_000, thickness=18, quantity=2)
    instances = tuple(_inst("box", index, "panel", 100_000, 200_000) for index in (0, 1, 1))
    plan = Plan(instances, {stock.id: stock}, {"m": instances}, {"m": [stock]})
    options = Options(cut_method="guillotine", objective="sheets")

    solution = PrototypeFirstStrategy(PackSolverStrategy(), frozenset({"box"})).solve(plan, options)

    assert not validate_solution(solution, plan, options)
    assert {p.instance.assembly_index for p in solution.sheets[0].placements} == {0, 1}
    assert solution.sheets_used == 2


@needs_binary
@pytest.mark.parametrize("prefer_fewer_cuts", [False, True])
def test_prototype_fill_breaks_equal_material_ties_on_work_when_requested(
    monkeypatch: pytest.MonkeyPatch, prefer_fewer_cuts: bool
) -> None:
    stock = Stock(id="sheet", material="m", length=100, width=100, thickness=18, quantity=2)
    proto, a, b = (
        _inst("box", index, name, length, 20)
        for index, name, length in ((0, "prototype", 20), (1, "a", 40), (1, "b", 40))
    )
    instances = (proto, a, b)
    plan = Plan(instances, {stock.id: stock}, {"m": instances}, {"m": [stock]})

    def candidate(_proto, _bulk, selected_stock, _n_bins, _options, _time_limit, *, profit_floor=0):
        positions = ((0, 0), (20, 0), (60, 0)) if profit_floor else ((0, 0), (0, 20), (0, 40))
        placements = tuple(
            Placement(inst, x, y, inst.length, inst.width, False)
            for inst, (x, y) in zip(instances, positions, strict=True)
        )
        return [Sheet(selected_stock.id, 0, 100, 100, placements)], [], []

    monkeypatch.setattr(packsolver, "knapsack_front", candidate)
    options = Options(prefer_fewer_cuts=prefer_fewer_cuts)
    solution = PrototypeFirstStrategy(PackSolverStrategy(), frozenset({"box"})).solve(plan, options)

    assert not validate_solution(solution, plan, options)
    assert solution.sheets_used == 1
    work = estimate_manual_cut_metrics(solution.sheets)
    assert (work.job_settings, work.cuts) == ((2, 3) if prefer_fewer_cuts else (3, 5))


@needs_binary
def test_invalid_prototype_fill_is_rejected(monkeypatch: pytest.MonkeyPatch, caplog) -> None:
    stock = Stock(id="sheet", material="m", length=100, width=100, thickness=18, quantity=2)
    proto, bulk = (_inst("box", index, "panel", 40, 40) for index in (0, 1))
    instances = (proto, bulk)
    plan = Plan(instances, {stock.id: stock}, {"m": instances}, {"m": [stock]})

    def candidate(_proto, _bulk, selected_stock, _n_bins, _options, _time_limit, *, profit_floor=0):
        placements = tuple(Placement(inst, 0, 0, 40, 40, False) for inst in instances)
        return [Sheet(selected_stock.id, 0, 100, 100, placements)], [], []

    monkeypatch.setattr(packsolver, "knapsack_front", candidate)
    options = Options(prefer_fewer_cuts=True)
    solution = PrototypeFirstStrategy(PackSolverStrategy(), frozenset({"box"})).solve(plan, options)

    assert not validate_solution(solution, plan, options)
    assert solution.parts_placed == len(instances)
    assert "prototype fill rejected" in caplog.text


@needs_binary
@pytest.mark.parametrize("failed_floors", [{0}, {10**12}, {0, 10**12}])
def test_failed_prototype_fill_trial_keeps_valid_alternatives(
    monkeypatch: pytest.MonkeyPatch, caplog, failed_floors: set[int]
) -> None:
    stock = Stock(id="sheet", material="m", length=100, width=100, thickness=18, quantity=2)
    proto, bulk = (_inst("box", index, "panel", 40, 40) for index in (0, 1))
    instances = (proto, bulk)
    plan = Plan(instances, {stock.id: stock}, {"m": instances}, {"m": [stock]})

    def candidate(_proto, _bulk, selected_stock, _n_bins, _options, _time_limit, *, profit_floor=0):
        if profit_floor in failed_floors:
            raise subprocess.CalledProcessError(1, ["packingsolver"])
        placements = (
            Placement(proto, 0, 0, 40, 40, False),
            Placement(bulk, 40, 0, 40, 40, False),
        )
        return [Sheet(selected_stock.id, 0, 100, 100, placements)], [], []

    monkeypatch.setattr(packsolver, "knapsack_front", candidate)
    options = Options()
    solution = PrototypeFirstStrategy(PackSolverStrategy(), frozenset({"box"})).solve(plan, options)

    assert not validate_solution(solution, plan, options)
    assert solution.parts_placed == len(instances)
    # The whole-material candidate still fits both parts if both fill trials fail.
    assert solution.sheets_used == 1
    assert caplog.text.count("prototype fill trial failed") == len(failed_floors)


@needs_binary
@pytest.mark.parametrize(
    ("copies", "small_quantity", "large_width", "large_cost", "expected_cost"),
    [
        (1, 2, 100, 50, 20),
        (2, 4, 100, 50, 40),
        (2, 2, 200, 30, 30),
    ],
    ids=["prototype-only", "cheaper-small-stock", "beneficial-fill"],
)
def test_prototype_fill_respects_mixed_stock_cost(
    copies: int, small_quantity: int, large_width: int, large_cost: int, expected_cost: int
) -> None:
    small = Stock(
        id="small",
        material="m",
        length=100,
        width=100,
        thickness=18,
        quantity=small_quantity,
        cost=10,
    )
    large = Stock(
        id="large",
        material="m",
        length=400,
        width=large_width,
        thickness=18,
        quantity=2,
        cost=large_cost,
    )
    instances = tuple(
        _inst("box", index, "panel", 100, 100) for index in range(copies) for _ in range(2)
    )
    stocks = {small.id: small, large.id: large}
    plan = Plan(instances, stocks, {"m": instances}, {"m": [small, large]})
    options = Options(cut_method="guillotine", objective="cost")

    solution = PrototypeFirstStrategy(PackSolverStrategy(), frozenset({"box"})).solve(plan, options)

    assert not validate_solution(solution, plan, options)
    assert solution.parts_placed == len(instances)
    assert _proto_on_front(solution, lambda inst: inst.assembly_index == 0)
    assert solution.total_cost(stocks) == expected_cost
    if expected_cost == 30:
        assert solution.sheets_used == 1
        assert {
            placement.instance.assembly_index for placement in solution.sheets[0].placements
        } == {
            0,
            1,
        }


@needs_binary
def test_prototype_fill_selects_each_material_independently() -> None:
    stocks = {
        "a-small": Stock(
            id="a-small", material="a", length=100, width=100, thickness=18, quantity=4, cost=10
        ),
        "a-large": Stock(
            id="a-large", material="a", length=400, width=100, thickness=18, quantity=2, cost=50
        ),
        "b-small": Stock(
            id="b-small", material="b", length=100, width=100, thickness=18, quantity=2, cost=10
        ),
        "b-large": Stock(
            id="b-large", material="b", length=400, width=200, thickness=18, quantity=2, cost=30
        ),
    }
    by_material = {
        material: tuple(
            _inst(material, index, "panel", 100, 100, material=material)
            for index in range(2)
            for _ in range(2)
        )
        for material in ("a", "b")
    }
    instances = tuple(part for parts in by_material.values() for part in parts)
    plan = Plan(
        instances,
        stocks,
        by_material,
        {"a": [stocks["a-small"], stocks["a-large"]], "b": [stocks["b-small"], stocks["b-large"]]},
    )
    options = Options(cut_method="guillotine", objective="cost")

    solution = PrototypeFirstStrategy(PackSolverStrategy(), frozenset({"a", "b"})).solve(
        plan, options
    )

    assert not validate_solution(solution, plan, options)
    assert solution.parts_placed == len(instances)
    assert _proto_on_front(solution, lambda inst: inst.assembly_index == 0)
    assert solution.total_cost(stocks) == 70
    assert solution.sheets_per_stock() == {"a-small": 4, "b-large": 1}


@needs_binary
def test_prototype_fill_prefers_available_offcuts() -> None:
    offcut = Stock(
        id="scrap",
        material="m",
        length=100,
        width=100,
        thickness=18,
        quantity=4,
        is_offcut=True,
    )
    full = Stock(id="full", material="m", length=400, width=100, thickness=18, quantity=2)
    instances = tuple(
        _inst("box", index, "panel", 100, 100) for index in range(2) for _ in range(2)
    )
    stocks = {offcut.id: offcut, full.id: full}
    plan = Plan(instances, stocks, {"m": instances}, {"m": [offcut, full]})
    options = Options(cut_method="guillotine", objective="sheets")

    solution = PrototypeFirstStrategy(PackSolverStrategy(), frozenset({"box"})).solve(plan, options)

    assert not validate_solution(solution, plan, options)
    assert solution.parts_placed == len(instances)
    assert solution.sheets_per_stock() == {"scrap": 4}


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
