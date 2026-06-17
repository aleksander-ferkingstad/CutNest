"""Tests for the waste-minimizing packer and the strategy registry."""

from __future__ import annotations

from itertools import combinations
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from cutnest.expand import PartInstance, Plan, expand
from cutnest.loader import load_project
from cutnest.model import Options, Stock
from cutnest.pack.registry import get_strategy, implemented_strategies
from cutnest.pack.waste import WasteStrategy

REPO_ROOT = Path(__file__).resolve().parent.parent
SAMPLE_CUTLIST = REPO_ROOT / "tests" / "fixtures" / "sample_cutlist.toml"


def _project():
    return load_project(SAMPLE_CUTLIST)


def test_registry_returns_waste_strategy() -> None:
    s = get_strategy("waste")
    assert isinstance(s, WasteStrategy)
    assert "waste" in implemented_strategies()


def test_unknown_strategy_raises_value_error() -> None:
    with pytest.raises(ValueError, match="unknown strategy"):
        get_strategy("nonsense")


def test_waste_packs_sample_project_fully() -> None:
    project = _project()
    plan = expand(project)
    solution = WasteStrategy().solve(plan, project.options)

    assert solution.parts_placed == len(plan)
    assert solution.unplaced == ()
    # Cannot use more sheets than the stock allows.
    for stock_id, stock in project.stock.items():
        used = sum(1 for s in solution.sheets if s.stock_id == stock_id)
        assert used <= stock.quantity, (
            f"used {used} sheets of {stock_id} but only {stock.quantity} available"
        )


def test_placements_stay_inside_sheet() -> None:
    project = _project()
    plan = expand(project)
    solution = WasteStrategy().solve(plan, project.options)

    for sheet in solution.sheets:
        for p in sheet.placements:
            assert p.x >= 0
            assert p.y >= 0
            assert p.x + p.length <= sheet.length + 1e-6
            assert p.y + p.width <= sheet.width + 1e-6


def test_placements_do_not_overlap() -> None:
    project = _project()
    plan = expand(project)
    solution = WasteStrategy().solve(plan, project.options)

    for sheet in solution.sheets:
        for a, b in combinations(sheet.placements, 2):
            assert not _overlap(a, b), (
                f"overlap on sheet {sheet.stock_id}#{sheet.index}: {a} vs {b}"
            )


def test_stats_shape_and_yield_within_bounds() -> None:
    project = _project()
    plan = expand(project)
    solution = WasteStrategy().solve(plan, project.options)

    stats = solution.stats()
    assert stats["strategy"] == "waste"
    assert stats["parts_placed"] == len(plan)
    assert stats["parts_unplaced"] == 0
    assert stats["sheets_used"] == solution.sheets_used
    assert 0.0 < stats["total_yield"] <= 1.0
    # No stocks passed -> total_cost key is absent.
    assert "total_cost" not in stats


def test_stats_surfaces_total_cost_when_stocks_priced() -> None:
    project = _project()
    plan = expand(project)
    solution = WasteStrategy().solve(plan, project.options)

    priced = {sid: stock.model_copy(update={"cost": 100.0}) for sid, stock in project.stock.items()}
    stats = solution.stats(stocks=priced)
    assert stats["total_cost"] == 100.0 * solution.sheets_used


def test_stats_total_cost_is_none_when_any_used_stock_unpriced() -> None:
    project = _project()
    plan = expand(project)
    solution = WasteStrategy().solve(plan, project.options)

    # Leave all stocks unpriced -> None
    stats = solution.stats(stocks=project.stock)
    assert stats["total_cost"] is None


def test_test_fit_uses_fewer_sheets() -> None:
    project = _project()
    full = WasteStrategy().solve(expand(project), project.options)
    proto = WasteStrategy().solve(expand(project, test_fit=True), project.options)

    assert proto.parts_placed < full.parts_placed
    assert proto.sheets_used <= full.sheets_used


def test_respect_grain_locks_orientation_in_waste() -> None:
    """A grain-locked part must end up oriented along the stock grain."""
    stock = Stock(
        id="grain-stock",
        material="oak",
        length=2400.0,
        width=1200.0,
        thickness=18.0,
        quantity=2,
        grain="length",
    )
    # 300x600 part with grain="width": its width axis must align with
    # stock length -> after enforcement it sits as 600x300 on the sheet.
    inst = PartInstance(
        assembly_id="t",
        assembly_index=0,
        target_index=0,
        part_id=1,
        part_name="locked",
        material=stock.material,
        length=300.0,
        width=600.0,
        grain="width",
    )
    plan = Plan(
        instances=(inst,),
        stocks={stock.id: stock},
        by_material={stock.material: (inst,)},
        stocks_by_material={stock.material: [stock]},
    )
    options = Options(allow_rotation=True, respect_grain=True, kerf=0.0)
    solution = WasteStrategy().solve(plan, options)

    assert solution.parts_placed == 1
    placement = solution.sheets[0].placements[0]
    assert placement.rotated is True
    assert placement.part_length == 600.0
    assert placement.part_width == 300.0


