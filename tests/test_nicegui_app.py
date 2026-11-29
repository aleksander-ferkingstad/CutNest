"""Exercise the preview through NiceGUI's in-process user simulation."""

from __future__ import annotations

import asyncio

import pytest

pytest.importorskip("nicegui")
pytest.importorskip("tomlkit")
pytest.importorskip("webview")

from nicegui import ui
from nicegui.testing import user_simulation

from cutnest.expand import expand
from cutnest.gui.core import project_from_raw
from cutnest.nicegui import app
from cutnest.nicegui.app import create_page
from cutnest.nicegui.document import ProjectDocument
from cutnest.nicegui.solve import RunResult

from .conftest import SAMPLE_CUTLIST, NaiveStrategy


def test_grid_edits_are_saved_and_invalid_drafts_are_retained(tmp_path):
    path = tmp_path / "project.toml"
    path.write_text(SAMPLE_CUTLIST.read_text())

    async def exercise():
        async with user_simulation(lambda: create_page(path, desktop=False)) as user:
            await user.open("/")
            user.find(marker="stock-grid").trigger(
                "cellValueChanged",
                {"data": {"_stock_id": "plywood-18mm"}, "colId": "length", "newValue": "2500"},
            )
            await user.should_see("Saved to")
            assert ProjectDocument.open(path).raw()["stock"]["plywood-18mm"]["length"] == 2500
            user.find(marker="stock-grid").trigger(
                "cellValueChanged",
                {"data": {"_stock_id": "plywood-18mm"}, "colId": "length", "newValue": "-1"},
            )
            await user.should_see("Unsaved:")
            assert ProjectDocument.open(path).raw()["stock"]["plywood-18mm"]["length"] == 2500

    asyncio.run(exercise())


def test_solve_results_become_stale_after_edit(monkeypatch):
    def fake_solve(raw, settings):
        project = project_from_raw(raw)
        solution = NaiveStrategy().solve(
            expand(project, test_fit=settings.test_fit), project.options
        )
        return RunResult(project, solution, None)

    monkeypatch.setattr(app, "run_project", fake_solve)

    async def exercise():
        async with user_simulation(lambda: create_page(None, desktop=False)) as user:
            await user.open("/")
            user.find(marker="run-solver").click()
            await user.should_see("Sheet 1 of")
            export_button = user.find(marker="export-pdf").elements.pop()
            assert isinstance(export_button, ui.button) and export_button.enabled
            user.find(marker="parts-grid").trigger(
                "cellValueChanged",
                {
                    "data": {"_assembly_id": "cabinet", "_index": 0},
                    "colId": "length",
                    "newValue": "650",
                },
            )
            await user.should_see("Out of date")
            export_button = user.find(marker="export-pdf").elements.pop()
            assert isinstance(export_button, ui.button) and not export_button.enabled

    asyncio.run(exercise())
