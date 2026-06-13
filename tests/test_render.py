"""Smoke tests for the PDF renderer."""

from __future__ import annotations

from pathlib import Path

from matplotlib.figure import Figure
from matplotlib.patches import Rectangle

from cutnest.expand import expand
from cutnest.loader import load_project
from cutnest.pack.cut_tree import Region
from cutnest.pack.cuts import CutsStrategy
from cutnest.pack.waste import WasteStrategy
from cutnest.render.pdf import _draw_offcut_highlight, render_pdf

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_render_pdf_produces_valid_file(tmp_path: Path) -> None:
    project = load_project(REPO_ROOT / "cutlist.toml")
    solution = WasteStrategy().solve(expand(project), project.options)

    out = render_pdf(solution, project, tmp_path / "out.pdf")

    assert out.exists()
    data = out.read_bytes()
    assert data.startswith(b"%PDF")
    # Sanity: > 1 KB, less than 5 MB.
    assert 1024 < len(data) < 5 * 1024 * 1024


def test_render_pdf_test_fit_smaller_than_full(tmp_path: Path) -> None:
    project = load_project(REPO_ROOT / "cutlist.toml")

    full = WasteStrategy().solve(expand(project), project.options)
    proto = WasteStrategy().solve(expand(project, test_fit=True), project.options)

    full_path = render_pdf(full, project, tmp_path / "full.pdf")
    proto_path = render_pdf(proto, project, tmp_path / "proto.pdf")

    assert proto_path.stat().st_size < full_path.stat().st_size


def test_render_pdf_includes_cut_sequence_for_cuts_strategy(tmp_path: Path) -> None:
    """Smoke test: cuts strategy + many parts still renders without raising
    (exercises the cut-tree walk inside `_draw_sheet`)."""
    project = load_project(REPO_ROOT / "cutlist.toml")
    solution = CutsStrategy().solve(expand(project), project.options)

    out = render_pdf(solution, project, tmp_path / "cuts.pdf")
    assert out.exists()
    assert out.read_bytes().startswith(b"%PDF")


def test_offcut_highlight_adds_dashed_rectangle_and_label() -> None:
    """`_draw_offcut_highlight` outlines the region and writes a label."""
    fig = Figure()
    ax = fig.subplots()
    before_patches = len(ax.patches)
    before_texts = len(ax.texts)

    _draw_offcut_highlight(ax, Region(100.0, 50.0, 800.0, 400.0), offset=10.0)

    # One added Rectangle, dashed, with no fill.
    new_patches = ax.patches[before_patches:]
    assert len(new_patches) == 1
    rect = new_patches[0]
    assert isinstance(rect, Rectangle)
    assert rect.get_linestyle() == "--"
    assert not rect.get_fill()

    # One added text containing the dimensions.
    new_texts = ax.texts[before_texts:]
    assert len(new_texts) == 1
    assert "800" in new_texts[0].get_text()
    assert "400" in new_texts[0].get_text()


def test_offcut_highlight_skips_regions_too_small_for_inset() -> None:
    """Sub-millimetre regions (kerf slivers etc.) don't crash the renderer."""
    fig = Figure()
    ax = fig.subplots()
    before = (len(ax.patches), len(ax.texts))

    # Length and width both smaller than 2 x inset (3 mm). The helper
    # should silently skip rather than draw a negative-sized rect.
    _draw_offcut_highlight(ax, Region(0.0, 0.0, 2.0, 2.0), offset=0.0)

    assert (len(ax.patches), len(ax.texts)) == before
