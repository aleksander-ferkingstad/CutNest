"""Tests for the per-part CSV exporter."""

from __future__ import annotations

import csv
from pathlib import Path

import pytest

from cutnest.expand import expand
from cutnest.export.csv import COLUMNS, write_csv
from cutnest.loader import load_project
from cutnest.model import Project
from cutnest.pack.base import Placement, Sheet, Solution
from cutnest.pack.cut_metrics import estimate_manual_cut_metrics
from cutnest.pack.validate import validate_solution
from cutnest.render.pdf import render_figures
from tests.conftest import NaiveStrategy

REPO_ROOT = Path(__file__).resolve().parent.parent
SAMPLE_CUTLIST = REPO_ROOT / "tests" / "fixtures" / "sample_cutlist.toml"
IMPERIAL = REPO_ROOT / "benchmarks" / "projects" / "imperial.toml"


def test_write_csv_inch_project_uses_inch_columns_and_values(tmp_path: Path) -> None:
    project = load_project(IMPERIAL)
    solution = NaiveStrategy().solve(expand(project), project.options)

    header, rows = _read(write_csv(solution, project, tmp_path / "cuts.csv"))

    assert "length_in" in header and "x_in" in header
    assert not any(c.endswith("_mm") for c in header)
    placed = [r for r in rows if r["sheet"] != "unplaced"]
    # The 72-inch side panel shows as decimal inches, not 1828 mm.
    assert any(abs(float(r["native_length_in"]) - 72.0) < 0.01 for r in placed)


@pytest.mark.parametrize(("units", "suffix", "to_mm"), [("mm", "mm", 1.0), ("inch", "in", 25.4)])
def test_write_csv_preserves_fractional_clearance_and_dimensions(
    tmp_path: Path, units: str, suffix: str, to_mm: float
) -> None:
    project = Project.model_validate(
        {
            "project": {"name": "precision", "units": units},
            "stock": {
                "sheet": {
                    "material": "m",
                    "length": 200,
                    "width": 100,
                    "thickness": 18,
                    "quantity": 1,
                }
            },
            "assembly": {
                "box": {
                    "parts": [
                        {"name": "a", "stock": "m", "length": 80.04, "width": 30.05, "quantity": 1},
                        {
                            "name": "b",
                            "stock": "m",
                            "length": 60.125,
                            "width": 30.05,
                            "quantity": 1,
                        },
                        {"name": "c", "stock": "m", "length": 20.0125, "width": 10, "quantity": 1},
                    ]
                }
            },
            "options": {"kerf": 2.2, "part_spacing": 0.1, "trim_edge": 0.15},
        }
    )
    plan = expand(project)
    a, b, c = plan.instances
    sheet = Sheet(
        "sheet",
        0,
        199.7,
        99.7,
        (
            Placement(a, 0, 0, a.length, a.width, False),
            Placement(b, 82.4, 0, b.length, b.width, False),
        ),
        0.15,
    )
    solution = Solution("test", (sheet,), (c,))
    assert not validate_solution(solution, plan, project.options)

    _, rows = _read(write_csv(solution, project, tmp_path / "cuts.csv"))
    first, second, unplaced = rows
    x1, x2 = (float(row[f"x_{suffix}"]) * to_mm for row in (first, second))
    length = float(first[f"length_{suffix}"]) * to_mm
    assert x1 == pytest.approx(0.15, abs=1e-10)
    assert x2 == pytest.approx(82.55, abs=1e-10)
    assert length == pytest.approx(80.04, abs=1e-10)
    assert float(first[f"width_{suffix}"]) * to_mm == pytest.approx(30.05, abs=1e-10)
    assert x2 - x1 - length >= project.options.kerf + project.options.part_spacing - 1e-9
    assert unplaced["sheet"] == "unplaced"
    assert float(unplaced[f"native_length_{suffix}"]) * to_mm == pytest.approx(20.0125, abs=1e-10)


