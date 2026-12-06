"""Tests for `cutnest.expand`."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from cutnest.expand import expand
from cutnest.loader import load_project
from cutnest.model import Project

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

    # plywood: 60cm (8-1)=7 x 5 = 35  +  80cm (9-1)=8 x 3 = 24  -> 59.
    # hardboard: 1 back x 5  +  1 back x 3  -> 8.
    assert len(plan.by_material["plywood"]) == 59
    assert len(plan.by_material["hardboard"]) == 8
    assert sum(len(v) for v in plan.by_material.values()) == len(plan)


def test_oversize_is_applied_to_dimensions() -> None:
    project = _project()
    plan = expand(project)

    doors = [i for i in plan.instances if i.part_name == "door"]
    assert doors, "expected at least one door part in the sample project"
    # Door is 720x396 with oversize=2 on each edge -> 724x400.
    for d in doors:
        assert d.length == 724.0
        assert d.width == 400.0


def test_excluded_assemblies_are_kept_but_not_expanded_or_validated_for_fitting() -> None:
    project = _project()
    raw = project.model_dump()
    excluded = raw["assembly"]["60cm-cabinet"]
    excluded["enabled"] = False
    excluded["parts"][0]["stock"] = "not-in-stock"
    project = Project.model_validate(raw)
    assert project.assembly["60cm-cabinet"].parts[0].stock == "not-in-stock"
    assert {instance.assembly_id for instance in expand(project).instances} == {"80cm-cabinet"}
    raw["assembly"]["80cm-cabinet"]["enabled"] = False
    with pytest.raises(ValidationError, match="include at least one assembly"):
        Project.model_validate(raw)
