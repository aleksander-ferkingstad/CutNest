"""Inch / fractional input units, normalised to mm at load."""

from __future__ import annotations

import pytest

from cutnest.expand import expand
from cutnest.model import Project
from cutnest.units import (
    MM_PER_INCH,
    fmt_area,
    fmt_dims,
    fmt_length,
    from_mm,
    length_suffix,
    parse_measure,
    to_mm,
)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (12, 12.0),
        (12.5, 12.5),
        ("12", 12.0),
        ("12.5", 12.5),
        ("23 1/2", 23.5),
        ("23-1/2", 23.5),
        ("1/2", 0.5),
        ("1 1/4", 1.25),
        ('23 1/2"', 23.5),
    ],
)
def test_parse_measure(text, expected) -> None:
    assert parse_measure(text) == pytest.approx(expected)


def test_parse_measure_rejects_garbage() -> None:
    with pytest.raises(ValueError):
        parse_measure("wide")


def _inch_raw(parts: list) -> dict:
    return {
        "project": {"name": "i", "units": "inch"},
        "stock": {
            "ply": {"material": "ply", "length": 96, "width": 48, "thickness": "3/4", "quantity": 5}
        },
        "assembly": {"a": {"quantity": 1, "parts": [{"stock": "ply", **p} for p in parts]}},
        "options": {"kerf": "1/8"},
    }


def test_to_mm_converts_dimensions_not_counts() -> None:
    raw = to_mm(_inch_raw([{"name": "p", "length": "23 1/2", "width": 12, "quantity": 4}]))
    stock = raw["stock"]["ply"]
    assert stock["length"] == pytest.approx(96 * MM_PER_INCH)
    assert stock["thickness"] == pytest.approx(0.75 * MM_PER_INCH)
    assert stock["quantity"] == 5  # count untouched
    part = raw["assembly"]["a"]["parts"][0]
    assert part["length"] == pytest.approx(23.5 * MM_PER_INCH)
    assert part["quantity"] == 4  # count untouched
    assert raw["options"]["kerf"] == pytest.approx(0.125 * MM_PER_INCH)


def test_to_mm_leaves_obsolete_work_settings_untouched() -> None:
    raw = _inch_raw([])
    raw["options"]["work"] = {
        "rail_length": 110,
        "rail_overhang": 12,
        "awkward_short_side": 16,
        "awkward_long_side": 24,
        "mitre_capacity": 12,
        "rail_join_s": 60,
        "tools": {
            "table_saw": {
                "max_cut_span": 48,
                "max_piece_long_side": 96,
                "max_piece_short_side": 24,
                "setup_s": 30,
            }
        },
    }
    work = to_mm(raw)["options"]["work"]
    assert work["rail_length"] == 110
    assert work["rail_overhang"] == 12
    assert work["awkward_short_side"] == 16
    assert work["awkward_long_side"] == 24
    assert work["mitre_capacity"] == 12
    table_saw = work["tools"]["table_saw"]
    assert table_saw["max_cut_span"] == 48
    assert table_saw["max_piece_long_side"] == 96
    assert table_saw["max_piece_short_side"] == 24
    assert table_saw["setup_s"] == 30
    assert work["rail_join_s"] == 60


def test_mm_project_unchanged() -> None:
    raw = {"project": {"name": "m", "units": "mm"}, "stock": {}, "options": {"kerf": 3.0}}
    assert to_mm(raw) is raw  # mm projects returned as-is


def test_inch_project_validates_and_expands_in_mm() -> None:
    project = Project.model_validate(
        to_mm(_inch_raw([{"name": "shelf", "length": "23 1/2", "width": "11 3/4", "quantity": 2}]))
    )
    assert project.stock["ply"].length == pytest.approx(96 * MM_PER_INCH)
    inst = expand(project).instances[0]
    assert inst.length == pytest.approx(23.5 * MM_PER_INCH)
    assert inst.width == pytest.approx(11.75 * MM_PER_INCH)


def test_output_formatters() -> None:
    # mm: integer length, m^2 area, "mm" suffix.
    assert fmt_length(596.9, "mm") == "597"
    assert fmt_dims(2440, 1220, "mm") == "2440 x 1220 mm"
    assert fmt_area(1_000_000, "mm") == "1.00 m^2"
    assert length_suffix("mm") == "mm"
    assert from_mm(25.4, "mm") == 25.4

    # inch: decimal inches, ft^2 area, "in" suffix.
    assert fmt_length(25.4, "inch") == "1.000"
    assert fmt_dims(254.0, 254.0, "inch") == "10.000 x 10.000 in"
    assert from_mm(25.4, "inch") == pytest.approx(1.0)
    assert length_suffix("inch") == "in"
    # 1 ft^2 = (304.8 mm)^2 -> "1.00 ft^2"
    assert fmt_area(304.8 * 304.8, "inch") == "1.00 ft^2"


def test_param_ref_not_treated_as_measure() -> None:
    # A "param.<id>" string under length must survive conversion untouched.
    raw = _inch_raw([{"name": "p", "length": "param.depth", "width": 12, "quantity": 1}])
    raw["param"] = {"depth": {"value": 20, "min": 18, "max": 24, "step": 1}}
    out = to_mm(raw)
    assert out["assembly"]["a"]["parts"][0]["length"] == "param.depth"
    assert out["param"]["depth"]["value"] == pytest.approx(20 * MM_PER_INCH)
