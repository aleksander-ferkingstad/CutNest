"""Exercise the preview through NiceGUI's in-process user simulation."""

from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest

pytest.importorskip("nicegui")
pytest.importorskip("tomlkit")
pytest.importorskip("webview")

from nicegui import ui
from nicegui.testing import user_simulation

from cutnest.expand import expand
from cutnest.gui.core import EngineUnavailable, project_from_raw
from cutnest.nicegui import app
from cutnest.nicegui.app import create_page
from cutnest.nicegui.document import ProjectDocument
from cutnest.nicegui.recovery import RecoveryStore
from cutnest.nicegui.solve import RunResult
from cutnest.params import OptimizeResult, Trial

from .conftest import REPO_ROOT, SAMPLE_CUTLIST, NaiveStrategy


def test_grid_edits_are_saved_and_invalid_drafts_are_retained(tmp_path):
    path = tmp_path / "project.toml"
    path.write_text(SAMPLE_CUTLIST.read_text())

    async def exercise():
        async with user_simulation(lambda: create_page(path, desktop=False)) as user:
            await user.open("/")
            user.find(marker="stock-grid").trigger(
                "cutnestCellChanged",
                {"data": {"_stock_id": "plywood-18mm"}, "colId": "length", "newValue": "2500"},
            )
            await user.should_see("Saved to")
            assert ProjectDocument.open(path).raw()["stock"]["plywood-18mm"]["length"] == 2500
            user.find(marker="stock-grid").trigger(
                "cutnestCellChanged",
                {"data": {"_stock_id": "plywood-18mm"}, "colId": "length", "newValue": "-1"},
            )
            await user.should_see("Unsaved:")
            assert ProjectDocument.open(path).raw()["stock"]["plywood-18mm"]["length"] == 2500

    asyncio.run(exercise())


def test_adding_part_keeps_grid_available_for_in_flight_edit(tmp_path):
    path = tmp_path / "project.toml"
    path.write_text(SAMPLE_CUTLIST.read_text())
    store = RecoveryStore(tmp_path / "recovery")
    assembly_id = next(iter(ProjectDocument.open(path).raw()["assembly"]))

    async def exercise():
        async with user_simulation(
            lambda: create_page(path, desktop=False, recovery=store)
        ) as user:
            await user.open("/")
            grid = user.find(marker="parts-grid").elements.pop()
            user.find("Add part").click()
            await user.should_see("Unsaved:")
            assert user.find(marker="parts-grid").elements.pop() is grid
            user.find(marker="parts-grid").trigger(
                "cutnestCellChanged",
                {
                    "data": {"_assembly_id": assembly_id, "_index": 0},
                    "colId": "name",
                    "newValue": "changed side",
                },
            )
            for _ in range(20):
                if "changed side" in store.list()[0].text:
                    break
                await asyncio.sleep(0.05)
            assert "changed side" in store.list()[0].text

    asyncio.run(exercise())


def test_duplicate_part_uses_selected_row_and_requires_selection(tmp_path):
    path = tmp_path / "project.toml"
    path.write_text(SAMPLE_CUTLIST.read_text())
    assembly_id = "60cm-cabinet"

    async def exercise():
        async with user_simulation(lambda: create_page(path, desktop=False)) as user:
            await user.open("/")
            button = user.find("Duplicate selected part")
            button.trigger("click", {"row": None})
            await user.should_see("Select a part row first.")
            button.trigger("click", {"row": {"_assembly_id": assembly_id, "_index": 0}})
            await user.should_see("Saved to")
            parts = ProjectDocument.open(path).raw()["assembly"][assembly_id]["parts"]
            assert parts[-1]["name"] == parts[0]["name"]
            assert "id" not in parts[-1]

    asyncio.run(exercise())


