"""Tests for the shelf-based `cuts` packer."""

from __future__ import annotations

from collections import defaultdict
from itertools import combinations, pairwise
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from cutnest.expand import PartInstance, Plan, expand
from cutnest.loader import load_project
from cutnest.model import Options, Stock
from cutnest.pack.base import Sheet
from cutnest.pack.cuts import CutsStrategy
from cutnest.pack.registry import get_strategy, implemented_strategies

FULL_SAMPLE = Path(__file__).resolve().parent / "fixtures" / "full_sample.toml"


def test_registry_returns_cuts_strategy() -> None:
    s = get_strategy("cuts")
    assert isinstance(s, CutsStrategy)
    assert "cuts" in implemented_strategies()


def test_cuts_packs_full_sample_fully() -> None:
    project = load_project(FULL_SAMPLE)
    plan = expand(project)
    solution = CutsStrategy().solve(plan, project.options)

    assert solution.parts_placed == len(plan)
    assert solution.unplaced == ()
    for stock_id, stock in project.stock.items():
        used = sum(1 for s in solution.sheets if s.stock_id == stock_id)
        assert used <= stock.quantity


def test_cuts_layout_is_shelf_shaped() -> None:
    """Placements must form non-overlapping horizontal bands.

    This is what makes the layout cuttable on a track saw: every part on
    the same y coordinate starts at the same strip, and strips don't
    vertically interleave with each other. Within a strip, parts may be
    shorter than the strip height (leaving a small off-cut), but they
    never poke down into the strip below.
    """
    project = load_project(FULL_SAMPLE)
    solution = CutsStrategy().solve(expand(project), project.options)

    for sheet in solution.sheets:
        _assert_shelf_shape(sheet)


def test_cuts_placements_stay_inside_and_dont_overlap() -> None:
    project = load_project(FULL_SAMPLE)
    solution = CutsStrategy().solve(expand(project), project.options)

    for sheet in solution.sheets:
        for p in sheet.placements:
            assert p.x >= -1e-9
            assert p.y >= -1e-9
            assert p.x + p.length <= sheet.length + 1e-6
            assert p.y + p.width <= sheet.width + 1e-6
        for a, b in combinations(sheet.placements, 2):
            assert not _overlap(a, b), f"overlap on {sheet.stock_id}#{sheet.index}: {a} vs {b}"


def test_cuts_uses_fewer_or_equal_shelves_than_parts() -> None:
    """Sanity: number of distinct shelf y-rows is at most number of parts."""
    project = load_project(FULL_SAMPLE)
    solution = CutsStrategy().solve(expand(project), project.options)

    for sheet in solution.sheets:
        rows = {round(p.y, 6) for p in sheet.placements}
        assert len(rows) <= len(sheet.placements)