def _read(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    with path.open(encoding="utf-8") as f:
        reader = csv.DictReader(f)
        rows = list(reader)
    return list(reader.fieldnames or []), rows


def test_write_csv_header_matches_columns_contract(tmp_path: Path) -> None:
    project = load_project(SAMPLE_CUTLIST)
    solution = NaiveStrategy().solve(expand(project), project.options)

    out = write_csv(solution, project, tmp_path / "cuts.csv")

    header, _ = _read(out)
    assert tuple(header) == COLUMNS


def test_write_csv_row_count_matches_placed_plus_unplaced(tmp_path: Path) -> None:
    project = load_project(SAMPLE_CUTLIST)
    solution = NaiveStrategy().solve(expand(project), project.options)

    out = write_csv(solution, project, tmp_path / "cuts.csv")
    _, rows = _read(out)

    placed = sum(len(s.placements) for s in solution.sheets)
    assert len(rows) == placed + len(solution.unplaced)


def test_write_csv_per_placement_fields_match_solution(tmp_path: Path) -> None:
    project = load_project(SAMPLE_CUTLIST)
    solution = NaiveStrategy().solve(expand(project), project.options)

    out = write_csv(solution, project, tmp_path / "cuts.csv")
    _, rows = _read(out)

    by_part: dict[tuple[str, str, str], dict[str, str]] = {}
    for r in rows:
        if r["sheet"] == "unplaced":
            continue
        key = (r["sheet"], r["assembly"], r["copy"])
        # Multiple parts in the same (sheet, assembly, copy) is fine —
        # just index the first one we see for this spot check.
        by_part.setdefault(key, r)

    # Spot-check one specific placement: first placement on sheet 1.
    sheet = solution.sheets[0]
    expected_first = sorted(sheet.placements, key=lambda p: (p.y, p.x))[0]
    first = next(
        r
        for r in rows
        if r["sheet"] == "1"
        and r["assembly"] == expected_first.instance.assembly_id
        and int(r["x_mm"]) == round(expected_first.x + sheet.trim_edge)
    )

    assert first["stock"] == sheet.stock_id
    assert first["part_name"] == expected_first.instance.part_name
    assert int(first["y_mm"]) == round(expected_first.y + sheet.trim_edge)
    assert int(first["length_mm"]) == round(expected_first.length)
    assert int(first["width_mm"]) == round(expected_first.width)
    assert first["rotated"] in {"TRUE", "FALSE"}
    assert int(first["native_length_mm"]) == round(expected_first.instance.length)
    assert int(first["native_width_mm"]) == round(expected_first.instance.width)


def test_write_csv_coordinates_include_trim_edge_offset(tmp_path: Path) -> None:
    """x/y in the CSV should be absolute on the nominal sheet, i.e.
    they include the trim band offset just like the PDF does."""
    project = load_project(SAMPLE_CUTLIST)
    solution = NaiveStrategy().solve(expand(project), project.options)

    # If trim_edge is zero this test is trivially true — but the test
    # still proves there's no double-subtraction bug introduced later.
    out = write_csv(solution, project, tmp_path / "cuts.csv")
    _, rows = _read(out)

    sheet = solution.sheets[0]
    trim = sheet.trim_edge
    # The smallest x on sheet 1 should equal the smallest placement x
    # plus trim — never less than trim itself.
    sheet1_xs = [int(r["x_mm"]) for r in rows if r["sheet"] == "1"]
    assert min(sheet1_xs) >= trim


def test_write_csv_unplaced_rows_have_empty_position(tmp_path: Path) -> None:
    project = load_project(SAMPLE_CUTLIST)
    # Force unplaced parts by shrinking every stock to a single sheet.
    # Dropping the secondary stock entirely would break parts that
    # explicitly target it (e.g. hardboard drawer bottoms) -- the
    # expand step then fails with KeyError before the strategy runs.
    for stock in project.stock.values():
        stock.quantity = 1

    solution = NaiveStrategy().solve(expand(project), project.options)
    assert solution.unplaced, "test setup expected at least one unplaced part"

    out = write_csv(solution, project, tmp_path / "cuts.csv")
    _, rows = _read(out)

    unplaced_rows = [r for r in rows if r["sheet"] == "unplaced"]
    assert len(unplaced_rows) == len(solution.unplaced)
    for r in unplaced_rows:
        assert r["x_mm"] == ""
        assert r["y_mm"] == ""
        assert r["length_mm"] == ""
        assert r["width_mm"] == ""
        # native dimensions still populated so the row is actionable.
        assert r["native_length_mm"] != ""
        assert r["native_width_mm"] != ""


def test_write_csv_rows_ordered_top_down_left_to_right(tmp_path: Path) -> None:
    project = load_project(SAMPLE_CUTLIST)
    solution = NaiveStrategy().solve(expand(project), project.options)

    out = write_csv(solution, project, tmp_path / "cuts.csv")
    _, rows = _read(out)

    # Within each sheet, rows must be ordered by (y, x). Sheet index
    # is per-stock, so two stocks each produce a "sheet 1" row -- key
    # the grouping on (stock, sheet) to keep their placements apart.
    by_sheet: dict[tuple[str, str], list[tuple[int, int]]] = {}
    for r in rows:
        if r["sheet"] == "unplaced":
            continue
        by_sheet.setdefault((r["stock"], r["sheet"]), []).append((int(r["y_mm"]), int(r["x_mm"])))

    for sheet_key, coords in by_sheet.items():
        assert coords == sorted(coords), f"sheet {sheet_key} not sorted by (y, x)"


def test_multi_stock_plan_numbers_match_drawings_and_setting_references(tmp_path: Path) -> None:
    project = load_project(SAMPLE_CUTLIST)
    solution = NaiveStrategy().solve(expand(project), project.options)
    assert len({sheet.stock_id for sheet in solution.sheets}) > 1
    _, rows = _read(write_csv(solution, project, tmp_path / "cuts.csv"))
    figures = render_figures(solution, project, include_summary=False)
    for number, (sheet, figure) in enumerate(zip(solution.sheets, figures, strict=True), start=1):
        matching = [row for row in rows if row["plan_sheet"] == str(number)]
        assert len(matching) == len(sheet.placements)
        assert all(row["stock"] == sheet.stock_id for row in matching)
        assert all(row["sheet"] == str(sheet.index + 1) for row in matching)
        assert f"sheet {number} of {len(solution.sheets)}" in figure._suptitle.get_text()
    work = estimate_manual_cut_metrics(solution.sheets, kerf=project.options.kerf)
    references = [ref for batch in work.setting_batches for ref in batch.sheets]
    assert len({ref.stock_id for ref in references}) > 1
    assert all(solution.sheets[ref.index - 1].stock_id == ref.stock_id for ref in references)


def test_write_csv_creates_parent_directory(tmp_path: Path) -> None:
    project = load_project(SAMPLE_CUTLIST)
    solution = NaiveStrategy().solve(expand(project), project.options)

    nested = tmp_path / "deep" / "nested" / "cuts.csv"
    out = write_csv(solution, project, nested)

    assert out.exists()
    assert out == nested


def test_columns_contract_is_stable() -> None:
    """Trip-wire: anyone adding/removing a column must update this test
    AND think about whether downstream consumers will break."""
    assert COLUMNS == (
        "sheet",
        "stock",
        "assembly",
        "copy",
        "part_id",
        "part_name",
        "x_mm",
        "y_mm",
        "length_mm",
        "width_mm",
        "rotated",
        "native_length_mm",
        "native_width_mm",
        "grain",
        "plan_sheet",
    )
