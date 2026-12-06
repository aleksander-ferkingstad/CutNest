"""Smoke tests for the PDF renderer."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from cutnest.expand import expand
from cutnest.loader import load_project
from cutnest.model import Project
from cutnest.pack.base import Placement, Sheet, Solution
from cutnest.pack.cut_metrics import ManualCutMetrics, ManualSettingBatch, ManualSettingSheet
from cutnest.render.pdf import (
    _assembly_color_map,
    _assembly_letter_map,
    _band_color,
    _draw_setting_batches,
    _draw_small_part_reference,
    part_label,
    render_figures,
    render_pdf,
)
from tests.conftest import NaiveStrategy

REPO_ROOT = Path(__file__).resolve().parent.parent
SAMPLE_CUTLIST = REPO_ROOT / "tests" / "fixtures" / "sample_cutlist.toml"


@pytest.mark.slow
def test_render_pdf_produces_valid_file(tmp_path: Path) -> None:
    project = load_project(SAMPLE_CUTLIST)
    solution = NaiveStrategy().solve(expand(project), project.options)

    out = render_pdf(solution, project, tmp_path / "out.pdf")

    assert out.exists()
    data = out.read_bytes()
    assert data.startswith(b"%PDF")
    # Sanity: > 1 KB, less than 5 MB.
    assert 1024 < len(data) < 5 * 1024 * 1024


@pytest.mark.slow
def test_render_pdf_includes_cut_sequence(tmp_path: Path) -> None:
    """Smoke test: a many-part solution still renders without raising
    (exercises the cut-tree walk inside `_draw_sheet`)."""
    project = load_project(SAMPLE_CUTLIST)
    solution = NaiveStrategy().solve(expand(project), project.options)

    out = render_pdf(solution, project, tmp_path / "cuts.pdf")
    assert out.exists()
    assert out.read_bytes().startswith(b"%PDF")


@pytest.mark.slow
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
                    "quantity": 1,
                    "parts": [
                        {
                            "stock": "m",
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


def test_excluded_assembly_is_not_in_report_legends() -> None:
    project = load_project(SAMPLE_CUTLIST)
    assemblies = dict(project.assembly)
    excluded = "60cm-cabinet"
    assemblies[excluded] = assemblies[excluded].model_copy(update={"enabled": False})
    project = project.model_copy(update={"assembly": assemblies})
    solution = NaiveStrategy().solve(expand(project), project.options)

    summary = render_figures(solution, project)[len(solution.sheets)]
    legend_text = [text.get_text() for axis in summary.axes for text in axis.texts]
    key_text = "\n".join(
        text.get_text() for text in _draw_setting_batches(project, ManualCutMetrics())[0].texts
    )
    assert not any(excluded in text for text in legend_text)
    assert excluded not in key_text
    assert "80cm-cabinet" in key_text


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
    assert any("inferred cuts" in text.get_text() for text in fig.texts)
    assert any("inferred dimensions" in text.get_text() for text in fig.texts)
    figures = render_figures(solution, project)
    summary = next(figure for figure in figures if "summary" in figure.get_suptitle())
    assert any("Inferred dimensions:" in text.get_text() for text in summary.texts)
    assert any("not tool adjustments" in text.get_text() for text in summary.texts)
    assert any("Inferred cuts:" in text.get_text() for text in summary.texts)
    assert any("not a verified cutting sequence" in text.get_text() for text in summary.texts)
    assert any("repeat-stop batches" in figure.get_suptitle() for figure in figures)


@pytest.mark.parametrize(
    ("units", "kerf", "spacing", "trim", "length", "width"),
    [
        ("mm", "2.2", "0.35", "0.25", "100.25", "45.125"),
        ("inch", "0.086614", "0.01378", "0.009843", "3.94685", "1.776575"),
    ],
)
def test_sheet_cutting_dimensions_and_clearance_are_precise_and_readable(
    units: str, kerf: str, spacing: str, trim: str, length: str, width: str
) -> None:
    from matplotlib.backends.backend_agg import FigureCanvasAgg

    project = load_project(SAMPLE_CUTLIST)
    project = project.model_copy(
        update={
            "project": project.project.model_copy(update={"units": units}),
            "options": project.options.model_copy(
                update={"kerf": 2.2, "part_spacing": 0.35, "trim_edge": 0.25}
            ),
        }
    )
    instance = replace(expand(project).instances[0], length=100.25, width=45.125)
    placement = Placement(instance, 0, 0, instance.length, instance.width, False)
    sheet = Sheet("plywood-18mm", 0, 1199.5, 699.5, (placement,), 0.25)
    figure = render_figures(Solution("test", (sheet,), ()), project, include_summary=False)[0]
    suffix = "in" if units == "inch" else "mm"

    footer = next(text for text in figure.texts if "kerf " in text.get_text())
    assert f"kerf {kerf} {suffix}" in footer.get_text()
    assert f"extra spacing {spacing} {suffix}" in footer.get_text()
    assert f"trim {trim} {suffix}" in footer.get_text()
    labels = [text.get_text() for text in figure.axes[0].texts]
    assert length in labels and width in labels

    canvas = FigureCanvasAgg(figure)
    canvas.draw()
    bounds = footer.get_window_extent(canvas.get_renderer())
    assert bounds.x0 >= 0 and bounds.x1 <= figure.bbox.x1
    assert bounds.y0 >= 0 and bounds.y1 <= figure.axes[0].get_window_extent().y0


@pytest.mark.parametrize("dimension", [400.5, 400.04])
def test_setting_batch_page_shows_directions_and_sheet_references(dimension) -> None:
    project = load_project(SAMPLE_CUTLIST)
    sample_part = expand(project).instances[0]
    metrics = ManualCutMetrics(
        setting_batches=(
            ManualSettingBatch(
                "x",
                600.0,
                (
                    ManualSettingSheet(1, "plywood", (sample_part,)),
                    ManualSettingSheet(3, "plywood", (sample_part,)),
                ),
            ),
            ManualSettingBatch(
                "y",
                dimension,
                (ManualSettingSheet(2, "plywood", (sample_part,)),),
            ),
        )
    )

    figures = _draw_setting_batches(project, metrics)
    key = figures[0]
    fig = figures[1]
    page_text = "\n".join(text.get_text() for text in fig.texts)
    key_text = "\n".join(text.get_text() for text in key.texts)
    prototype_ids = frozenset(
        assembly_id for assembly_id, assembly in project.assembly.items() if assembly.prototype
    )
    label = part_label(sample_part, _assembly_letter_map(project), prototype_ids)
    assembly = project.assembly[sample_part.assembly_id]
    copy = (
        f"({sample_part.assembly_index + 1}/{assembly.quantity})" if assembly.quantity > 1 else ""
    )

    assert "Length-axis cuts (vertical cut lines)" in page_text
    assert "Width-axis cuts (horizontal cut lines)" in page_text
    assert "sheet 1 (plywood):" in page_text
    assert f"{label}{copy}" in page_text
    assert sample_part.part_name in key_text
    assert "part key" in key.get_suptitle()
    assert "repeat-stop batches" in fig.get_suptitle()
    assert f"{dimension} mm" in page_text
    assert "not a cutting sequence" in page_text
    assert "NOT finished part sizes or stop settings" in page_text
    assert f"[{sample_part.length:g} x {sample_part.width:g} mm]" in page_text


def test_small_part_reference_preserves_copy_quantity_and_rotated_dimensions() -> None:
    project = load_project(SAMPLE_CUTLIST)
    assembly_id = next(iter(project.assembly))
    assembly = project.assembly[assembly_id]
    narrow = assembly.parts[0].model_copy(update={"width": 80.04, "quantity": 2})
    project = project.model_copy(
        update={"assembly": {assembly_id: assembly.model_copy(update={"parts": [narrow]})}}
    )
    plan = expand(project)
    sample = plan.instances[0]
    pair = [instance for instance in plan.instances if instance == sample][:2]
    assert len(pair) == 2
    placements = tuple(
        Placement(instance, index * (instance.width + 3), 0, instance.width, instance.length, True)
        for index, instance in enumerate(pair)
    )
    sheet = Sheet("plywood", 0, 2440, 1220, placements)
    figures = _draw_small_part_reference(project, Solution("test", (sheet,), ()))
    text = "\n".join(item.get_text() for item in figures[0].texts)
    assert f"H {sample.width:g} / V {sample.length:g} mm (R)" in text
    assert "sheet 1 (plywood)" in text
    assert "x2" in text
    assert sample.part_name in text
    assert "not a cut order" in text


def test_long_setting_reference_paginate_without_clipping_or_losing_sheets() -> None:
    from matplotlib.backends.backend_agg import FigureCanvasAgg

    project = load_project(SAMPLE_CUTLIST)
    part = expand(project).instances[0]
    metrics = ManualCutMetrics(
        setting_batches=(
            ManualSettingBatch(
                "x",
                part.length,
                tuple(ManualSettingSheet(index, "plywood", (part,)) for index in range(1, 81)),
                slice_cuts=80,
            ),
        ),
    )
    pages = _draw_setting_batches(project, metrics)[1:]
    assert len(pages) > 1
    text = " ".join(" ".join(item.get_text() for page in pages for item in page.texts).split())
    assert "sheet 1 (plywood)" in text
    assert "sheet 80 (plywood)" in text
    for page in pages:
        canvas = FigureCanvasAgg(page)
        canvas.draw()
        for item in page.texts:
            bounds = item.get_window_extent(canvas.get_renderer())
            assert bounds.y0 >= 0
            assert bounds.x0 >= 0
            assert bounds.x1 <= page.bbox.x1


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