def test_toml_editor_does_not_overwrite_an_intervening_grid_edit(tmp_path):
    path = tmp_path / "project.toml"
    original = SAMPLE_CUTLIST.read_text()
    path.write_text(original)

    async def exercise():
        async with user_simulation(lambda: create_page(path, desktop=False)) as user:
            await user.open("/")
            user.find("Edit TOML").click()
            await user.should_see("Edit project TOML")
            textarea = user.find(marker="toml-source").elements.pop()
            assert isinstance(textarea, ui.textarea)
            textarea.set_value(original.replace("kitchen-cabinets", "edited-name"))
            user.find(marker="stock-grid").trigger(
                "cutnestCellChanged",
                {"data": {"_stock_id": "plywood-18mm"}, "colId": "length", "newValue": "2500"},
            )
            await user.should_see("Saved to")
            user.find(marker="apply-toml-source").click()
            await user.should_see("The project changed while this editor was open")
            saved = ProjectDocument.open(path).raw()
            assert saved["stock"]["plywood-18mm"]["length"] == 2500
            assert saved["project"]["name"] == "kitchen-cabinets"
            assert textarea.value is not None
            assert "edited-name" in textarea.value

    asyncio.run(exercise())


def test_toml_editor_does_not_apply_to_replaced_document_with_same_text(tmp_path):
    path = tmp_path / "project.toml"
    original = SAMPLE_CUTLIST.read_text()
    path.write_text(original)

    async def exercise():
        async with user_simulation(lambda: create_page(path, desktop=False)) as user:
            await user.open("/")
            user.find("Edit TOML").click()
            textarea = user.find(marker="toml-source").elements.pop()
            assert isinstance(textarea, ui.textarea)
            textarea.set_value(original.replace("kitchen-cabinets", "edited-name"))
            old_grid = user.find(marker="stock-grid").elements.pop()
            user.find(marker="reload-project").click()
            for _ in range(20):
                if user.find(marker="stock-grid").elements.pop() is not old_grid:
                    break
                await asyncio.sleep(0.01)
            assert user.find(marker="stock-grid").elements.pop() is not old_grid
            user.find(marker="apply-toml-source").click()
            await user.should_see("The project changed while this editor was open")
            assert path.read_text() == original
            assert textarea.value is not None
            assert "edited-name" in textarea.value

    asyncio.run(exercise())


def test_recover_draft_from_editor(monkeypatch, tmp_path):
    path = tmp_path / "project.toml"
    original = SAMPLE_CUTLIST.read_text()
    path.write_text(original)
    store = RecoveryStore(tmp_path / "recovery")
    document = ProjectDocument.open(path)
    document.set_value(("stock", "plywood-18mm", "length"), -1)
    lease = store.create()
    lease.write(document.text, str(path))
    record_id = lease.id
    lease.close()

    async def confirm(_message):
        return True

    monkeypatch.setattr(app, "_confirm", confirm)

    async def exercise():
        async with user_simulation(
            lambda: create_page(path, desktop=False, recovery=store)
        ) as user:
            await user.open("/")
            await user.should_see("Recovery drafts are available")
            user.find(marker="recover-draft").click()
            await user.should_see("Recovered drafts open as unsaved copies")
            user.find(marker=f"restore-{record_id}").click()
            await user.should_see("Recovered unsaved draft")
            assert path.read_text() == original
            assert store.list()[0].text == document.text

    asyncio.run(exercise())


def test_recovery_discard_requires_confirmation_and_preserves_live_drafts(monkeypatch, tmp_path):
    store = RecoveryStore(tmp_path / "recovery")
    lease = store.create()
    lease.write(SAMPLE_CUTLIST.read_text(), "unfinished")
    record_id = lease.id

    async def confirm(_message):
        return True

    monkeypatch.setattr(app, "_confirm", confirm)

    async def exercise():
        async with user_simulation(
            lambda: create_page(None, desktop=False, recovery=store)
        ) as user:
            await user.open("/")
            user.find(marker="recover-draft").click()
            user.find(marker=f"discard-{record_id}").click()
            await user.should_see("Could not discard draft")
            assert len(store.list()) == 1
            lease.close()
            user.find(marker=f"discard-{record_id}").click()
            await user.should_see("Recovery draft discarded.")
            assert store.list() == []

    asyncio.run(exercise())


