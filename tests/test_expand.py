"""Tests for `cutnest.expand`."""

from __future__ import annotations

from pathlib import Path

from cutnest.expand import expand
from cutnest.loader import load_project

FULL_SAMPLE = Path(__file__).resolve().parent / "fixtures" / "full_sample.toml"


def _project():
    return load_project(FULL_SAMPLE)


def test_total_part_count_matches_assemblies_times_targets() -> None:
    project = _project()
    plan = expand(project)

    # 60cm-cabinet has 2+2+1+2+1 = 8 parts per assembly, x 5 = 40.
    # 80cm-cabinet has 2+2+1+2+1+1 = 9 parts per assembly, x 3 = 27.
    assert len(plan) == 40 + 27


def test_split_by_stock_matches_overrides() -> None:
    project = _project()
    plan = expand(project)

    # plywood-18mm: 60cm (8-1)=7 x 5 = 35  +  80cm (9-1)=8 x 3 = 24  -> 59.
    # hardboard-6mm: 1 back x 5  +  1 back x 3  -> 8.
    assert len(plan.by_stock["plywood-18mm"]) == 59
    assert len(plan.by_stock["hardboard-6mm"]) == 8
    assert sum(len(v) for v in plan.by_stock.values()) == len(plan)


def test_test_fit_clamps_to_one_per_target() -> None:
    project = _project()
    plan = expand(project, test_fit=True)

    # One copy of each cabinet's parts: 8 + 9 = 17.
    assert len(plan) == 8 + 9


def test_oversize_is_applied_to_dimensions() -> None:
    project = _project()
    plan = expand(project)

    doors = [i for i in plan.instances if i.part_name == "door"]
    assert doors, "expected at least one door part in the sample project"
    # Door is 720x396 with oversize=2 on each edge -> 724x400.
    for d in doors:
        assert d.length == 724.0
        assert d.width == 400.0


def test_test_fit_preserves_per_part_quantity() -> None:
    """A part with quantity=2 still produces 2 instances, even in test_fit mode."""
    project = _project()
    plan = expand(project, test_fit=True)

    side_panels_60 = [
        i for i in plan.instances if i.assembly_id == "60cm-cabinet" and i.part_name == "side panel"
    ]
    assert len(side_panels_60) == 2
