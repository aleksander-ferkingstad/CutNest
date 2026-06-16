"""Tests for SequentialStrategy and the sequential objective."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from cutnest.expand import expand
from cutnest.loader import load_project
from cutnest.model import Project
from cutnest.pack.sequential import SequentialStrategy

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _project(assemblies: dict[str, Any], options: dict[str, Any] | None = None) -> Project:
    stock = {"s": {"material": "ply", "length": 2440, "width": 1220, "thickness": 18, "quantity": 20}}
    return Project.model_validate({
        "project": {"name": "t", "units": "mm"},
        "stock": stock,
        "assembly": assemblies,
        "options": {"cut_method": "guillotine", **(options or {})},
    })


def test_parts_for_each_assembly_land_on_separate_sheets() -> None:
    # Two assemblies whose parts each fill exactly one sheet.
    # With sequential packing their sheets must not mix.
    project = _project({
        "a": {"stock": "s", "quantity": 1, "parts": [
            {"name": "big", "length": 2400, "width": 1200, "quantity": 1},
        ]},
        "b": {"stock": "s", "quantity": 1, "parts": [
            {"name": "big", "length": 2400, "width": 1200, "quantity": 1},
        ]},
    })
    plan = expand(project)
    sol = SequentialStrategy().solve(plan, project.options)

    assert sol.sheets_used == 2
    # Each sheet must contain parts from exactly one assembly copy.
    for sheet in sol.sheets:
        keys = {(p.instance.assembly_id, p.instance.assembly_index) for p in sheet.placements}
        assert len(keys) == 1


def test_multiple_copies_each_get_own_batch() -> None:
    # 3 copies of the same assembly — each copy must land on its own sheet(s),
    # never mixed with another copy.
    project = _project({
        "cab": {"stock": "s", "quantity": 3, "parts": [
            {"name": "side",   "length": 720, "width": 600, "quantity": 2},
            {"name": "bottom", "length": 600, "width": 574, "quantity": 1},
        ]},
    })
    plan = expand(project)
    sol = SequentialStrategy().solve(plan, project.options)

    assert len(sol.unplaced) == 0
    for sheet in sol.sheets:
        indices = {p.instance.assembly_index for p in sheet.placements}
        assert len(indices) == 1, "parts from different copies mixed on one sheet"


def test_sheet_indices_globally_monotonic() -> None:
    project = _project({
        "a": {"stock": "s", "quantity": 3, "parts": [
            {"name": "panel", "length": 800, "width": 600, "quantity": 1},
        ]},
        "b": {"stock": "s", "quantity": 3, "parts": [
            {"name": "panel", "length": 800, "width": 600, "quantity": 1},
        ]},
    })
    plan = expand(project)
    sol = SequentialStrategy().solve(plan, project.options)

    indices = [sheet.index for sheet in sol.sheets]
    assert indices == sorted(indices)
    assert len(set(indices)) == len(indices)


def test_all_parts_placed() -> None:
    project = _project({
        "cab": {"stock": "s", "quantity": 5, "parts": [
            {"name": "side",   "length": 720, "width": 600, "quantity": 2},
            {"name": "bottom", "length": 600, "width": 574, "quantity": 1},
        ]},
        "drawer": {"stock": "s", "quantity": 5, "parts": [
            {"name": "front", "length": 400, "width": 150, "quantity": 1},
            {"name": "back",  "length": 400, "width": 150, "quantity": 1},
        ]},
    })
    plan = expand(project)
    sol = SequentialStrategy().solve(plan, project.options)

    assert len(sol.unplaced) == 0
    assert sol.parts_placed == len(plan)


def test_assembly_order_matches_declaration_order() -> None:
    project = _project({
        "first":  {"stock": "s", "quantity": 1, "parts": [{"name": "p", "length": 500, "width": 400, "quantity": 1}]},
        "second": {"stock": "s", "quantity": 1, "parts": [{"name": "p", "length": 500, "width": 400, "quantity": 1}]},
        "third":  {"stock": "s", "quantity": 1, "parts": [{"name": "p", "length": 500, "width": 400, "quantity": 1}]},
    })
    plan = expand(project)
    sol = SequentialStrategy().solve(plan, project.options)

    # Read assembly id from each sheet's placements (each sheet has 1 part here).
    sheet_assemblies = [next(iter({p.instance.assembly_id for p in s.placements})) for s in sol.sheets]
    assert sheet_assemblies == ["first", "second", "third"]


def test_sequential_via_model_objective(tmp_path: Path) -> None:
    project = _project(
        {
            "a": {"stock": "s", "quantity": 1, "parts": [{"name": "p", "length": 500, "width": 400, "quantity": 1}]},
            "b": {"stock": "s", "quantity": 1, "parts": [{"name": "p", "length": 500, "width": 400, "quantity": 1}]},
        },
        options={"objective": "sequential"},
    )
    assert project.options.objective == "sequential"
    plan = expand(project)
    sol = SequentialStrategy().solve(plan, project.options)
    assert sol.strategy == "sequential"
    assert sol.sheets_used >= 1


def test_kitchen_project_sequential() -> None:
    project = load_project(FIXTURES / "sample_cutlist.toml")
    plan = expand(project)
    options = project.options.model_copy(update={"objective": "sequential"})
    sol = SequentialStrategy().solve(plan, options)

    assert len(sol.unplaced) == 0
    # Each sheet must contain parts from a single assembly.
    for sheet in sol.sheets:
        assembly_ids = {p.instance.assembly_id for p in sheet.placements}
        assert len(assembly_ids) == 1