def test_corrupt_draft_does_not_block_recovery_of_healthy_draft(monkeypatch, tmp_path):
    store = RecoveryStore(tmp_path / "recovery")
    corrupt = store.create()
    store.path(corrupt.id).write_text("{broken")
    corrupt.close()
    healthy = store.create()
    healthy.write(SAMPLE_CUTLIST.read_text(), "healthy project")
    healthy.close()

    async def confirm(_message):
        return True

    monkeypatch.setattr(app, "_confirm", confirm)

    async def exercise():
        async with user_simulation(
            lambda: create_page(None, desktop=False, recovery=store)
        ) as user:
            await user.open("/")
            user.find(marker="recover-draft").click()
            await user.should_see("Unreadable draft")
            user.find(marker=f"restore-{healthy.id}").click()
            await user.should_see("The current project has unsaved changes.")
            user.find(marker="discard-unsaved").click()
            await user.should_see("Recovered unsaved draft")
            assert store.path(corrupt.id).read_text() == "{broken"
            user.find(marker="recover-draft").click()
            user.find(marker=f"discard-{corrupt.id}").click()
            await user.should_see("Recovery draft discarded.")
            assert not store.path(corrupt.id).exists()
            assert store.list()[0].id == healthy.id

    asyncio.run(exercise())


def test_solve_results_become_stale_after_edit(monkeypatch):
    renders = []
    render_figures = app.render_figures

    def track_render(*args, **kwargs):
        renders.append(1)
        return render_figures(*args, **kwargs)

    def fake_solve(raw, settings, *, on_trial=None):
        project = project_from_raw(raw)
        solution = NaiveStrategy().solve(
            expand(project, test_fit=settings.test_fit), project.options
        )
        return RunResult(project, solution, None)

    monkeypatch.setattr(app, "run_project", fake_solve)
    monkeypatch.setattr(app, "render_figures", track_render)

    async def exercise():
        async with user_simulation(lambda: create_page(None, desktop=False)) as user:
            await user.open("/")
            user.find(marker="run-solver").click()
            await user.should_see("Sheet 1 of")
            assert len(renders) == 1
            export_button = user.find(marker="export-pdf").elements.pop()
            assert isinstance(export_button, ui.button) and export_button.enabled
            user.find(marker="parts-grid").trigger(
                "cutnestCellChanged",
                {
                    "data": {"_assembly_id": "cabinet", "_index": 0},
                    "colId": "length",
                    "newValue": "650",
                },
            )
            await user.should_see("Out of date")
            assert len(renders) == 1
            export_button = user.find(marker="export-pdf").elements.pop()
            assert isinstance(export_button, ui.button) and not export_button.enabled
            user.find(marker="run-solver").click()
            await user.should_not_see("Out of date")
            await user.should_see("Sheet 1 of")
            assert len(renders) == 2

    asyncio.run(exercise())


def test_parameter_search_requires_explicit_application(monkeypatch, tmp_path):
    path = tmp_path / "project.toml"
    path.write_text((REPO_ROOT / "tests" / "fixtures" / "param_sample.toml").read_text())

    def fake_solve(raw, settings, *, on_trial):
        project = project_from_raw(raw)
        solution = NaiveStrategy().solve(expand(project), project.options)
        nominal = Trial({"len": 605}, project, solution, 4, 0, 0, "sheets")
        best = Trial({"len": 590}, project, solution, 2, 0, 0, "sheets")
        on_trial(1, 4)
        return RunResult(project, solution, OptimizeResult(best, nominal, 4, 4))

    async def confirm(_message):
        return True

    monkeypatch.setattr(app, "run_project", fake_solve)
    monkeypatch.setattr(app, "_confirm", confirm)

    async def exercise():
        async with user_simulation(lambda: create_page(path, desktop=False)) as user:
            await user.open("/")
            user.find(marker="run-solver").click()
            await user.should_see("Search comparison")
            assert ProjectDocument.open(path).raw()["param"]["len"]["value"] == 605
            user.find(marker="apply-parameter-values").click()
            await user.should_see("Out of date")
            assert ProjectDocument.open(path).raw()["param"]["len"]["value"] == 590

    asyncio.run(exercise())


