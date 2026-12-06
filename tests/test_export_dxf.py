"""Tests for the per-sheet DXF exporter."""

from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner
from ezdxf.entities.dxfentity import DXFEntity
from ezdxf.filemanagement import readfile

from cutnest.cli import main
from cutnest.expand import expand
from cutnest.export.dxf import write_dxf
from cutnest.loader import load_project
from cutnest.model import Project
from cutnest.pack import packsolver
from cutnest.pack.base import Sheet, Solution
from tests.conftest import NaiveStrategy

REPO_ROOT = Path(__file__).resolve().parent.parent
SAMPLE_CUTLIST = REPO_ROOT / "tests" / "fixtures" / "sample_cutlist.toml"
IMPERIAL = REPO_ROOT / "benchmarks" / "projects" / "imperial.toml"


def test_dxf_inch_project_sets_inch_units(tmp_path: Path) -> None:
    from ezdxf import units as ez_units
    from ezdxf.filemanagement import readfile

    project = load_project(IMPERIAL)
    solution = NaiveStrategy().solve(expand(project), project.options)
    paths = write_dxf(solution, project, tmp_path)

    doc = readfile(str(paths[0]))
    assert doc.units == ez_units.IN  # mm projects use ez_units.MM


def _solve() -> tuple[Solution, Project]:
    project = load_project(SAMPLE_CUTLIST)
    solution = NaiveStrategy().solve(expand(project), project.options)
    return solution, project


def _layers(path: Path) -> set[str]:
    doc = readfile(str(path))
    return {layer.dxf.name for layer in doc.layers}


def _entities_on_layer(path: Path, layer: str) -> list[DXFEntity]:
    doc = readfile(str(path))
    return [e for e in doc.modelspace() if e.dxf.layer == layer]


def _polyline_bbox(entity: DXFEntity) -> tuple[float, float, float, float]:
    """Return (xmin, ymin, xmax, ymax) for a closed LWPOLYLINE rectangle.

    Typed as ``DXFEntity`` (not ``LWPolyline``) so callers can pass
    the loosely-typed iterables coming back from ``modelspace()``
    without ``cast()`` noise; we duck-type on ``get_points()``.
    """
    pts = list(entity.get_points())  # type: ignore[attr-defined]
    xs = [float(p[0]) for p in pts]
    ys = [float(p[1]) for p in pts]
    return min(xs), min(ys), max(xs), max(ys)


def test_write_dxf_creates_one_file_per_sheet(tmp_path: Path) -> None:
    solution, project = _solve()

    files = write_dxf(solution, project, tmp_path / "dxf")

    assert len(files) == len(solution.sheets)
    for p in files:
        assert p.exists()
        assert p.suffix == ".dxf"


def test_write_dxf_filenames_include_sheet_number_and_stock(tmp_path: Path) -> None:
    solution, project = _solve()

    files = write_dxf(solution, project, tmp_path / "dxf")

    for number, (sheet, path) in enumerate(zip(solution.sheets, files, strict=True), start=1):
        assert path.name == f"sheet-{number}-{sheet.stock_id}.dxf"


def test_write_dxf_defines_expected_layers(tmp_path: Path) -> None:
    solution, project = _solve()

    files = write_dxf(solution, project, tmp_path / "dxf")

    # Every sheet must define the full layer palette even if it
    # doesn't use all of them — downstream tools key off layer names.
    for path in files:
        layers = _layers(path)
        assert {"SHEET", "TRIM", "PARTS", "LABELS"}.issubset(layers)


def test_write_dxf_emits_one_polyline_per_placement(tmp_path: Path) -> None:
    solution, project = _solve()

    files = write_dxf(solution, project, tmp_path / "dxf")

    for sheet, path in zip(solution.sheets, files, strict=True):
        parts = _entities_on_layer(path, "PARTS")
        assert len(parts) == len(sheet.placements)
        for entity in parts:
            assert entity.dxftype() == "LWPOLYLINE"
            # closed is set on the LWPOLYLINE we wrote; access is fine
            # at runtime even if pyright can't prove it through the
            # DXFEntity base class.
            assert entity.closed  # type: ignore[attr-defined]


