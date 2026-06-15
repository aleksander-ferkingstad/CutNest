"""Tests for the free (non-guillotine) nesting packer."""

from __future__ import annotations

from itertools import combinations
from typing import Any

from cutnest.expand import expand
from cutnest.model import Project
from cutnest.pack.nest import NestStrategy


def _project(
    parts: list[dict[str, Any]], *, stock: dict[str, Any], options: dict[str, Any]
) -> Project:
    return Project.model_validate(
        {
            "project": {"name": "t", "units": "mm"},
            "stock": {"s": {"material": "ply", "thickness": 18.0, **stock}},
            "assembly": {"a": {"stock": "s", "parts": parts}},
            "targets": [{"assembly": "a", "quantity": 1}],
            "options": {"cut_method": "free", **options},
        }
    )


def _overlaps(a, b) -> bool:
    if a.x + a.length <= b.x + 1e-6 or b.x + b.length <= a.x + 1e-6:
        return False
    return not (a.y + a.width <= b.y + 1e-6 or b.y + b.width <= a.y + 1e-6)


def test_nest_packs_four_squares_onto_one_sheet() -> None:
    # Four 500x500 parts tile a 1000x1000 sheet 2x2 with zero kerf -> 1 sheet.
    project = _project(
        [{"name": "sq", "length": 500, "width": 500, "quantity": 4}],
        stock={"length": 1000, "width": 1000, "quantity": 10},
        options={"kerf": 0},
    )
    sol = NestStrategy().solve(expand(project), project.options)
    assert sol.parts_placed == 4
    assert sol.unplaced == ()
    assert sol.sheets_used == 1  # bin minimization: not spread across sheets
    for sheet in sol.sheets:
        for x, y in combinations(sheet.placements, 2):
            assert not _overlaps(x, y)


def test_nest_uses_more_sheets_when_kerf_forces_it() -> None:
    # With a fat kerf the 2x2 tiling no longer fits one sheet, so the packer
    # must open more -- proving the sheet count tracks real feasibility.
    tight = _project(
        [{"name": "sq", "length": 500, "width": 500, "quantity": 4}],
        stock={"length": 1000, "width": 1000, "quantity": 10},
        options={"kerf": 0},
    )
    fat = _project(
        [{"name": "sq", "length": 500, "width": 500, "quantity": 4}],
        stock={"length": 1000, "width": 1000, "quantity": 10},
        options={"kerf": 4},
    )
    s_tight = NestStrategy().solve(expand(tight), tight.options)
    s_fat = NestStrategy().solve(expand(fat), fat.options)
    assert s_tight.sheets_used == 1
    assert s_fat.sheets_used > 1  # 1010x1010 needed > 1000x1000 sheet
    assert s_fat.parts_placed == 4


def test_nest_all_parts_placed_and_in_bounds() -> None:
    project = _project(
        [
            {"name": "a", "length": 650, "width": 450, "quantity": 6},
            {"name": "b", "length": 500, "width": 430, "quantity": 6},
        ],
        stock={"length": 2440, "width": 1220, "quantity": 10},
        options={"kerf": 3},
    )
    sol = NestStrategy().solve(expand(project), project.options)
    assert sol.parts_placed == 12
    assert sol.unplaced == ()
    for sheet in sol.sheets:
        for p in sheet.placements:
            assert p.x >= -1e-6 and p.y >= -1e-6
            assert p.x + p.length <= sheet.length + 1e-6
            assert p.y + p.width <= sheet.width + 1e-6