def test_optimization_failure_remains_visible_until_inputs_change(monkeypatch):
    def fail(_raw, _settings, *, on_trial):
        raise EngineUnavailable("engine missing")

    monkeypatch.setattr(app, "run_project", fail)

    async def exercise():
        async with user_simulation(lambda: create_page(None, desktop=False)) as user:
            await user.open("/")
            user.find(marker="run-solver").click()
            await user.should_see("Optimization failed: engine missing")
            progress = user.find(marker="solver-progress").elements.pop()
            assert isinstance(progress, ui.label)
            assert progress.text == "Optimization failed: engine missing"
            user.find(marker="parts-grid").trigger(
                "cutnestCellChanged",
                {
                    "data": {"_assembly_id": "cabinet", "_index": 0},
                    "colId": "length",
                    "newValue": "650",
                },
            )
            for _ in range(20):
                if not progress.text:
                    break
                await asyncio.sleep(0.05)
            assert not progress.text

    asyncio.run(exercise())


def test_unexpected_optimization_failure_is_visible_and_retryable(monkeypatch, caplog):
    attempts = 0

    def fail(_raw, _settings, *, on_trial):
        nonlocal attempts
        attempts += 1
        raise RuntimeError("worker failed")

    monkeypatch.setattr(app, "run_project", fail)

    async def exercise():
        async with user_simulation(lambda: create_page(None, desktop=False)) as user:
            await user.open("/")
            user.find(marker="run-solver").click()
            await user.should_see("Optimization failed: RuntimeError: worker failed")
            button = user.find(marker="run-solver").elements.pop()
            assert isinstance(button, ui.button) and button.enabled
            user.find(marker="run-solver").click()
            for _ in range(20):
                if attempts == 2:
                    break
                await asyncio.sleep(0.05)
            assert attempts == 2
            assert "Unexpected optimization failure" in caplog.text

    asyncio.run(exercise())


def test_parameter_grid_can_be_checked_before_running(tmp_path):
    path = tmp_path / "project.toml"
    path.write_text((REPO_ROOT / "tests" / "fixtures" / "param_sample.toml").read_text())

    async def exercise():
        async with user_simulation(lambda: create_page(path, desktop=False)) as user:
            await user.open("/")
            user.find(marker="check-grid").click()
            await user.should_see("5 parameter combinations")

    asyncio.run(exercise())


def test_results_show_unplaced_details_and_computed_metrics(monkeypatch):
    def fake_solve(raw, settings, *, on_trial):
        project = project_from_raw(raw)
        plan = expand(project)
        solution = NaiveStrategy().solve(plan, project.options)
        solution = replace(solution, unplaced=(plan.instances[0], plan.instances[0]))
        return RunResult(project, solution, None)

    monkeypatch.setattr(app, "run_project", fake_solve)

    async def exercise():
        async with user_simulation(lambda: create_page(None, desktop=False)) as user:
            await user.open("/")
            user.find(marker="run-solver").click()
            await user.should_see("Some parts were not placed")
            await user.should_see("Reusable scrap")
            await user.should_see("By stock")
            assert user.client is not None
            tables = [
                element
                for element in user.client.elements.values()
                if isinstance(element, ui.table)
            ]
            unplaced = next(
                table
                for table in tables
                if table._props.get("rows") and table._props["rows"][0].get("quantity") == 2
            )
            assert unplaced._props["rows"][0]["assembly"] == "cabinet"
            assert unplaced._props["rows"][0]["part"] == "side"

    asyncio.run(exercise())


def test_zero_placements_warns_about_possible_solver_failure(monkeypatch):
    def fake_solve(raw, settings, *, on_trial):
        project = project_from_raw(raw)
        plan = expand(project)
        solution = NaiveStrategy().solve(plan, project.options)
        return RunResult(project, replace(solution, sheets=(), unplaced=plan.instances), None)

    monkeypatch.setattr(app, "run_project", fake_solve)

    async def exercise():
        async with user_simulation(lambda: create_page(None, desktop=False)) as user:
            await user.open("/")
            user.find(marker="run-solver").click()
            await user.should_see("may indicate a solver failure")

    asyncio.run(exercise())


