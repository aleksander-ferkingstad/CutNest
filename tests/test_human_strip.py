from __future__ import annotations

from cutnest.expand import PartInstance, Plan
from cutnest.model import Options, Stock
from cutnest.pack.base import Placement, Sheet, Solution
from cutnest.pack.human_strip import human_strip_candidates
from cutnest.pack.validate import validate_solution
from cutnest.pack.workshop import WorkshopStrategy


def _plan(
    *,
    count: int = 4,
    part_length: float = 200.0,
    part_width: float = 100.0,
    stock_length: float = 500.0,
    stock_width: float = 220.0,
    stock_quantity: int = 1,
) -> Plan:
    stock = Stock(
        id="s",
        material="m",
        length=stock_length,
        width=stock_width,
        thickness=18,
        quantity=stock_quantity,
    )
    instances = tuple(
        PartInstance("a", index, 0, None, f"p{index}", "m", part_length, part_width)
        for index in range(count)
    )
    return Plan(instances, {"s": stock}, {"m": instances}, {"m": [stock]})


def test_human_strip_candidates_are_valid_and_account_for_every_part() -> None:
    plan = _plan()
    options = Options(kerf=3)

    candidates = human_strip_candidates(plan, options)

    assert candidates
    assert all(not validate_solution(candidate, plan, options) for candidate in candidates)
    assert any(
        candidate.parts_placed == 4 and candidate.sheets_used == 1 for candidate in candidates
    )


def test_human_strip_respects_stock_quantity_and_reports_unplaced_parts() -> None:
    plan = _plan(count=3, part_length=300, stock_length=300, stock_width=100)
    options = Options(allow_rotation=False)

    candidates = human_strip_candidates(plan, options)

    assert candidates
    assert all(not validate_solution(candidate, plan, options) for candidate in candidates)
    assert any(
        candidate.parts_placed == 1 and len(candidate.unplaced) == 2 for candidate in candidates
    )


def test_human_strip_candidates_have_separate_constant_width_rows() -> None:
    stock = Stock(id="s", material="m", length=500, width=220, thickness=18, quantity=1)
    large = PartInstance("a", 0, 0, None, "large", "m", 400, 100)
    small = PartInstance("a", 0, 0, None, "small", "m", 200, 50)
    plan = Plan((large, small), {"s": stock}, {"m": (large, small)}, {"m": [stock]})
    options = Options(kerf=3, allow_rotation=False)

    candidates = human_strip_candidates(plan, options)

    assert candidates
    complete = next(candidate for candidate in candidates if candidate.parts_placed == 2)
    assert not validate_solution(complete, plan, options)
    rows: dict[float, list[Placement]] = {}
    for placement in complete.sheets[0].placements:
        rows.setdefault(placement.y, []).append(placement)
    assert len(rows) == 2
    assert all(len({placement.width for placement in row}) == 1 for row in rows.values())
    assert all(min(placement.x for placement in row) == 0 for row in rows.values())


def test_human_strip_skips_multiple_stock_sizes_and_offcuts() -> None:
    plan = _plan()
    second_stock = Stock(
        id="s2",
        material="m",
        length=400,
        width=200,
        thickness=18,
        quantity=1,
    )
    multi_stock_plan = Plan(
        plan.instances,
        {**plan.stocks, "s2": second_stock},
        plan.by_material,
        {"m": [plan.stocks["s"], second_stock]},
    )
    assert human_strip_candidates(multi_stock_plan, Options()) == ()

    offcut = plan.stocks["s"].model_copy(update={"is_offcut": True})
    offcut_plan = Plan(
        plan.instances,
        {"s": offcut},
        plan.by_material,
        {"m": [offcut]},
    )
    assert human_strip_candidates(offcut_plan, Options()) == ()

    assert human_strip_candidates(plan, Options(first_cut="horizontal")) == ()


def test_workshop_strategy_compares_strip_candidates_with_solver_layouts() -> None:
    plan = _plan(count=2, stock_quantity=2)
    first, second = plan.instances

    class Solver:
        name = "test-solver"

        def available(self) -> bool:
            return True

        def solve(self, plan, options) -> Solution:
            return Solution(
                self.name,
                (
                    Sheet("s", 0, 500, 220, (Placement(first, 0, 0, 200, 100, False),)),
                    Sheet("s", 1, 500, 220, (Placement(second, 0, 0, 200, 100, False),)),
                ),
                (),
            )

    options = Options(prefer_fewer_cuts=True, allow_rotation=False)

    solution = WorkshopStrategy(Solver()).solve(plan, options)

    assert solution.strategy == "human-strip"
    assert solution.sheets_used == 1
    assert solution.parts_placed == 2
