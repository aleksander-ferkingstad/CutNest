"""Edge banding: cut-size shrink, per-edge BOM, and validation."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from cutnest.expand import expand
from cutnest.model import Options, Project
from cutnest.pack.metrics import banding_bom
from tests.conftest import NaiveStrategy


def _project(part: dict, banding: dict | None = None) -> Project:
    return Project.model_validate(
        {
            "project": {"name": "t", "units": "mm"},
            "stock": {
                "ply": {
                    "material": "plywood",
                    "length": 2440,
                    "width": 1220,
                    "thickness": 18,
                    "quantity": 5,
                }
            },
            "banding": banding or {},
            "assembly": {"box": {"quantity": 1, "parts": [{"stock": "plywood", **part}]}},
        }
    )


_PVC = {"pvc2": {"thickness": 2.0, "cost": 1.5, "name": "PVC 2mm"}}


def test_banding_shrinks_cut_dimensions() -> None:
    # left+right band the length axis; top bands the width axis.
    project = _project(
        {
            "name": "shelf",
            "length": 800,
            "width": 300,
            "quantity": 1,
            "banding": {"left": "pvc2", "right": "pvc2", "top": "pvc2"},
        },
        _PVC,
    )
    inst = expand(project).instances[0]
    assert inst.length == pytest.approx(800 - 2 - 2)  # left + right
    assert inst.width == pytest.approx(300 - 2)  # top only
    # Run lengths: length-axis edges run the part width; width-axis edge the length.
    runs = {(b.edge, b.run) for b in inst.banding}
    assert runs == {("left", 300.0), ("right", 300.0), ("top", 800.0)}


def test_banding_bom_meters_and_cost() -> None:
    project = _project(
        {
            "name": "shelf",
            "length": 800,
            "width": 300,
            "quantity": 2,
            "banding": {"left": "pvc2", "right": "pvc2", "top": "pvc2"},
        },
        _PVC,
    )
    plan = expand(project)
    sol = NaiveStrategy().solve(plan, Options())
    bom = banding_bom(sol, project.banding)
    assert len(bom) == 1
    (band,) = bom
    # per part: 300 + 300 + 800 = 1400 mm; x2 parts = 2.8 m.
    assert band.band_id == "pvc2"
    assert band.meters == pytest.approx(2.8)
    assert band.cost == pytest.approx(2.8 * 1.5)


def test_banding_without_cost_reports_none() -> None:
    project = _project(
        {
            "name": "p",
            "length": 400,
            "width": 400,
            "quantity": 1,
            "banding": {"left": "raw"},
        },
        {"raw": {"thickness": 1.0}},
    )
    sol = NaiveStrategy().solve(expand(project), Options())
    (band,) = banding_bom(sol, project.banding)
    assert band.cost is None


def test_unbanded_part_is_unchanged() -> None:
    project = _project({"name": "p", "length": 600, "width": 400, "quantity": 1})
    inst = expand(project).instances[0]
    assert (inst.length, inst.width) == (600, 400)
    assert inst.banding == ()


def test_unknown_banding_id_rejected() -> None:
    with pytest.raises(ValidationError, match="unknown banding 'nope'"):
        _project(
            {
                "name": "p",
                "length": 600,
                "width": 400,
                "quantity": 1,
                "banding": {"left": "nope"},
            },
            _PVC,
        )


def test_overbanding_rejected() -> None:
    # Two 2 mm bands off a 3 mm-wide part leaves nothing.
    with pytest.raises(ValidationError, match="leaves no material"):
        _project(
            {
                "name": "sliver",
                "length": 600,
                "width": 3,
                "quantity": 1,
                "banding": {"top": "pvc2", "bottom": "pvc2"},
            },
            _PVC,
        )


def test_invalid_edge_name_rejected() -> None:
    with pytest.raises(ValidationError):
        _project(
            {
                "name": "p",
                "length": 600,
                "width": 400,
                "quantity": 1,
                "banding": {"diagonal": "pvc2"},
            },
            _PVC,
        )