def test_rename_parameter_updates_references_from_editor(monkeypatch, tmp_path):
    path = tmp_path / "project.toml"
    path.write_text((REPO_ROOT / "tests" / "fixtures" / "param_sample.toml").read_text())

    async def selected(_grid):
        return {"_param_id": "len"}

    monkeypatch.setattr(ui.aggrid, "get_selected_row", selected)

    async def exercise():
        async with user_simulation(lambda: create_page(path, desktop=False)) as user:
            await user.open("/")
            user.find("Rename selected parameter").click()
            await user.should_see("Parameter references will be updated.")
            name = user.find(marker="rename-entry-id").elements.pop()
            assert isinstance(name, ui.input)
            name.set_value("depth")
            user.find(marker="confirm-rename-entry").click()
            await user.should_see("Saved to")
            raw = ProjectDocument.open(path).raw()
            assert raw["assembly"]["panel"]["parts"][0]["length"] == "param.depth"
            assert "depth" in raw["param"]

    asyncio.run(exercise())


def test_import_parts_requires_successful_current_preview(tmp_path):
    path = tmp_path / "project.toml"
    path.write_text(SAMPLE_CUTLIST.read_text())

    async def exercise():
        async with user_simulation(lambda: create_page(path, desktop=False)) as user:
            await user.open("/")
            before = path.read_text()
            user.find(marker="import-parts").click()
            text = user.find(marker="import-data").elements.pop()
            assert isinstance(text, ui.textarea)
            text.set_value("name,length,width,quantity\nshelf,100,200,2\n")
            user.find(marker="import-map").click()
            user.find(marker="import-preview").click()
            await user.should_see("1 parts ready to import")
            assert path.read_text() == before
            text.set_value("name,length,width,quantity\nshelf,110,200,2\n")
            user.find(marker="import-commit").click()
            await user.should_see("Preview the current data without errors before importing")
            assert path.read_text() == before
            user.find(marker="import-map").click()
            user.find(marker="import-preview").click()
            await user.should_see("1 parts ready to import")
            user.find(marker="import-commit").click()
            await user.should_see("Saved to")
            part = ProjectDocument.open(path).raw()["assembly"]["60cm-cabinet"]["parts"][-1]
            assert part["name"] == "shelf"
            assert part["quantity"] == 2

    asyncio.run(exercise())


def test_solver_settings_edit_auto_saves(tmp_path):
    path = tmp_path / "project.toml"
    path.write_text(SAMPLE_CUTLIST.read_text())

    async def exercise():
        async with user_simulation(lambda: create_page(path, desktop=False)) as user:
            await user.open("/")
            user.find(marker="solver-settings").click()
            kerf = user.find(marker="option-kerf").elements.pop()
            assert isinstance(kerf, ui.input)
            kerf.set_value("5")
            user.find(marker="apply-options").click()
            await user.should_see("Saved to")
            assert ProjectDocument.open(path).raw()["options"]["kerf"] == 5

    asyncio.run(exercise())


def test_solver_settings_use_source_units_without_writing_defaults(tmp_path):
    path = tmp_path / "project.toml"
    path.write_text(SAMPLE_CUTLIST.read_text().replace('units = "mm"', 'units = "inch"'))
    before = ProjectDocument.open(path).raw()["options"]

    async def exercise():
        async with user_simulation(lambda: create_page(path, desktop=False)) as user:
            await user.open("/")
            user.find(marker="solver-settings").click()
            kerf = user.find(marker="option-kerf").elements.pop()
            assert isinstance(kerf, ui.input)
            kerf.set_value("1/8")
            user.find(marker="apply-options").click()
            await user.should_see("Saved to")

    asyncio.run(exercise())
    document = ProjectDocument.open(path)
    assert document.validate().options.kerf == pytest.approx(3.175)
    assert document.raw()["options"] == {**before, "kerf": "1/8"}


