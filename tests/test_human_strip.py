from __future__ import annotations

from dataclasses import replace

import pytest

from cutnest.expand import PartInstance, Plan
from cutnest.model import Options, Stock
from cutnest.pack.base import Placement, Sheet, Solution
from cutnest.pack.cut_metrics import estimate_manual_cut_metrics
from cutnest.pack.cut_tree import Region
from cutnest.pack.human_strip import human_strip_candidates
from cutnest.pack.refine import (
    Leftovers,
    _compact_aligned,
    consolidate,
    leftovers,
    supports_stages,
    useful_leftovers,
)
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
    options = Options()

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
    options = Options(kerf=3)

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


def test_human_strip_skips_multiple_stock_sizes_but_can_repack_one_offcut() -> None:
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
    candidates = human_strip_candidates(offcut_plan, Options(kerf=3))
    assert candidates
    assert all(
        not validate_solution(candidate, offcut_plan, Options(kerf=3)) for candidate in candidates
    )
    assert any(candidate.parts_placed == len(plan.instances) for candidate in candidates)


@pytest.mark.parametrize("first_cut", ["horizontal", "vertical"])
@pytest.mark.parametrize("grain", ["length", "width"])
def test_human_strips_obey_fixed_two_stage_direction_and_grain(first_cut, grain) -> None:
    plan = _plan()
    instances = tuple(replace(part, grain=grain) for part in plan.instances)
    plan = replace(plan, instances=instances, by_material={"m": instances})
    options = Options(kerf=3, cut_stages=2, first_cut=first_cut)
    candidates = human_strip_candidates(plan, options)
    assert candidates
    assert all(not validate_solution(candidate, plan, options) for candidate in candidates)
    assert all(
        supports_stages(sheet, options) for candidate in candidates for sheet in candidate.sheets
    )
    assert any(candidate.parts_placed == len(instances) for candidate in candidates)


@pytest.mark.parametrize("compare_settings,expected_calls", [(True, 6), (False, 1)])
def test_workshop_strategy_compares_strip_candidates_with_solver_layouts(
    compare_settings: bool, expected_calls: int
) -> None:
    plan = _plan(count=2, stock_quantity=2)
    first, second = plan.instances
    calls = []

    class Solver:
        name = "test-solver"

        def available(self) -> bool:
            return True

        def solve(self, plan, options) -> Solution:
            calls.append(options)
            return Solution(
                self.name,
                (
                    Sheet("s", 0, 500, 220, (Placement(first, 0, 0, 200, 100, False),)),
                    Sheet("s", 1, 500, 220, (Placement(second, 0, 0, 200, 100, False),)),
                ),
                (),
            )

    options = Options(prefer_fewer_cuts=True)

    solution = WorkshopStrategy(Solver(), compare_settings=compare_settings).solve(plan, options)

    assert solution.strategy == "human-strip"
    assert solution.sheets_used == 1
    assert solution.parts_placed == 2
    assert len(calls) == expected_calls


def test_consolidation_groups_bottom_strips_without_changing_material_or_work() -> None:
    placements = []
    for y in (0, 563):
        for x in (0, 803, 1606):
            part = PartInstance("a", 0, 0, 1, "side", "m", 800, 560, grain="length")
            placements.append(Placement(part, x, y, 800, 560, False))
        part = PartInstance("a", 0, 0, 3, "strip", "m", 560, 80)
        placements.append(Placement(part, 2409, y, 80, 560, True))
    for x in (0, 803, 1606):
        part = PartInstance("b", 0, 0, 3, "bottom strip", "m", 764, 80)
        placements.append(Placement(part, x, 1126, 764, 80, False))
    stock = Stock(id="s", material="m", length=2500, width=1230, thickness=18, quantity=1)
    instances = tuple(placement.instance for placement in placements)
    plan = Plan(instances, {"s": stock}, {"m": instances}, {"m": [stock]})
    original = Solution("test", (Sheet("s", 0, 2500, 1230, tuple(placements)),), ())
    options = Options(kerf=3, cut_stages=2)

    result = consolidate(original, plan, options)

    assert not validate_solution(result, plan, options)
    assert result.stats() == original.stats()
    assert len(leftovers(result.sheets, options).regions) == 3
    assert len(leftovers(original.sheets, options).regions) == 5
    bottom = [p.x for p in result.sheets[0].placements if p.instance.assembly_id == "b"]
    assert bottom == [0, 767, 1534]
    fixed = options.model_copy(update={"first_cut": "vertical"})
    assert consolidate(original, plan, fixed) == original


def test_staging_check_rejects_three_stage_layout_for_two_stage_settings() -> None:
    rectangles = [
        (0, 0, 200, 100),
        (0, 103, 100, 197),
        (103, 103, 97, 197),
        (203, 0, 197, 150),
        (203, 153, 100, 147),
        (306, 153, 94, 147),
    ]
    placements = tuple(
        Placement(
            PartInstance("a", 0, 0, None, "p", "m", length, width), x, y, length, width, False
        )
        for x, y, length, width in rectangles
    )
    sheet = Sheet("s", 0, 400, 300, placements)
    assert supports_stages(sheet, Options(cut_stages=3))
    assert not supports_stages(sheet, Options(cut_stages=2))