def test_write_dxf_part_polylines_match_placement_dimensions(tmp_path: Path) -> None:
    solution, project = _solve()

    files = write_dxf(solution, project, tmp_path / "dxf")

    # The set of (length, width) sizes coming out of the DXF should
    # match the set going in — order-independent because the writer
    # doesn't promise any particular per-placement ordering.
    for sheet, path in zip(solution.sheets, files, strict=True):
        expected = sorted((round(p.length, 3), round(p.width, 3)) for p in sheet.placements)
        actual = []
        for entity in _entities_on_layer(path, "PARTS"):
            xmin, ymin, xmax, ymax = _polyline_bbox(entity)
            actual.append((round(xmax - xmin, 3), round(ymax - ymin, 3)))
        assert sorted(actual) == expected


def test_write_dxf_flips_y_axis_for_top_down_input(tmp_path: Path) -> None:
    """A placement at the top of our top-down sheet must land at the
    top (high Y) of the Y-up DXF — never at the bottom."""
    solution, project = _solve()

    files = write_dxf(solution, project, tmp_path / "dxf")

    for sheet, path in zip(solution.sheets, files, strict=True):
        if not sheet.placements:
            continue
        # Top-most placement in the model (smallest y, top-down).
        top = min(sheet.placements, key=lambda p: p.y)
        expected_top_edge_dxf = sheet.nominal_width - (top.y + sheet.trim_edge)
        # And the matching DXF rectangle should reach that Y at its
        # top edge (== high Y in DXF).
        max_y_in_parts = max(_polyline_bbox(e)[3] for e in _entities_on_layer(path, "PARTS"))
        assert max_y_in_parts == pytest.approx(expected_top_edge_dxf, abs=0.01)


def test_write_dxf_sheet_outline_uses_nominal_dimensions(tmp_path: Path) -> None:
    solution, project = _solve()

    files = write_dxf(solution, project, tmp_path / "dxf")

    for sheet, path in zip(solution.sheets, files, strict=True):
        outlines = _entities_on_layer(path, "SHEET")
        assert len(outlines) == 1
        xmin, ymin, xmax, ymax = _polyline_bbox(outlines[0])
        assert (xmin, ymin) == (0.0, 0.0)
        assert xmax == pytest.approx(sheet.nominal_length)
        assert ymax == pytest.approx(sheet.nominal_width)


def test_write_dxf_trim_band_drawn_when_trim_edge_positive(tmp_path: Path) -> None:
    solution, project = _solve()
    # cutlist.toml has trim_edge = 10, so this should be non-empty.
    assert solution.sheets[0].trim_edge > 0

    files = write_dxf(solution, project, tmp_path / "dxf")

    for sheet, path in zip(solution.sheets, files, strict=True):
        trim_outlines = _entities_on_layer(path, "TRIM")
        assert len(trim_outlines) == 1
        xmin, ymin, xmax, ymax = _polyline_bbox(trim_outlines[0])
        assert (xmin, ymin) == (sheet.trim_edge, sheet.trim_edge)
        assert xmax == pytest.approx(sheet.trim_edge + sheet.length)
        assert ymax == pytest.approx(sheet.trim_edge + sheet.width)


def test_write_dxf_no_trim_layer_geometry_when_trim_edge_zero(tmp_path: Path) -> None:
    """When trim_edge == 0, the layer must still exist (predictable
    structure) but carry no geometry."""
    project = load_project(SAMPLE_CUTLIST)
    project.options.trim_edge = 0
    solution = NaiveStrategy().solve(expand(project), project.options)

    files = write_dxf(solution, project, tmp_path / "dxf")

    for path in files:
        assert "TRIM" in _layers(path)
        assert _entities_on_layer(path, "TRIM") == []


def test_write_dxf_emits_one_label_per_placement(tmp_path: Path) -> None:
    solution, project = _solve()

    files = write_dxf(solution, project, tmp_path / "dxf")

    for sheet, path in zip(solution.sheets, files, strict=True):
        labels = _entities_on_layer(path, "LABELS")
        assert len(labels) == len(sheet.placements)
        for entity in labels:
            assert entity.dxftype() == "TEXT"
            # Label always contains the copy marker "#<n>".
            assert "#" in entity.dxf.text