def test_assembly_edits_preserve_parts_and_invalid_drafts(tmp_path):
    path = tmp_path / "project.toml"
    path.write_text(SAMPLE_CUTLIST.read_text())
    before = ProjectDocument.open(path).raw()["assembly"]["60cm-cabinet"]

    async def exercise():
        async with user_simulation(lambda: create_page(path, desktop=False)) as user:
            await user.open("/")
            user.find(marker="edit-assembly").click()
            quantity = user.find(marker="assembly-quantity").elements.pop()
            assert isinstance(quantity, ui.input)
            quantity.set_value("4")
            material = user.find(marker="assembly-material").elements.pop()
            assert isinstance(material, ui.input)
            material.set_value("plywood | hardboard")
            user.find(marker="assembly-prototype").click()
            user.find(marker="apply-assembly").click()
            await user.should_see("Saved to")
            saved = ProjectDocument.open(path).raw()["assembly"]["60cm-cabinet"]
            assert saved == {
                **before,
                "quantity": 4,
                "stock": "plywood | hardboard",
                "prototype": True,
            }
            user.find(marker="edit-assembly").click()
            quantity = user.find(marker="assembly-quantity").elements.pop()
            assert isinstance(quantity, ui.input)
            quantity.set_value("0")
            user.find(marker="apply-assembly").click()
            await user.should_see("Unsaved:")
            assert ProjectDocument.open(path).raw()["assembly"]["60cm-cabinet"] == saved

    asyncio.run(exercise())


def test_parameter_editor_adds_and_saves_a_parameter(tmp_path):
    path = tmp_path / "project.toml"
    path.write_text(SAMPLE_CUTLIST.read_text())

    async def exercise():
        async with user_simulation(lambda: create_page(path, desktop=False)) as user:
            await user.open("/")
            user.find(marker="add-param").click()
            name = user.find(marker="param-id").elements.pop()
            assert isinstance(name, ui.input)
            name.set_value("depth")
            user.find(marker="confirm-add-param").click()
            await user.should_see("Unsaved:")
            for field, value in (("value", "600"), ("min", "580"), ("max", "620")):
                user.find(marker="param-grid").trigger(
                    "cutnestCellChanged",
                    {"data": {"_param_id": "depth"}, "colId": field, "newValue": value},
                )
            await user.should_see("Saved to")
            assert ProjectDocument.open(path).raw()["param"]["depth"]["value"] == 600

    asyncio.run(exercise())


def test_banding_editor_assigns_a_band_to_part(tmp_path, monkeypatch):
    path = tmp_path / "project.toml"
    path.write_text(SAMPLE_CUTLIST.read_text())

    async def selected_part(_grid):
        return {"_assembly_id": "60cm-cabinet", "_index": 0}

    monkeypatch.setattr(ui.aggrid, "get_selected_row", selected_part)

    async def exercise():
        async with user_simulation(lambda: create_page(path, desktop=False)) as user:
            await user.open("/")
            user.find(marker="add-band").click()
            name = user.find(marker="band-id").elements.pop()
            assert isinstance(name, ui.input)
            name.set_value("oak")
            user.find(marker="confirm-add-band").click()
            await user.should_see("Unsaved:")
            await asyncio.sleep(0.1)
            user.find(marker="banding-grid").trigger(
                "cutnestCellChanged",
                {"data": {"_band_id": "oak"}, "colId": "thickness", "newValue": "2"},
            )
            await user.should_see("Saved to")
            user.find(marker="edit-part-banding").click()
            await user.should_see("Edge banding:")
            left = user.find(marker="band-edge-left").elements.pop()
            assert isinstance(left, ui.select)
            left.set_value("oak")
            user.find(marker="apply-part-banding").click()
            await user.should_see("Saved to")
            part = ProjectDocument.open(path).raw()["assembly"]["60cm-cabinet"]["parts"][0]
            assert part["banding"] == {"left": "oak"}

    asyncio.run(exercise())