def test_respect_grain_off_does_not_force_rotation() -> None:
    """With respect_grain=False, declared grain has no effect."""
    stock = Stock(
        id="grain-stock",
        material="oak",
        length=2400.0,
        width=1200.0,
        thickness=18.0,
        quantity=2,
        grain="length",
    )
    inst = PartInstance(
        assembly_id="t",
        assembly_index=0,
        target_index=0,
        part_id=1,
        part_name="free",
        material=stock.material,
        length=300.0,
        width=600.0,
        grain="width",
    )
    plan = Plan(
        instances=(inst,),
        stocks={stock.id: stock},
        by_material={stock.material: (inst,)},
        stocks_by_material={stock.material: [stock]},
    )
    options = Options(allow_rotation=True, respect_grain=False, kerf=0.0)
    solution = WasteStrategy().solve(plan, options)
    assert solution.parts_placed == 1


def test_trim_edge_shrinks_usable_area_in_waste() -> None:
    """Placements must stay inside the trimmed (usable) sheet area."""
    stock = Stock(
        id="t",
        material="plywood",
        length=1000.0,
        width=600.0,
        thickness=10.0,
        quantity=4,
    )
    inst = PartInstance(
        assembly_id="t",
        assembly_index=0,
        target_index=0,
        part_id=1,
        part_name="p",
        material=stock.material,
        length=200.0,
        width=200.0,
    )
    instances = tuple(inst for _ in range(6))
    plan = Plan(
        instances=instances,
        stocks={stock.id: stock},
        by_material={stock.material: instances},
        stocks_by_material={stock.material: [stock]},
    )
    options = Options(allow_rotation=True, trim_edge=20.0, kerf=0.0)
    solution = WasteStrategy().solve(plan, options)

    assert solution.parts_placed == len(instances)
    for sheet in solution.sheets:
        assert sheet.trim_edge == 20.0
        # Sheet.length/width are the usable dims; nominal restores stock.
        assert sheet.length == 960.0
        assert sheet.width == 560.0
        assert sheet.nominal_length == 1000.0
        assert sheet.nominal_width == 600.0
        for p in sheet.placements:
            assert p.x + p.length <= sheet.length + 1e-6
            assert p.y + p.width <= sheet.width + 1e-6


def test_waste_placement_dims_exclude_kerf() -> None:
    """Placements report the part's real footprint, not the kerf-inflated cell.

    rectpack inflates each rectangle by `kerf` on both axes so the
    saw-blade gap is reserved between neighbours. The packer must strip
    that inflation back off before emitting placements, otherwise the
    PDF would draw oversized parts and the kerf gap would be invisible.
    """
    stock = Stock(
        id="t",
        material="plywood",
        length=1000.0,
        width=400.0,
        thickness=10.0,
        quantity=1,
    )
    inst = PartInstance(
        assembly_id="t",
        assembly_index=0,
        target_index=0,
        part_id=1,
        part_name="p",
        material=stock.material,
        length=300.0,
        width=200.0,
    )
    instances = tuple(inst for _ in range(2))
    plan = Plan(
        instances=instances,
        stocks={stock.id: stock},
        by_material={stock.material: instances},
        stocks_by_material={stock.material: [stock]},
    )
    options = Options(allow_rotation=False, kerf=10.0)
    solution = WasteStrategy().solve(plan, options)
    assert solution.parts_placed == 2
    for p in solution.sheets[0].placements:
        # Length/width match the part as packed (uninflated).
        assert p.length == pytest.approx(300.0)
        assert p.width == pytest.approx(200.0)


def _overlap(a, b) -> bool:
    if a.x + a.length <= b.x + 1e-9 or b.x + b.length <= a.x + 1e-9:
        return False
    return not (a.y + a.width <= b.y + 1e-9 or b.y + b.width <= a.y + 1e-9)


# --- Hypothesis property: small random part lists always fully place ----------

_STOCK = Stock(
    id="test-stock",
    material="plywood",
    length=1000.0,
    width=1000.0,
    thickness=10.0,
    quantity=10,
)


@given(
    parts=st.lists(
        st.tuples(
            st.floats(min_value=10.0, max_value=200.0, allow_nan=False),
            st.floats(min_value=10.0, max_value=200.0, allow_nan=False),
        ),
        min_size=1,
        max_size=12,
    ),
    allow_rotation=st.booleans(),
)
@settings(max_examples=30, suppress_health_check=[HealthCheck.too_slow])
def test_small_random_parts_are_all_placed(
    parts: list[tuple[float, float]], allow_rotation: bool
) -> None:
    """Up to 12 small parts on a generous sheet must always be fully packed."""
    instances = tuple(
        PartInstance(
            assembly_id="t",
            assembly_index=0,
            target_index=0,
            part_id=i,
            part_name=f"p{i}",
            material=_STOCK.material,
            length=length,
            width=width,
        )
        for i, (length, width) in enumerate(parts)
    )
    plan = Plan(
        instances=instances,
        stocks={_STOCK.id: _STOCK},
        by_material={_STOCK.material: instances},
        stocks_by_material={_STOCK.material: [_STOCK]},
    )
    options = Options(allow_rotation=allow_rotation, kerf=2.0)
    solution = WasteStrategy().solve(plan, options)

    assert solution.parts_placed == len(instances)
    assert solution.unplaced == ()