def test_respect_grain_locks_orientation_in_cuts() -> None:
    """A grain-locked part is forced into the orientation that matches stock grain."""
    stock = Stock(
        id="grain-stock",
        material="oak",
        length=2400.0,
        width=1200.0,
        thickness=18.0,
        quantity=2,
        grain="length",
    )
    # grain="width" -> part width must run along stock length -> rotated.
    locked = PartInstance(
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
    # grain="length" -> stays at 300x600 (matches stock length axis).
    aligned = PartInstance(
        assembly_id="t",
        assembly_index=0,
        target_index=0,
        part_id=2,
        part_name="aligned",
        material=stock.material,
        length=300.0,
        width=600.0,
        grain="length",
    )
    instances = (locked, aligned)
    plan = Plan(
        instances=instances,
        stocks={stock.id: stock},
        by_material={stock.material: instances},
        stocks_by_material={stock.material: [stock]},
    )
    options = Options(allow_rotation=True, respect_grain=True, kerf=0.0)
    solution = CutsStrategy().solve(plan, options)

    by_id = {p.instance.part_id: p for s in solution.sheets for p in s.placements}
    assert by_id[1].rotated is True
    assert by_id[2].rotated is False


def test_trim_edge_shrinks_usable_area_in_cuts() -> None:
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
    solution = CutsStrategy().solve(plan, options)

    assert solution.parts_placed == len(instances)
    for sheet in solution.sheets:
        assert sheet.trim_edge == 20.0
        assert sheet.length == 960.0
        assert sheet.width == 560.0
        for p in sheet.placements:
            assert p.x + p.length <= sheet.length + 1e-6
            assert p.y + p.width <= sheet.width + 1e-6


def test_kerf_lives_between_parts_not_on_each_part() -> None:
    """The new kerf model: gap between adjacent parts = exactly kerf;
    no kerf strip reserved at sheet edges."""
    stock = Stock(
        id="t",
        material="plywood",
        length=1000.0,
        width=400.0,
        thickness=10.0,
        quantity=1,
    )
    # Three identical 300mm-long parts on a 1000mm sheet with kerf=10.
    # Old (inflation) model: 3 * 310 = 930, leaves only 70 of slack.
    # New (between) model: 3 * 300 + 2 * 10 = 920, leaves 80 of slack.
    # The crucial property here is the *gap*: x_2 - (x_1 + L) == kerf.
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
    instances = tuple(inst for _ in range(3))
    plan = Plan(
        instances=instances,
        stocks={stock.id: stock},
        by_material={stock.material: instances},
        stocks_by_material={stock.material: [stock]},
    )
    options = Options(allow_rotation=False, kerf=10.0)
    solution = CutsStrategy().solve(plan, options)
    assert solution.sheets_used == 1
    placements = sorted(solution.sheets[0].placements, key=lambda p: p.x)
    # First part hugs the left edge.
    assert placements[0].x == 0.0
    # Subsequent parts sit exactly kerf away from the previous one.
    for prev, curr in pairwise(placements):
        gap = curr.x - (prev.x + prev.length)
        assert gap == pytest.approx(10.0)


def test_single_part_does_not_reserve_kerf_at_sheet_edge() -> None:
    """A part exactly the sheet's length fits when kerf > 0 (no trailing kerf)."""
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
        length=1000.0,  # exactly the sheet length
        width=400.0,
    )
    plan = Plan(
        instances=(inst,),
        stocks={stock.id: stock},
        by_material={stock.material: (inst,)},
        stocks_by_material={stock.material: [stock]},
    )
    options = Options(allow_rotation=False, kerf=10.0)
    solution = CutsStrategy().solve(plan, options)
    assert solution.parts_placed == 1


def _assert_shelf_shape(sheet: Sheet) -> None:
    by_row: dict[float, list] = defaultdict(list)
    for p in sheet.placements:
        by_row[round(p.y, 6)].append(p)

    # For each shelf (group of placements sharing a y), compute its
    # vertical extent (max bottom). Shelves must not overlap vertically.
    rows = sorted((y, max(p.y + p.width for p in parts)) for y, parts in by_row.items())
    for (y_a, bottom_a), (y_b, _) in pairwise(rows):
        assert bottom_a <= y_b + 1e-6, (
            f"sheet {sheet.stock_id}#{sheet.index}: shelf at y={y_a} extends "
            f"to y={bottom_a}, overlapping shelf at y={y_b}"
        )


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
            st.floats(min_value=20.0, max_value=300.0, allow_nan=False),
            st.floats(min_value=20.0, max_value=300.0, allow_nan=False),
        ),
        min_size=1,
        max_size=10,
    ),
    allow_rotation=st.booleans(),
)
@settings(max_examples=25, suppress_health_check=[HealthCheck.too_slow])
def test_shelf_pack_random_parts_form_valid_shelves(
    parts: list[tuple[float, float]], allow_rotation: bool
) -> None:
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
    solution = CutsStrategy().solve(plan, options)

    assert solution.parts_placed == len(instances)
    for sheet in solution.sheets:
        _assert_shelf_shape(sheet)
