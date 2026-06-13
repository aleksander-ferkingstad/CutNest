"""Smoke tests for the PDF renderer."""

from __future__ import annotations

from pathlib import Path

from cutnest.expand import expand
from cutnest.loader import load_project
from cutnest.pack.cuts import CutsStrategy
from cutnest.pack.waste import WasteStrategy
from cutnest.render.pdf import render_pdf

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