def test_new_and_reload_preserve_or_discard_draft_only_with_confirmation(tmp_path):
    path = tmp_path / "project.toml"
    original = SAMPLE_CUTLIST.read_text()
    path.write_text(original)

    async def exercise():
        async with user_simulation(lambda: create_page(path, desktop=False)) as user:
            await user.open("/")
            user.find(marker="stock-grid").trigger(
                "cutnestCellChanged",
                {"data": {"_stock_id": "plywood-18mm"}, "colId": "length", "newValue": "-1"},
            )
            await user.should_see("Unsaved:")
            user.find(marker="reload-project").click()
            await user.should_see("The current project has unsaved changes.")
            user.find("Cancel").click()
            await asyncio.sleep(0.1)
            await user.should_see("Unsaved:")
            user.find(marker="reload-project").click()
            await user.should_see("The current project has unsaved changes.")
            user.find("Save / Resolve").click()
            await user.should_see("Could not save project:")
            assert path.read_text() == original
            user.find(marker="reload-project").click()
            await user.should_see("The current project has unsaved changes.")
            user.find(marker="discard-unsaved").click()
            await user.should_see("Opened")
            assert path.read_text() == original
            user.find(marker="new-project").click()
            await user.should_see("Unsaved project")
            await user.should_see("My project")
            assert path.read_text() == original

    asyncio.run(exercise())


def test_new_saves_conflicting_draft_only_after_overwrite_confirmation(tmp_path):
    path = tmp_path / "project.toml"
    original = SAMPLE_CUTLIST.read_text()
    path.write_text(original)

    async def exercise():
        async with user_simulation(lambda: create_page(path, desktop=False)) as user:
            await user.open("/")
            path.write_text(original + "\n# external edit\n")
            user.find(marker="stock-grid").trigger(
                "cutnestCellChanged",
                {"data": {"_stock_id": "plywood-18mm"}, "colId": "length", "newValue": "2500"},
            )
            await user.should_see("changed externally")
            user.find(marker="new-project").click()
            await user.should_see("The current project has unsaved changes.")
            user.find("Save / Resolve").click()
            await user.should_see("including any external changes?")
            user.find("Cancel").click()
            await asyncio.sleep(0.1)
            assert path.read_text().endswith("# external edit\n")
            await user.should_see("changed externally")
            user.find(marker="new-project").click()
            await user.should_see("The current project has unsaved changes.")
            user.find("Save / Resolve").click()
            await user.should_see("including any external changes?")
            user.find("Continue").click()
            await user.should_see("My project")
            assert ProjectDocument.open(path).raw()["stock"]["plywood-18mm"]["length"] == 2500

    asyncio.run(exercise())


def test_discard_rejects_changes_arriving_while_confirmation_is_open(tmp_path):
    path = tmp_path / "project.toml"
    path.write_text(SAMPLE_CUTLIST.read_text())
    store = RecoveryStore(tmp_path / "recovery")

    async def exercise():
        async with user_simulation(
            lambda: create_page(path, desktop=False, recovery=store)
        ) as user:
            await user.open("/")
            grid = user.find(marker="stock-grid")
            grid.trigger(
                "cutnestCellChanged",
                {"data": {"_stock_id": "plywood-18mm"}, "colId": "length", "newValue": "-1"},
            )
            await user.should_see("Unsaved:")
            user.find(marker="new-project").click()
            await user.should_see("The current project has unsaved changes.")
            grid.trigger(
                "cutnestCellChanged",
                {"data": {"_stock_id": "plywood-18mm"}, "colId": "width", "newValue": "1000"},
            )
            user.find(marker="discard-unsaved").click()
            await user.should_see("The draft changed. Review it before discarding.")
            draft = ProjectDocument.from_text(store.list()[0].text).raw()
            assert draft["stock"]["plywood-18mm"]["length"] == -1
            assert draft["stock"]["plywood-18mm"]["width"] == 1000

    asyncio.run(exercise())


