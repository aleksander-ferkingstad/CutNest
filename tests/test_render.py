"""Smoke tests for the PDF renderer."""

from __future__ import annotations

from pathlib import Path

from cutnest.expand import expand
from cutnest.loader import load_project
from cutnest.model import Project
from cutnest.render.pdf import _assembly_color_map, _band_color, render_figures, render_pdf
from tests.conftest import NaiveStrategy

REPO_ROOT = Path(__file__).resolve().parent.parent
SAMPLE_CUTLIST = REPO_ROOT / "tests" / "fixtures" / "sample_cutlist.toml"


def test_render_pdf_produces_valid_file(tmp_path: Path) -> None:
    project = load_project(SAMPLE_CUTLIST)
    solution = NaiveStrategy().solve(expand(project), project.options)

    out = render_pdf(solution, project, tmp_path / "out.pdf")

    assert out.exists()
    data = out.read_bytes()
    assert data.startswith(b"%PDF")
    # Sanity: > 1 KB, less than 5 MB.
    assert 1024 < len(data) < 5 * 1024 * 1024


def test_render_pdf_test_fit_smaller_than_full(tmp_path: Path) -> None:
    project = load_project(SAMPLE_CUTLIST)

    full = NaiveStrategy().solve(expand(project), project.options)
    proto = NaiveStrategy().solve(expand(project, test_fit=True), project.options)

    full_path = render_pdf(full, project, tmp_path / "full.pdf")
    proto_path = render_pdf(proto, project, tmp_path / "proto.pdf")

    assert proto_path.stat().st_size < full_path.stat().st_size


def test_render_pdf_includes_cut_sequence(tmp_path: Path) -> None:
    """Smoke test: a many-part solution still renders without raising
    (exercises the cut-tree walk inside `_draw_sheet`)."""
    project = load_project(SAMPLE_CUTLIST)
    solution = NaiveStrategy().solve(expand(project), project.options)

    out = render_pdf(solution, project, tmp_path / "cuts.pdf")
    assert out.exists()
    assert out.read_bytes().startswith(b"%PDF")


def test_free_layout_draws_no_guillotine_cuts(tmp_path: Path, monkeypatch) -> None:
    """A free (CNC) layout must never render guillotine cut strips, even when the
    packing happens to be guillotine-decomposable. The cut-tree build is gated on
    cut_method, so it is invoked for guillotine but skipped entirely for free.
    """
    import cutnest.render.pdf as pdf_mod

    calls = {"n": 0}
    real = pdf_mod.build_cut_tree

    def spy(sheet):
        calls["n"] += 1
        return real(sheet)

    monkeypatch.setattr(pdf_mod, "build_cut_tree", spy)

    project = load_project(SAMPLE_CUTLIST)
    plan = expand(project)

    guillotine = NaiveStrategy().solve(plan, project.options)
    render_pdf(guillotine, project, tmp_path / "g.pdf")
    assert calls["n"] > 0  # guillotine path walks the cut tree

    calls["n"] = 0
    free_opts = project.options.model_copy(update={"cut_method": "free"})
    free_project = project.model_copy(update={"options": free_opts})
    free = NaiveStrategy().solve(plan, free_opts)
    render_pdf(free, free_project, tmp_path / "f.pdf")
    assert calls["n"] == 0  # free path never touches the guillotine cut tree


def test_band_color_is_stable_and_in_palette() -> None:
    from cutnest.render.pdf import _BAND_PALETTE

    assert _band_color("pvc-2mm") == _band_color("pvc-2mm")  # deterministic
    assert _band_color("pvc-2mm") in _BAND_PALETTE


def test_render_draws_a_band_mark_per_banded_edge() -> None:
    # A grained, banded part renders band-mark lines (one per banded edge) and
    # a grain arrow — exercising the new drawing without raising.
    project = Project.model_validate(
        {
            "project": {"name": "r", "units": "mm"},
            "stock": {
                "ply": {
                    "material": "m",
                    "length": 2000,
                    "width": 1000,
                    "thickness": 18,
                    "quantity": 3,
                    "grain": "length",
                }
            },
            "banding": {"pvc": {"thickness": 2.0}},
            "assembly": {
                "a": {
                    "stock": "m",
                    "quantity": 1,
                    "parts": [
                        {
                            "name": "p",
                            "length": 800,
                            "width": 300,
                            "quantity": 2,
                            "grain": "length",
                            "banding": {"top": "pvc", "left": "pvc"},
                        },
                    ],
                }
            },
            "options": {"respect_grain": False},  # naive packer ignores grain
        }
    )
    sol = NaiveStrategy().solve(expand(project), project.options)
    figs = render_figures(sol, project)

    from cutnest.render.pdf import _BAND_PALETTE

    sheet0 = sol.sheets[0]
    banded_edges = sum(len(p.instance.banding) for p in sheet0.placements)
    assert banded_edges >= 2
    # One band-mark line (in a band-palette colour) per banded edge.
    band_lines = [ln for ln in figs[0].axes[0].lines if ln.get_color() in _BAND_PALETTE]
    assert len(band_lines) == banded_edges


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
            r = int(hex_color[1:3], 16) / 255
            g = int(hex_color[3:5], 16) / 255
            b = int(hex_color[5:7], 16) / 255
            _, lum, _ = colorsys.rgb_to_hls(r, g, b)
            return lum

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
    solution = NaiveStrategy().solve(expand(project), project.options)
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
    solution = NaiveStrategy().solve(expand(project), project.options)

    fig = Figure()
    _draw_summary(fig, project, solution)

    title = fig.get_suptitle()
    assert "summary" in title
    assert project.project.name in title
    assert "—" not in title, "summary title must use ASCII hyphens, not em-dashes"
