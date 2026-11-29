"""The NiceGUI exports use the existing renderers and do not clobber races."""

from __future__ import annotations

import zipfile

import pytest

pytest.importorskip("tomlkit")

from cutnest.expand import expand
from cutnest.loader import load_project
from cutnest.nicegui.document import SaveConflictError
from cutnest.nicegui.export import export_result
from cutnest.nicegui.solve import RunResult

from .conftest import SAMPLE_CUTLIST, NaiveStrategy


@pytest.fixture
def result():
    project = load_project(SAMPLE_CUTLIST)
    solution = NaiveStrategy().solve(expand(project, test_fit=True), project.options)
    return RunResult(project, solution, None)


def test_exports_create_readable_files(tmp_path, result):
    pdf, csv, dxf = (tmp_path / "plan.pdf", tmp_path / "cuts.csv", tmp_path / "sheets.zip")
    export_result(result, pdf, "pdf", expected=None)
    export_result(result, csv, "csv", expected=None)
    export_result(result, dxf, "dxf", expected=None)
    assert pdf.read_bytes().startswith(b"%PDF")
    assert "part_name" in csv.read_text()
    with zipfile.ZipFile(dxf) as archive:
        assert len(archive.namelist()) == result.solution.sheets_used
        assert all(name.endswith(".dxf") for name in archive.namelist())


def test_export_preserves_a_changed_destination(tmp_path, result):
    path = tmp_path / "cuts.csv"
    path.write_text("external")
    with pytest.raises(SaveConflictError):
        export_result(result, path, "csv", expected=None)
    assert path.read_text() == "external"