def test_offcut_grid_creates_inventory_without_overwriting_stock(tmp_path):
    path = tmp_path / "project.toml"
    path.write_text(SAMPLE_CUTLIST.read_text())
    initial_stock = ProjectDocument.open(path).raw()["stock"]

    async def exercise():
        async with user_simulation(lambda: create_page(path, desktop=False)) as user:
            await user.open("/")
            user.find(marker="add-offcut").click()
            name = user.find(marker="inventory-id").elements.pop()
            assert isinstance(name, ui.input)
            name.set_value("scrap")
            user.find(marker="confirm-add-inventory").click()
            await user.should_see("Unsaved:")
            for field, value in (
                ("material", "plywood"),
                ("length", "500"),
                ("width", "400"),
                ("thickness", "18"),
            ):
                user.find(marker="offcut-grid").trigger(
                    "cutnestCellChanged",
                    {"data": {"_offcut_id": "scrap"}, "colId": field, "newValue": value},
                )
            await user.should_see("Saved to")
            saved = ProjectDocument.open(path)
            assert saved.raw()["stock"] == initial_stock
            assert saved.validate().stock["scrap"].is_offcut

    asyncio.run(exercise())


def test_assembly_can_be_added_as_an_incomplete_draft(tmp_path):
    path = tmp_path / "project.toml"
    original = SAMPLE_CUTLIST.read_text()
    path.write_text(original)

    async def exercise():
        async with user_simulation(lambda: create_page(path, desktop=False)) as user:
            await user.open("/")
            user.find(marker="add-assembly").click()
            name = user.find(marker="new-assembly-id").elements.pop()
            assert isinstance(name, ui.input)
            name.set_value("new")
            user.find(marker="apply-assembly-id").click()
            await user.should_see("Unsaved:")
            assert path.read_text() == original

    asyncio.run(exercise())


def test_oversize_dialog_saves_named_axes(tmp_path, monkeypatch):
    path = tmp_path / "project.toml"
    path.write_text(SAMPLE_CUTLIST.read_text())

    async def selected_part(_grid):
        return {"_assembly_id": "60cm-cabinet", "_index": 0}

    monkeypatch.setattr(ui.aggrid, "get_selected_row", selected_part)

    async def exercise():
        async with user_simulation(lambda: create_page(path, desktop=False)) as user:
            await user.open("/")
            user.find(marker="edit-oversize").click()
            await user.should_see(marker="oversize-mode")
            mode = user.find(marker="oversize-mode").elements.pop()
            length = user.find(marker="oversize-length").elements.pop()
            width = user.find(marker="oversize-width").elements.pop()
            assert isinstance(mode, ui.select)
            assert isinstance(length, ui.input)
            assert isinstance(width, ui.input)
            mode.set_value("axes")
            length.set_value("1")
            width.set_value("2")
            user.find(marker="apply-oversize").click()
            await user.should_see("Saved to")
            part = ProjectDocument.open(path).raw()["assembly"]["60cm-cabinet"]["parts"][0]
            assert part["oversize"] == {"length": 1.0, "width": 2.0}

    asyncio.run(exercise())


def test_project_name_and_unit_conversion_controls(tmp_path):
    path = tmp_path / "project.toml"
    path.write_text(SAMPLE_CUTLIST.read_text())
    old_length = ProjectDocument.open(path).validate().stock["plywood-18mm"].length

    async def exercise():
        async with user_simulation(lambda: create_page(path, desktop=False)) as user:
            await user.open("/")
            user.find(marker="edit-project").click()
            name = user.find(marker="project-name").elements.pop()
            assert isinstance(name, ui.input)
            name.set_value("Renamed")
            user.find(marker="apply-project-name").click()
            await user.should_see("Renamed")
            user.find(marker="convert-units").click()
            units = user.find(marker="project-units").elements.pop()
            assert isinstance(units, ui.select)
            units.set_value("inch")
            user.find(marker="apply-project-units").click()
            await user.should_see("Renamed · inch")
            saved = ProjectDocument.open(path)
            assert saved.validate().stock["plywood-18mm"].length == pytest.approx(old_length)

    asyncio.run(exercise())