def test_write_dxf_units_are_millimetres(tmp_path: Path) -> None:
    solution, project = _solve()

    files = write_dxf(solution, project, tmp_path / "dxf")

    # ezdxf.units.MM == 4. Hard-code the integer so the test still
    # makes sense at a glance.
    for path in files:
        doc = readfile(str(path))
        assert doc.units == 4


def test_write_dxf_creates_parent_directory(tmp_path: Path) -> None:
    solution, project = _solve()

    nested = tmp_path / "deep" / "nested" / "out"
    files = write_dxf(solution, project, nested)

    assert nested.is_dir()
    assert all(p.parent == nested for p in files)


def test_write_dxf_dxf_suffix_path_uses_stem_as_prefix(tmp_path: Path) -> None:
    """``foo.dxf`` becomes ``foo-sheet-<N>-<stock>.dxf`` inside ``foo``'s
    parent directory — lets a user pick one prefix per job without a
    second flag."""
    solution, project = _solve()

    files = write_dxf(solution, project, tmp_path / "job.dxf")

    assert all(p.parent == tmp_path for p in files)
    for number, (sheet, path) in enumerate(zip(solution.sheets, files, strict=True), start=1):
        assert path.name == f"job-sheet-{number}-{sheet.stock_id}.dxf"


def test_write_dxf_skips_unplaced_parts(tmp_path: Path) -> None:
    """Unplaced parts have no position. They must not produce DXF
    files or geometry; CSV / PDF already record them."""
    project = load_project(SAMPLE_CUTLIST)
    # Force unplaced parts by shrinking every stock to a single sheet.
    # Dropping the secondary stock outright would break parts that
    # explicitly target it (e.g. hardboard drawer bottoms) -- expand
    # fails with KeyError before the strategy runs.
    for stock in project.stock.values():
        stock.quantity = 1

    solution = NaiveStrategy().solve(expand(project), project.options)
    assert solution.unplaced, "test setup expected at least one unplaced part"

    files = write_dxf(solution, project, tmp_path / "dxf")

    # One file per *placed* sheet; nothing for unplaced parts.
    assert len(files) == len(solution.sheets)


def test_write_dxf_handles_sheet_with_no_placements(tmp_path: Path) -> None:
    """An empty sheet still writes a file with the layer scaffold,
    sheet outline, and (if applicable) trim band — but zero parts."""
    project = load_project(SAMPLE_CUTLIST)
    stock = next(iter(project.stock.values()))
    empty_sheet = Sheet(
        stock_id=stock.id,
        index=0,
        length=stock.length - 20,
        width=stock.width - 20,
        placements=(),
        trim_edge=10,
    )
    solution = Solution(strategy="manual", sheets=(empty_sheet,), unplaced=())

    files = write_dxf(solution, project, tmp_path / "dxf")

    assert len(files) == 1
    assert _entities_on_layer(files[0], "PARTS") == []
    assert _entities_on_layer(files[0], "LABELS") == []
    assert len(_entities_on_layer(files[0], "SHEET")) == 1
    assert len(_entities_on_layer(files[0], "TRIM")) == 1


@pytest.mark.slow
@pytest.mark.skipif(
    not packsolver.available(),
    reason="CLI solve path needs the PackingSolver binary",
)
def test_cli_dxf_flag_writes_files(tmp_path: Path) -> None:
    runner = CliRunner()
    out_dir = tmp_path / "dxf"
    pdf = tmp_path / "plan.pdf"

    result = runner.invoke(
        main,
        ["-p", str(SAMPLE_CUTLIST), "-o", str(pdf), "--dxf", str(out_dir)],
    )

    assert result.exit_code == 0, result.output
    files = sorted(out_dir.glob("*.dxf"))
    assert files, "expected at least one DXF file"
    # Each filename surfaced in the CLI output.
    for p in files:
        assert str(p) in result.output