def test_consolidation_aligns_offset_rows_then_closes_their_vertical_gap() -> None:
    plan = _plan(stock_length=600, stock_width=400)
    instances = tuple(replace(part, grain="length") for part in plan.instances)
    plan = replace(plan, instances=instances, by_material={"m": instances})
    placements = tuple(
        Placement(part, x, y, 200, 100, False)
        for part, (x, y) in zip(
            plan.instances, ((30, 0), (270, 0), (0, 120), (260, 120)), strict=True
        )
    )
    original = Solution("test", (Sheet("s", 0, 600, 400, placements),), ())
    options = Options(kerf=3, cut_stages=2, first_cut="horizontal")
    result = consolidate(original, plan, options)
    assert not validate_solution(result, plan, options)
    assert supports_stages(result.sheets[0], options)
    assert result.stats() == original.stats()
    assert [(part.x, part.y) for part in result.sheets[0].placements] == [
        (0, 0),
        (203, 0),
        (0, 103),
        (203, 103),
    ]


@pytest.mark.parametrize("first_cut", ["any", "horizontal", "vertical"])
@pytest.mark.parametrize("offcut", [False, True])
def test_consolidation_regroups_scattered_narrow_parts_on_their_original_sheet(first_cut, offcut):
    panels = tuple(PartInstance("panels", i, 0, 1, "panel", "m", 200, 300) for i in range(4))
    strips = tuple(PartInstance("trays", i, 0, 2, "strip", "m", 100, 40) for i in range(4))
    instances = panels + strips
    stock = Stock(
        id="s",
        material="m",
        length=812,
        width=450,
        thickness=18,
        quantity=1,
        is_offcut=offcut,
    )
    alternate = stock.model_copy(update={"id": "other", "length": 900})
    plan = Plan(
        instances, {"s": stock, "other": alternate}, {"m": instances}, {"m": [stock, alternate]}
    )
    placements = tuple(
        Placement(part, i * 203, 0, 200, 300, False) for i, part in enumerate(panels)
    ) + tuple(Placement(part, i * 203, 303, 40, 100, True) for i, part in enumerate(strips))
    original = Solution("test", (Sheet("s", 0, 812, 450, placements),), ())
    options = Options(kerf=3, cut_stages=2, first_cut=first_cut)

    result = consolidate(original, plan, options)

    assert not validate_solution(result, plan, options)
    assert supports_stages(result.sheets[0], options)
    assert result.stats() == original.stats()
    assert result.sheets[0].stock_id == "s"
    assert {id(p.instance) for p in result.sheets[0].placements} == {id(p) for p in instances}
    before = estimate_manual_cut_metrics(original.sheets, kerf=3)
    after = estimate_manual_cut_metrics(result.sheets, kerf=3)
    assert after.cuts <= before.cuts
    assert after.job_settings <= before.job_settings
    if first_cut != "vertical":
        assert after.cuts < before.cuts
        assert len(leftovers(result.sheets, options).regions) < len(
            leftovers(original.sheets, options).regions
        )


def test_substantial_leftovers_use_a_visible_default_or_explicit_minimum() -> None:
    narrow = Region(0, 0, 500, 50)
    intermediate = Region(0, 0, 500, 80)
    substantial = Region(0, 0, 200, 100)
    scrap = Leftovers((narrow, intermediate, substantial))
    assert useful_leftovers(scrap, Options(min_reusable_side=0)).regions == (substantial,)
    assert useful_leftovers(scrap, Options(min_reusable_side=75)).regions == (
        intermediate,
        substantial,
    )


def test_aligned_strip_candidate_respects_obstacles_and_needs_a_third_stage():
    placements = []
    for x in (1465, 1758, 2051, 2344):
        for y in (0, 524):
            width = 80 if x == 2344 else 290
            part = PartInstance("normal", 0, 0, 1, "panel", "m", 521, width, grain="width")
            placements.append(Placement(part, x, y, width, 521, True))
    for y, height in ((0, 510), (513, 521)):
        part = PartInstance("normal", 0, 0, 1, "panel", "m", height, 290, grain="width")
        placements.append(Placement(part, 0, y, 290, height, True))
    for x in (293, 586, 879, 1172):
        panel = PartInstance("deep", 0, 0, 2, "deep", "m", 721, 290, grain="width")
        strip = PartInstance("tray", 0, 0, 3, "strip", "m", 490, 80, grain="width")
        placements.extend(
            (
                Placement(panel, x, 0, 290, 721, True),
                Placement(strip, x, 724, 80, 490, True),
            )
        )
    stock = Stock(id="s", material="m", length=2480, width=1230, thickness=15, quantity=1)
    instances = tuple(p.instance for p in placements)
    plan = Plan(instances, {"s": stock}, {"m": instances}, {"m": [stock]})
    original = Solution("test", (Sheet("s", 0, 2480, 1230, tuple(placements)),), ())
    options = Options(kerf=3, cut_stages=3, first_cut="vertical")

    result = replace(original, sheets=(_compact_aligned(original.sheets[0], "x", options),))

    assert not validate_solution(result, plan, options)
    assert supports_stages(result.sheets[0], options)
    strips = sorted(p.x for p in result.sheets[0].placements if p.instance.assembly_id == "tray")
    assert strips == [293, 376, 459, 542]
    assert (
        estimate_manual_cut_metrics(result.sheets, kerf=3).cuts
        < estimate_manual_cut_metrics(original.sheets, kerf=3).cuts
    )
    two_stage = options.model_copy(update={"cut_stages": 2})
    assert not supports_stages(result.sheets[0], two_stage)
    constrained = consolidate(original, plan, two_stage)
    assert supports_stages(constrained.sheets[0], two_stage)
    assert constrained == original
