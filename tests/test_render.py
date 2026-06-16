"""Smoke tests for the PDF renderer."""

from __future__ import annotations

from pathlib import Path

from cutnest.expand import expand
from cutnest.loader import load_project
from cutnest.pack.cuts import CutsStrategy
from cutnest.pack.waste import WasteStrategy
from cutnest.render.pdf import _ASSEMBLY_PALETTE, _assembly_color_map, render_pdf

REPO_ROOT = Path(__file__).resolve().parent.parent
SAMPLE_CUTLIST = REPO_ROOT / "tests" / "fixtures" / "sample_cutlist.toml"


def test_render_pdf_produces_valid_file(tmp_path: Path) -> None:
    project = load_project(SAMPLE_CUTLIST)
    solution = WasteStrategy().solve(expand(project), project.options)

    out = render_pdf(solution, project, tmp_path / "out.pdf")

    assert out.exists()
    data = out.read_bytes()
    assert data.startswith(b"%PDF")
    # Sanity: > 1 KB, less than 5 MB.
    assert 1024 < len(data) < 5 * 1024 * 1024


def test_render_pdf_test_fit_smaller_than_full(tmp_path: Path) -> None:
    project = load_project(SAMPLE_CUTLIST)

    full = WasteStrategy().solve(expand(project), project.options)
    proto = WasteStrategy().solve(expand(project, test_fit=True), project.options)

    full_path = render_pdf(full, project, tmp_path / "full.pdf")
    proto_path = render_pdf(proto, project, tmp_path / "proto.pdf")

    assert proto_path.stat().st_size < full_path.stat().st_size


def test_render_pdf_includes_cut_sequence_for_cuts_strategy(tmp_path: Path) -> None:
    """Smoke test: cuts strategy + many parts still renders without raising
    (exercises the cut-tree walk inside `_draw_sheet`)."""
    project = load_project(SAMPLE_CUTLIST)
    solution = CutsStrategy().solve(expand(project), project.options)

    out = render_pdf(solution, project, tmp_path / "cuts.pdf")
    assert out.exists()
    assert out.read_bytes().startswith(b"%PDF")


def test_assembly_color_map_keyed_by_assembly_and_index() -> None:
    """Color map is keyed by (assembly_id, copy_index) tuples."""
    project = load_project(SAMPLE_CUTLIST)
    cmap = _assembly_color_map(project)

    for (aid, idx), color in cmap.items():
        assert aid in project.assembly
        assert 0 <= idx < project.assembly[aid].quantity
        assert color.startswith("#")


def test_assembly_color_map_gradient_within_assembly() -> None:
    """Multiple copies of the same assembly get distinct shades."""
    project = load_project(SAMPLE_CUTLIST)
    cmap = _assembly_color_map(project)

    for aid, asm in project.assembly.items():
        if asm.quantity > 1:
            shades = [cmap[(aid, idx)] for idx in range(asm.quantity)]
            assert len(set(shades)) == asm.quantity, f"{aid} copies share a color"


def test_assembly_color_map_first_copy_lightest() -> None:
    """Copy 0 must have higher lightness than the last copy."""
    import colorsys
    project = load_project(SAMPLE_CUTLIST)
    cmap = _assembly_color_map(project)

    for aid, asm in project.assembly.items():
        if asm.quantity < 2:
            continue
        def lightness(hex_color: str) -> float:
            r, g, b = int(hex_color[1:3], 16)/255, int(hex_color[3:5], 16)/255, int(hex_color[5:7], 16)/255
            _, l, _ = colorsys.rgb_to_hls(r, g, b)
            return l
        assert lightness(cmap[(aid, 0)]) > lightness(cmap[(aid, asm.quantity - 1)])


def test_assembly_color_map_is_stable_across_calls() -> None:
    """Same project in → same colours out (no random ordering)."""
    project = load_project(SAMPLE_CUTLIST)
    assert _assembly_color_map(project) == _assembly_color_map(project)


def test_draw_sheet_title_shows_sheet_n_of_m(tmp_path: Path) -> None:
    """Per-sheet page title must include 'sheet N of M' so the cutter
    can immediately see which page of the job they're holding."""
    from matplotlib.figure import Figure

    from cutnest.render.pdf import _draw_sheet

    project = load_project(SAMPLE_CUTLIST)
    solution = WasteStrategy().solve(expand(project), project.options)
    assert len(solution.sheets) >= 2, "test setup expected a multi-sheet solution"

    fig = Figure()
    _draw_sheet(
        fig,
        project,
        solution.sheets[0],
        kerf=project.options.kerf,
        total_sheets=len(solution.sheets),
    )

    title = fig.get_suptitle()
    assert f"sheet 1 of {len(solution.sheets)}" in title
    assert solution.sheets[0].stock_id in title


def test_draw_summary_title_uses_hyphen_separator() -> None:
    """Sheet and summary titles both use ASCII hyphens (no em-dashes), so
    the title rendering is consistent across pages and free of the kind
    of unicode that confuses copy-paste into a shop-floor terminal."""
    from matplotlib.figure import Figure

    from cutnest.render.pdf import _draw_summary

    project = load_project(SAMPLE_CUTLIST)
    solution = WasteStrategy().solve(expand(project), project.options)

    fig = Figure()
    _draw_summary(fig, project, solution)

    title = fig.get_suptitle()
    assert "summary" in title
    assert project.project.name in title
    assert "—" not in title, "summary title must use ASCII hyphens, not em-dashes"
