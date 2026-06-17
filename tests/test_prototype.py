"""Prototype-first packing: stub fill must not drop or duplicate parts."""

from __future__ import annotations

from pathlib import Path

from cutnest.expand import PartInstance, Plan, expand
from cutnest.loader import load_project
from cutnest.model import Options, Stock
from cutnest.pack.prototype import PrototypeFirstStrategy
from cutnest.pack.validate import assert_valid_solution, validate_solution
from tests.conftest import NaiveStrategy

REPO_ROOT = Path(__file__).resolve().parents[1]
KITCHEN = REPO_ROOT / "benchmarks" / "projects" / "kitchen.toml"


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


def test_prototype_first_on_kitchen_is_feasible() -> None:
    project = load_project(KITCHEN)
    plan = expand(project)
    proto_ids = frozenset(aid for aid, asm in project.assembly.items() if asm.prototype)
    assert proto_ids, "kitchen.toml should declare a prototype assembly"
    sol = PrototypeFirstStrategy(NaiveStrategy(), proto_ids).solve(plan, project.options)
    assert_valid_solution(sol, plan, project.options)


def test_prototype_stub_fill_keeps_value_equal_duplicates() -> None:
    # A 100x300 prototype part on a 500x300 sheet leaves a 400x300 stub that
    # fits exactly ONE 300x300 bulk part. With two *value-equal* bulk parts
    # (identical fields -> equal frozen dataclasses), a value-keyed stub fill
    # would evict both from the carry-forward list when one is placed, dropping
    # the sibling. Identity-keyed consumption keeps it -> phase 2 packs it.
    stock = Stock(id="s", material="m", length=500.0, width=300.0, thickness=18.0, quantity=10)
    proto = [_inst("proto", 0, "p", 100.0, 300.0)]
    bulk = [_inst("bulk", 0, "b", 300.0, 300.0), _inst("bulk", 0, "b", 300.0, 300.0)]
    assert bulk[0] == bulk[1]  # value-equal: this is the condition that triggered the bug
    instances = tuple(proto + bulk)
    plan = Plan(
        instances=instances,
        stocks={"s": stock},
        by_material={"m": instances},
        stocks_by_material={"m": [stock]},
    )
    options = Options(cut_method="guillotine", allow_rotation=False)

    sol = PrototypeFirstStrategy(NaiveStrategy(), frozenset({"proto"})).solve(plan, options)

    assert not validate_solution(sol, plan, options)
    assert sol.parts_placed == len(instances)  # nothing dropped
    assert sol.unplaced == ()


def test_prototype_overflow_respects_stock_quantity() -> None:
    # A single quantity=1 stock: the proto sheet is consumed by the prototype
    # part, so the overflow bulk part cannot open a second sheet -- it must
    # strand as unplaced, not over-allocate inventory. (Regression: the overflow
    # solve used to see full quantity again and emit 2 sheets of a 1-qty stock.)
    stock = Stock(id="s", material="m", length=600.0, width=600.0, thickness=18.0, quantity=1)
    proto = [_inst("proto", 0, "p", 580.0, 580.0)]  # fills the only sheet
    bulk = [_inst("bulk", 0, "b", 580.0, 580.0)]  # no room left, no spare stock
    instances = tuple(proto + bulk)
    plan = Plan(
        instances=instances,
        stocks={"s": stock},
        by_material={"m": instances},
        stocks_by_material={"m": [stock]},
    )
    options = Options(cut_method="guillotine")

    sol = PrototypeFirstStrategy(NaiveStrategy(), frozenset({"proto"})).solve(plan, options)

    assert not validate_solution(sol, plan, options)
    assert sol.sheets_used == 1  # never more than the one owned sheet
    assert len(sol.unplaced) == 1  # the overflow part is surfaced, not dropped


def test_prototype_stub_fill_reserves_kerf_against_prototype() -> None:
    # kerf=10: bulk parts dropped into the stub below the prototype part must
    # keep a full kerf gap from it -- the offcut region is inset on the side it
    # shares with the proto part. Without the inset they land flush (a cut with
    # no room), which the kerf-clearance oracle check now flags.
    stock = Stock(id="s", material="m", length=1000.0, width=1000.0, thickness=18.0, quantity=5)
    proto = [_inst("proto", 0, "p", 1000.0, 100.0)]  # full-width top strip
    bulk = [_inst("bulk", 0, "b", 300.0, 300.0) for _ in range(6)]
    instances = tuple(proto + bulk)
    plan = Plan(
        instances=instances,
        stocks={"s": stock},
        by_material={"m": instances},
        stocks_by_material={"m": [stock]},
    )
    options = Options(cut_method="guillotine", allow_rotation=False, kerf=10.0)

    sol = PrototypeFirstStrategy(NaiveStrategy(), frozenset({"proto"})).solve(plan, options)

    assert not validate_solution(sol, plan, options)  # incl. no kerf-clearance violation
    assert len(sol.sheets[0].placements) > 1  # stub fill actually ran (proto + bulk)
