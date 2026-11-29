"""Experimental NiceGUI desktop workspace."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
from collections import Counter
from dataclasses import replace
from pathlib import Path
from typing import Literal

import webview
from nicegui import app, run, ui
from nicegui.events import GenericEventArguments
from tomlkit.exceptions import TOMLKitError

from cutnest.gui.core import EngineUnavailable, coerce_dim
from cutnest.loader import ProjectError
from cutnest.model import Options
from cutnest.nicegui.bulk import FIELDS, ImportPreview, parse_table, preview_parts
from cutnest.nicegui.document import ProjectDocument, SaveConflictError
from cutnest.nicegui.export import ExportKind, export_result
from cutnest.nicegui.recovery import RecoveryBusyError, RecoveryStore
from cutnest.nicegui.solve import RunOptions, checked_grid_size, result_metrics, run_project
from cutnest.nicegui.workspace import (
    BANDING_FIELDS,
    PARAM_FIELDS,
    PART_FIELDS,
    STOCK_FIELDS,
    SavedResult,
    Workspace,
)
from cutnest.params import ParamError
from cutnest.render.pdf import render_figures
from cutnest.units import fmt_area, fmt_length, fmt_run_meters, from_mm

logger = logging.getLogger(__name__)


async def _confirm(message: str) -> bool:
    with ui.dialog() as dialog, ui.card():
        ui.label(message)
        with ui.row():
            ui.button("Cancel", on_click=lambda: dialog.submit(False))
            ui.button("Continue", on_click=lambda: dialog.submit(True))
    result = await dialog
    dialog.delete()
    return bool(result)


def create_page(
    initial_path: Path | None, *, desktop: bool, recovery: RecoveryStore | None = None
) -> None:
    """Create one independent editing session."""
    ui.add_head_html(
        """
        <script>
        (() => {
            let committing = false;
            function commitGridEdits(event) {
                if (committing) return;
                committing = true;
                try {
                    for (const cell of document.querySelectorAll(
                        '.nicegui-aggrid .ag-cell-inline-editing'
                    )) {
                        if (cell.contains(event.target)) continue;
                        const grid = cell.closest('.nicegui-aggrid');
                        getElement(Number(grid.id.slice(1))).run_grid_method('stopEditing');
                    }
                } finally {
                    committing = false;
                }
            }
            document.addEventListener('pointerdown', commitGridEdits, true);
            document.addEventListener('focusin', commitGridEdits, true);
        })();
        </script>
        """
    )
    workspace = Workspace(
        ProjectDocument.open(initial_path) if initial_path else None, recovery=recovery
    )
    ui.context.client.on_delete(workspace.release_recovery)
    if initial_path:
        workspace.status = f"Opened {workspace.document.path}"
    selected_assembly = next(iter(workspace.document.raw().get("assembly", {})), None)
    sheet_index = 0
    preview_result: SavedResult | None = None
    preview_index = -1
    preview_image = ""
    ui.page_title("CutNest — NiceGUI preview")

    with ui.header().classes("items-center justify-between"):
        ui.label("CutNest · NiceGUI preview").classes("text-h6")
        status = ui.label(workspace.status)

    def update_status() -> None:
        status.set_text(workspace.status)
        grid_info.set_text("")
        if not workspace.running:
            progress.set_text("")
        results.refresh()

    async def resolve_unsaved_changes() -> bool:
        document = workspace.document
        if not document.dirty:
            return True
        original = document.text
        with ui.dialog() as dialog, ui.card():
            ui.label("The current project has unsaved changes.")
            ui.label("Save or resolve them, discard the draft, or cancel.")
            with ui.row():
                ui.button("Cancel", on_click=lambda: dialog.submit("cancel"))
                ui.button("Discard", on_click=lambda: dialog.submit("discard")).mark(
                    "discard-unsaved"
                )
                ui.button("Save / Resolve", on_click=lambda: dialog.submit("save"))
        choice = await dialog
        dialog.delete()
        if choice == "cancel" or choice is None:
            return False
        if workspace.document is not document:
            ui.notify("The project changed. Try the action again.", type="warning")
            return False
        if choice == "discard":
            if document.text != original:
                ui.notify("The draft changed. Review it before discarding.", type="warning")
                return False
            return True
        if choice != "save":
            return False
        await save_project()
        return workspace.document is document and not document.dirty

    async def new_project() -> None:
        nonlocal selected_assembly
        if workspace.running:
            ui.notify("Wait for the current optimization to finish.", type="warning")
            return
        if not await resolve_unsaved_changes():
            return
        try:
            workspace.replace(Workspace().document)
        except OSError as error:
            ui.notify(
                f"Could not discard recovery draft: {error}", type="negative", multi_line=True
            )
            return
        selected_assembly = next(iter(workspace.document.raw().get("assembly", {})), None)
        update_status()
        editor.refresh()

    async def reload_project() -> None:
        nonlocal selected_assembly
        path = workspace.document.path
        if path is None:
            ui.notify("This project has no file to reload.", type="warning")
            return
        if workspace.running:
            ui.notify("Wait for the current optimization to finish.", type="warning")
            return
        if not await resolve_unsaved_changes():
            return
        try:
            document = ProjectDocument.open(path)
        except (OSError, UnicodeError, TOMLKitError, ProjectError) as error:
            ui.notify(f"Could not reload project: {error}", type="negative", multi_line=True)
            return
        try:
            workspace.replace(document)
        except OSError as error:
            ui.notify(
                f"Could not discard recovery draft: {error}", type="negative", multi_line=True
            )
            return
        selected_assembly = next(iter(document.raw().get("assembly", {})), None)
        update_status()
        editor.refresh()

    async def confirm_overwrite(path: Path) -> None:
        try:
            current = path.read_bytes() if path.exists() else None
        except OSError as error:
            ui.notify(f"Could not inspect {path}: {error}", type="negative", multi_line=True)
            return
        if not await _confirm(f"Overwrite {path}, including any external changes?"):
            return
        try:
            workspace.overwrite(path, current)
        except (ProjectError, OSError, SaveConflictError) as error:
            ui.notify(f"Could not save project: {error}", type="negative", multi_line=True)

    async def save_project() -> None:
        if workspace.document.path is None:
            await save_as()
            return
        try:
            workspace.save()
        except SaveConflictError:
            await confirm_overwrite(workspace.document.path)
        except (ProjectError, OSError) as error:
            ui.notify(f"Could not save project: {error}", type="negative", multi_line=True)
        update_status()

    async def open_project() -> None:
        if not desktop or app.native.main_window is None:
            ui.notify("The file picker requires the desktop window.", type="warning")
            return
        if workspace.running:
            ui.notify("Wait for the current optimization to finish.", type="warning")
            return
        if not await resolve_unsaved_changes():
            return
        files = await app.native.main_window.create_file_dialog(
            file_types=("TOML files (*.toml)", "All files (*.*)")
        )
        if not files:
            return
        try:
            document = ProjectDocument.open(Path(files[0]))
        except (OSError, UnicodeError, TOMLKitError, ProjectError) as error:
            ui.notify(f"Could not open project: {error}", type="negative", multi_line=True)
            return
        nonlocal selected_assembly
        try:
            workspace.replace(document)
        except OSError as error:
            ui.notify(
                f"Could not discard recovery draft: {error}", type="negative", multi_line=True
            )
            return
        selected_assembly = next(iter(document.raw().get("assembly", {})), None)
        update_status()
        editor.refresh()

    async def save_as() -> None:
        if not desktop or app.native.main_window is None:
            ui.notify("The file picker requires the desktop window.", type="warning")
            return
        files = await app.native.main_window.create_file_dialog(
            dialog_type=webview.FileDialog.SAVE,
            save_filename=workspace.document.path.name
            if workspace.document.path
            else "cutlist.toml",
            file_types=("TOML files (*.toml)",),
        )
        if not files:
            return
        path = Path(files[0])
        try:
            workspace.save_as(path)
        except SaveConflictError:
            await confirm_overwrite(path)
        except (ProjectError, OSError) as error:
            ui.notify(f"Could not save project: {error}", type="negative", multi_line=True)
        update_status()

    def recover_draft() -> None:
        if recovery is None:
            ui.notify("Draft recovery is not available.", type="warning")
            return
        store = recovery
        try:
            records, problems = store.inspect()
        except (OSError, ValueError) as error:
            ui.notify(f"Could not list recovery drafts: {error}", type="negative", multi_line=True)
            return
        if not records and not problems:
            ui.notify("No recovery drafts were found.", type="info")
            return
        with ui.dialog() as dialog, ui.card().classes("w-full max-w-3xl"):
            ui.label("Recover draft").classes("text-h6")
            ui.label("Recovered drafts open as unsaved copies and never overwrite their source.")

            def discard_button(record_id: str, name: str) -> None:
                async def discard() -> None:
                    if not await _confirm(f"Permanently discard the recovery draft from {name}?"):
                        return
                    try:
                        lease = store.claim(record_id)
                        try:
                            lease.clear()
                        finally:
                            lease.close()
                    except (OSError, ValueError, RecoveryBusyError) as error:
                        ui.notify(
                            f"Could not discard draft: {error}",
                            type="negative",
                            multi_line=True,
                        )
                        return
                    ui.notify("Recovery draft discarded.", type="info")
                    dialog.delete()

                ui.button("Discard", on_click=discard).mark(f"discard-{record_id}")

            for record in records:
                source = record.source or "Untitled project"
                with ui.row().classes("items-center"):
                    ui.label(f"{source} — {record.updated}")

                    async def restore(record_id: str = record.id, name: str = source) -> None:
                        nonlocal selected_assembly
                        if workspace.running:
                            ui.notify("Wait for optimization to finish.", type="warning")
                            return
                        if not await _confirm(f"Restore the draft from {name} as an unsaved copy?"):
                            return
                        if not await resolve_unsaved_changes():
                            return
                        try:
                            workspace.restore_recovery(record_id)
                        except (OSError, ValueError, TOMLKitError, RecoveryBusyError) as error:
                            ui.notify(
                                f"Could not restore draft: {error}",
                                type="negative",
                                multi_line=True,
                            )
                            return
                        selected_assembly = next(
                            iter(workspace.document.raw().get("assembly", {})), None
                        )
                        dialog.delete()
                        update_status()
                        editor.refresh()

                    ui.button("Restore", on_click=restore).mark(f"restore-{record.id}")

                    discard_button(record.id, source)
            for problem in problems:
                with ui.row().classes("items-center"):
                    ui.label(f"Unreadable draft {problem.path}: {problem.error}").classes(
                        "text-negative"
                    )
                    if problem.id is not None:
                        discard_button(problem.id, str(problem.path))
                    else:
                        ui.label("Inspect this file manually; its name is not a recovery ID.")
            ui.button("Close", on_click=dialog.delete)
        dialog.open()

    def edit_source() -> None:
        original_document = workspace.document
        original = original_document.text
        with ui.dialog() as dialog, ui.card().classes("w-full max-w-5xl"):
            ui.label("Edit project TOML").classes("text-h6")
            ui.label(
                "Changing units here does not convert measurements. "
                "Invalid changes are not applied."
            )
            source = ui.textarea(value=original).classes("w-full").mark("toml-source")
            source.props("rows=24")

            def apply_source() -> None:
                if (
                    workspace.document is not original_document
                    or workspace.document.text != original
                ):
                    ui.notify(
                        "The project changed while this editor was open. "
                        "Copy your edits, then reopen the TOML editor.",
                        type="negative",
                        multi_line=True,
                    )
                    return
                try:
                    workspace.replace_text(source.value or "")
                except (TOMLKitError, ProjectError) as error:
                    ui.notify(f"Cannot apply project: {error}", type="negative", multi_line=True)
                    return
                dialog.close()
                dialog.delete()
                update_status()
                editor.refresh()

            with ui.row():
                ui.button("Cancel", on_click=dialog.delete)
                ui.button("Apply", on_click=apply_source).mark("apply-toml-source")
        dialog.open()

    def edit_project() -> None:
        raw = workspace.document.raw()["project"]
        with ui.dialog() as dialog, ui.card():
            ui.label("Project name").classes("text-h6")
            name = ui.input("Name", value=raw["name"]).mark("project-name")

            def apply_name() -> None:
                workspace.edit_cell(("project", "name"), name.value or "")
                dialog.close()
                dialog.delete()
                update_status()
                editor.refresh()

            with ui.row():
                ui.button("Cancel", on_click=dialog.delete)
                ui.button("Apply", on_click=apply_name).mark("apply-project-name")
        dialog.open()

    def convert_units() -> None:
        current = workspace.document.raw()["project"].get("units", "mm")
        with ui.dialog() as dialog, ui.card():
            ui.label("Convert project units").classes("text-h6")
            ui.label("All measurements are converted; parameter references are retained.")
            units = ui.select(
                {"mm": "Millimetres", "inch": "Inches"}, value=current, label="Units"
            ).mark("project-units")

            def apply_units() -> None:
                try:
                    if units.value not in ("mm", "inch"):
                        raise ValueError("Choose millimetres or inches.")
                    workspace.change_units(units.value)
                except (ProjectError, ValueError, ZeroDivisionError, TypeError) as error:
                    ui.notify(f"Cannot convert units: {error}", type="negative", multi_line=True)
                    return
                dialog.close()
                dialog.delete()
                update_status()
                editor.refresh()

            with ui.row():
                ui.button("Cancel", on_click=dialog.delete)
                ui.button("Convert", on_click=apply_units).mark("apply-project-units")
        dialog.open()

    def edit_options() -> None:
        raw = workspace.document.raw()
        stored = raw.get("options", {})
        units = raw["project"].get("units", "mm")
        defaults = Options()
        fields = (
            ("cut_method", "Cut method", {"guillotine": "Guillotine", "free": "Free"}),
            ("objective", "Objective", {"sheets": "Fewest sheets", "cost": "Lowest cost"}),
            ("cut_stages", "Guillotine stages", {2: "2", 3: "3"}),
            (
                "first_cut",
                "First cut",
                {"any": "Any", "horizontal": "Horizontal", "vertical": "Vertical"},
            ),
        )
        dimensions = (
            ("kerf", "Kerf"),
            ("part_spacing", "Part spacing"),
            ("trim_edge", "Edge trim"),
            ("min_reusable_side", "Minimum reusable offcut side"),
            ("max_reusable_side", "Maximum reusable offcut side (optional)"),
        )

        def initial(field: str) -> object:
            if field in stored:
                return stored[field]
            if field == "min_reusable_side" and "min_offcut_to_track" in stored:
                return stored["min_offcut_to_track"]
            default = getattr(defaults, field)
            if field in {name for name, _ in dimensions} and default is not None:
                return from_mm(default, units)
            return default

        with ui.dialog() as dialog, ui.card().classes("w-full max-w-3xl"):
            ui.label("Solver settings").classes("text-h6")
            ui.label(
                "Stages and first cut apply only to guillotine cutting. "
                "Cost optimization requires priced stock. The solver caps its time budget "
                "at 10 seconds per solve."
            )
            controls: dict[str, ui.select | ui.checkbox | ui.input] = {}
            for field, label, choices in fields:
                controls[field] = ui.select(choices, label=label, value=initial(field)).classes(
                    "w-full"
                )
            switches = [
                ("allow_rotation", "Allow rotation"),
                ("respect_grain", "Respect grain"),
            ]
            if "prefer_fewer_cuts" in Options.model_fields:
                switches.append(("prefer_fewer_cuts", "Prefer repeatable settings"))
            for field, label in switches:
                controls[field] = ui.checkbox(label, value=bool(initial(field)))
            for field, label in dimensions:
                value = initial(field)
                controls[field] = (
                    ui.input(f"{label} ({units})", value="" if value is None else str(value))
                    .classes("w-full")
                    .mark(f"option-{field}")
                )
            controls["deep_budget"] = ui.input(
                "Solver time budget (seconds; 0 uses default)",
                value=str(initial("deep_budget")),
            ).classes("w-full")
            original = {field: control.value for field, control in controls.items()}

            def apply_options() -> None:
                changes = {}
                for field, control in controls.items():
                    if control.value == original[field]:
                        continue
                    value = control.value
                    if field in {name for name, _ in dimensions} | {"deep_budget"}:
                        value = "" if value is None else coerce_dim(value)
                    changes[field] = value
                workspace.edit_options(changes)
                dialog.close()
                dialog.delete()
                update_status()

            with ui.row():
                ui.button("Cancel", on_click=dialog.delete)
                ui.button("Apply", on_click=apply_options).mark("apply-options")
        dialog.open()

    with ui.row().classes("w-full items-center"):
        ui.button("New", on_click=new_project, icon="note_add").mark("new-project")
        ui.button("Open project", on_click=open_project, icon="folder_open")
        ui.button("Save", on_click=save_project, icon="save").mark("save-project")
        ui.button("Save as", on_click=save_as, icon="save")
        ui.button("Reload", on_click=reload_project, icon="refresh").props("outline").mark(
            "reload-project"
        )
        if recovery is not None:
            ui.button("Recover draft", on_click=recover_draft).props("outline").mark(
                "recover-draft"
            )
    with ui.row().classes("w-full items-center"):
        ui.label("Project settings").classes("text-weight-medium")
        ui.button("Project name", on_click=edit_project).props("flat").mark("edit-project")
        ui.button("Convert units", on_click=convert_units).props("flat").mark("convert-units")
        ui.button("Edit TOML", on_click=edit_source, icon="code").props("flat")
        ui.button("Solver settings", on_click=edit_options, icon="tune").props("flat").mark(
            "solver-settings"
        )
    if recovery is not None:
        ui.label(
            "Committed unsaved edits are kept for recovery when possible. "
            "Press Enter to commit a grid edit before another action or closing; "
            "uncommitted edits can be lost."
        ).classes("text-warning")
        try:
            records, problems = recovery.inspect()
            if records or problems:
                ui.label("Recovery drafts are available; use Recover draft to inspect them.")
        except (OSError, ValueError) as error:
            ui.notify(
                f"Could not inspect recovery drafts: {error}", type="negative", multi_line=True
            )
    else:
        ui.label(
            "Press Enter to commit a grid edit before another action. "
            "Closing the window discards any unsaved draft."
        ).classes("text-warning")

    def changed(event: GenericEventArguments, *, section: str) -> None:
        data = event.args["data"]
        field = event.args["colId"]
        allowed = {
            "stock": STOCK_FIELDS,
            "offcut": STOCK_FIELDS - {"cost"},
            "part": PART_FIELDS,
            "param": PARAM_FIELDS,
            "banding": BANDING_FIELDS,
        }[section]
        if field not in allowed:
            return
        if section == "stock":
            path = ("stock", data["_stock_id"], field)
        elif section == "offcut":
            path = ("offcut", data["_offcut_id"], field)
        elif section == "param":
            path = ("param", data["_param_id"], field)
        elif section == "banding":
            path = ("banding", data["_band_id"], field)
        else:
            path = ("assembly", data["_assembly_id"], "parts", data["_index"], field)
        workspace.edit_cell(path, event.args["newValue"])
        update_status()

    def bind_grid_edits(grid: ui.aggrid, section: str) -> None:
        # AG Grid's public cellValueChanged listener is asynchronous. Send the edit
        # from its synchronous value setter before a following action can refresh the grid.
        for column in grid.options["columnDefs"]:
            if column.get("editable"):
                column[":valueSetter"] = f"""(params) => {{
                    const field = params.colDef.field;
                    if (params.data[field] === params.newValue) return false;
                    params.data[field] = params.newValue;
                    getElement({grid.id}).$emit('cutnestCellChanged', {{
                        data: params.data, colId: field, newValue: params.newValue
                    }});
                    return true;
                }}"""
        grid.on(
            "cutnestCellChanged",
            lambda event: changed(event, section=section),
            ["data", "colId", "newValue"],
        )

    def selected_row_handler(grid: ui.aggrid) -> str:
        return f"() => emit({{row: getElement({grid.id}).api.getSelectedRows()[0] ?? null}})"

    @ui.refreshable
    def editor() -> None:
        nonlocal selected_assembly
        raw = workspace.document.raw()
        units = raw["project"].get("units", "mm")

        async def rename_entry(
            section: Literal["stock", "offcut", "param", "banding"], grid: ui.aggrid
        ) -> None:
            row = await grid.get_selected_row()
            if not row:
                ui.notify(f"Select a {section} row first.", type="warning")
                return
            old = row[f"_{'band' if section == 'banding' else section}_id"]
            with ui.dialog() as dialog, ui.card():
                ui.label(f"Rename {section}").classes("text-h6")
                name = ui.input("New ID", value=old).mark("rename-entry-id")
                if section == "param":
                    ui.label("Parameter references will be updated.")
                elif section == "banding":
                    ui.label("Part edge assignments will be updated.")
                elif section in ("stock", "offcut"):
                    ui.label("The material name and part material choices will not change.")

                def apply() -> None:
                    try:
                        workspace.rename_entry(section, old, name.value or "")
                    except ValueError as error:
                        ui.notify(str(error), type="negative")
                        return
                    dialog.delete()
                    update_status()
                    editor.refresh()

                with ui.row():
                    ui.button("Cancel", on_click=dialog.delete)
                    ui.button("Rename", on_click=apply).mark("confirm-rename-entry")
            dialog.open()

        ui.label(f"{raw['project']['name']} · {units}").classes("text-h6")
        ui.label("Edits to a saved project are validated and saved automatically.")
        with ui.row().classes("items-center"):
            ui.label("Jump to:")
            for label, anchor in (
                ("Stock", "project-stock"),
                ("Offcuts", "project-offcuts"),
                ("Parameters", "project-parameters"),
                ("Banding", "project-banding"),
                ("Parts", "project-parts"),
            ):
                ui.link(label, f"#{anchor}")
        ui.link_target("project-stock")
        ui.label("Stock").classes("text-h6")
        stocks = [{"_stock_id": name, **row} for name, row in raw.get("stock", {}).items()]
        stock_grid = (
            ui.aggrid(
                {
                    "columnDefs": [
                        {"field": "_stock_id", "headerName": "ID"},
                        {"field": "material", "editable": True},
                        {
                            "field": "length",
                            "headerName": f"Length ({units})",
                            "editable": True,
                            "cellDataType": False,
                        },
                        {
                            "field": "width",
                            "headerName": f"Width ({units})",
                            "editable": True,
                            "cellDataType": False,
                        },
                        {
                            "field": "thickness",
                            "headerName": f"Thickness ({units})",
                            "editable": True,
                            "cellDataType": False,
                        },
                        {"field": "quantity", "editable": True},
                        {"field": "grain", "editable": True},
                        {"field": "cost", "headerName": "Cost/sheet", "editable": True},
                    ],
                    "rowData": stocks,
                    "rowSelection": {"mode": "singleRow"},
                    "stopEditingWhenCellsLoseFocus": True,
                }
            )
            .classes("w-full h-64")
            .mark("stock-grid")
        )
        bind_grid_edits(stock_grid, "stock")

        def add_stock(event: GenericEventArguments) -> None:
            row = event.args["row"]
            if not row:
                ui.notify("Select a stock row first.", type="warning")
                return
            workspace.add_stock(row["_stock_id"])
            update_status()
            editor.refresh()

        async def delete_stock() -> None:
            row = await stock_grid.get_selected_row()
            if not row:
                ui.notify("Select a stock row first.", type="warning")
                return
            if await _confirm(f"Delete stock {row['_stock_id']}?"):
                workspace.delete_stock(row["_stock_id"])
                update_status()
                editor.refresh()

        def create_inventory(section: str) -> None:
            with ui.dialog() as dialog, ui.card():
                label = "stock" if section == "stock" else "offcut"
                ui.label(f"Add {label}").classes("text-h6")
                name = ui.input("Inventory ID").mark("inventory-id")

                def add() -> None:
                    try:
                        if section == "stock":
                            workspace.create_inventory("stock", name.value or "")
                        else:
                            workspace.create_inventory("offcut", name.value or "")
                    except ValueError as error:
                        ui.notify(str(error), type="negative")
                        return
                    dialog.close()
                    dialog.delete()
                    update_status()
                    editor.refresh()

                with ui.row():
                    ui.button("Cancel", on_click=dialog.delete)
                    ui.button("Add", on_click=add).mark("confirm-add-inventory")
            dialog.open()

        with ui.row():
            ui.button("Add stock", on_click=lambda: create_inventory("stock")).mark("add-stock")
            ui.button("Duplicate stock").on(
                "click", add_stock, ["row"], js_handler=selected_row_handler(stock_grid)
            )
            ui.button("Rename selected stock", on_click=lambda: rename_entry("stock", stock_grid))
            ui.button("Delete selected stock", on_click=delete_stock)

        ui.link_target("project-offcuts")
        ui.label("Reclaimed offcuts").classes("text-h6")
        ui.label("Offcuts are limited, free inventory; an entered cost does not affect solving.")
        offcuts = [{"_offcut_id": name, **row} for name, row in raw.get("offcut", {}).items()]
        offcut_grid = (
            ui.aggrid(
                {
                    "columnDefs": [
                        {"field": "_offcut_id", "headerName": "ID"},
                        {"field": "material", "editable": True},
                        *[
                            {
                                "field": field,
                                "headerName": f"{label} ({units})",
                                "editable": True,
                                "cellDataType": False,
                            }
                            for field, label in (
                                ("length", "Length"),
                                ("width", "Width"),
                                ("thickness", "Thickness"),
                            )
                        ],
                        {
                            "field": "quantity",
                            "headerName": "Quantity (default 1)",
                            "editable": True,
                        },
                        {"field": "grain", "editable": True},
                    ],
                    "rowData": offcuts,
                    "rowSelection": {"mode": "singleRow"},
                    "stopEditingWhenCellsLoseFocus": True,
                }
            )
            .classes("w-full h-48")
            .mark("offcut-grid")
        )
        bind_grid_edits(offcut_grid, "offcut")

        def duplicate_offcut(event: GenericEventArguments) -> None:
            row = event.args["row"]
            if not row:
                ui.notify("Select an offcut row first.", type="warning")
                return
            workspace.duplicate_offcut(row["_offcut_id"])
            update_status()
            editor.refresh()

        async def delete_offcut() -> None:
            row = await offcut_grid.get_selected_row()
            if not row:
                ui.notify("Select an offcut row first.", type="warning")
                return
            if await _confirm(f"Delete offcut {row['_offcut_id']}?"):
                workspace.delete_offcut(row["_offcut_id"])
                update_status()
                editor.refresh()

        with ui.row():
            ui.button("Add offcut", on_click=lambda: create_inventory("offcut")).mark("add-offcut")
            ui.button("Duplicate selected offcut").on(
                "click", duplicate_offcut, ["row"], js_handler=selected_row_handler(offcut_grid)
            )
            ui.button(
                "Rename selected offcut", on_click=lambda: rename_entry("offcut", offcut_grid)
            )
            ui.button("Delete selected offcut", on_click=delete_offcut)

        ui.link_target("project-parameters")
        ui.label("Parameters").classes("text-h6")
        ui.label("Use param.<ID> in a part dimension. Leave step blank for the default of 5 mm.")
        params = [{"_param_id": name, **row} for name, row in raw.get("param", {}).items()]
        param_grid = (
            ui.aggrid(
                {
                    "columnDefs": [
                        {"field": "_param_id", "headerName": "ID"},
                        *[
                            {
                                "field": field,
                                "headerName": f"{label} ({units})",
                                "editable": True,
                                "cellDataType": False,
                            }
                            for field, label in (
                                ("value", "Nominal"),
                                ("min", "Minimum"),
                                ("max", "Maximum"),
                                ("step", "Step (optional)"),
                            )
                        ],
                    ],
                    "rowData": params,
                    "rowSelection": {"mode": "singleRow"},
                    "stopEditingWhenCellsLoseFocus": True,
                }
            )
            .classes("w-full h-48")
            .mark("param-grid")
        )
        bind_grid_edits(param_grid, "param")

        def add_param() -> None:
            with ui.dialog() as dialog, ui.card():
                ui.label("Add parameter").classes("text-h6")
                name = ui.input("Parameter ID").mark("param-id")

                def add() -> None:
                    try:
                        workspace.add_param(name.value or "")
                    except ValueError as error:
                        ui.notify(str(error), type="negative")
                        return
                    dialog.close()
                    dialog.delete()
                    update_status()
                    editor.refresh()

                with ui.row():
                    ui.button("Cancel", on_click=dialog.delete)
                    ui.button("Add", on_click=add).mark("confirm-add-param")
            dialog.open()

        async def delete_param() -> None:
            row = await param_grid.get_selected_row()
            if not row:
                ui.notify("Select a parameter row first.", type="warning")
                return
            param_id = row["_param_id"]
            if await _confirm(
                f"Delete parameter {param_id}? Parts that reference it will become invalid."
            ):
                workspace.delete_param(param_id)
                update_status()
                editor.refresh()

        with ui.row():
            ui.button("Add parameter", on_click=add_param).mark("add-param")
            ui.button(
                "Rename selected parameter", on_click=lambda: rename_entry("param", param_grid)
            )
            ui.button("Delete selected parameter", on_click=delete_param)

        ui.link_target("project-banding")
        ui.label("Edge banding").classes("text-h6")
        ui.label("Thickness reduces the cut size on each banded edge; cost is per linear meter.")
        bands = [{"_band_id": name, **row} for name, row in raw.get("banding", {}).items()]
        band_grid = (
            ui.aggrid(
                {
                    "columnDefs": [
                        {"field": "_band_id", "headerName": "ID"},
                        {"field": "name", "headerName": "Name (optional)", "editable": True},
                        {
                            "field": "thickness",
                            "headerName": f"Thickness ({units})",
                            "editable": True,
                            "cellDataType": False,
                        },
                        {"field": "cost", "headerName": "Cost/m (optional)", "editable": True},
                    ],
                    "rowData": bands,
                    "rowSelection": {"mode": "singleRow"},
                    "stopEditingWhenCellsLoseFocus": True,
                }
            )
            .classes("w-full h-48")
            .mark("banding-grid")
        )
        bind_grid_edits(band_grid, "banding")

        def add_band() -> None:
            with ui.dialog() as dialog, ui.card():
                ui.label("Add banding").classes("text-h6")
                name = ui.input("Banding ID").mark("band-id")

                def add() -> None:
                    try:
                        workspace.add_banding(name.value or "")
                    except ValueError as error:
                        ui.notify(str(error), type="negative")
                        return
                    dialog.close()
                    dialog.delete()
                    update_status()
                    editor.refresh()

                with ui.row():
                    ui.button("Cancel", on_click=dialog.delete)
                    ui.button("Add", on_click=add).mark("confirm-add-band")
            dialog.open()

        async def delete_band() -> None:
            row = await band_grid.get_selected_row()
            if not row:
                ui.notify("Select a banding row first.", type="warning")
                return
            band_id = row["_band_id"]
            if await _confirm(f"Delete banding {band_id}? Referencing parts will become invalid."):
                workspace.delete_banding(band_id)
                update_status()
                editor.refresh()

        with ui.row():
            ui.button("Add banding", on_click=add_band).mark("add-band")
            ui.button(
                "Rename selected banding", on_click=lambda: rename_entry("banding", band_grid)
            )
            ui.button("Delete selected banding", on_click=delete_band)

        assemblies = raw.get("assembly", {})
        ui.link_target("project-parts")
        ui.label("Assemblies and parts").classes("text-h6")

        def assembly_id_dialog(action: str) -> None:
            current_id = selected_assembly
            with ui.dialog() as dialog, ui.card():
                ui.label(f"{action.title()} assembly").classes("text-h6")
                name = ui.input("Assembly ID", value=current_id if action == "rename" else "").mark(
                    "new-assembly-id"
                )

                def apply() -> None:
                    nonlocal selected_assembly
                    new_id = (name.value or "").strip()
                    try:
                        if action == "add":
                            workspace.add_assembly(new_id)
                            selected_assembly = new_id
                        elif action == "duplicate":
                            assert current_id is not None
                            workspace.duplicate_assembly(current_id, new_id)
                            selected_assembly = new_id
                        else:
                            assert current_id is not None
                            selected_assembly = workspace.rename_assembly(current_id, new_id)
                    except ValueError as error:
                        ui.notify(str(error), type="negative")
                        return
                    dialog.close()
                    dialog.delete()
                    update_status()
                    editor.refresh()

                with ui.row():
                    ui.button("Cancel", on_click=dialog.delete)
                    ui.button("Apply", on_click=apply).mark("apply-assembly-id")
            dialog.open()

        ui.button("Add assembly", on_click=lambda: assembly_id_dialog("add")).mark("add-assembly")
        if not assemblies:
            ui.label("No assemblies in this project.")
            return
        if selected_assembly not in assemblies:
            selected_assembly = next(iter(assemblies))

        def choose_assembly(event) -> None:
            nonlocal selected_assembly
            selected_assembly = event.value
            editor.refresh()

        ui.select(
            list(assemblies),
            value=selected_assembly,
            label="Assembly",
            on_change=choose_assembly,
        ).classes("min-w-48")

        def edit_assembly() -> None:
            assert selected_assembly is not None
            assembly_id = selected_assembly
            assembly = assemblies[assembly_id]
            with ui.dialog() as dialog, ui.card().classes("w-full max-w-xl"):
                ui.label(f"Edit assembly: {assembly_id}").classes("text-h6")
                ui.label(
                    "Separate compatible material names with |. Part quantities are per assembly."
                )
                material = (
                    ui.input("Default material (optional)", value=assembly.get("stock", ""))
                    .classes("w-full")
                    .mark("assembly-material")
                )
                quantity = ui.input("Assembly quantity", value=str(assembly.get("quantity", 1)))
                quantity.mark("assembly-quantity")
                prototype_flag = ui.checkbox(
                    "Mark as prototype", value=assembly.get("prototype", False)
                ).mark("assembly-prototype")
                initial = (material.value, quantity.value, prototype_flag.value)

                def apply_assembly() -> None:
                    changes = {}
                    if material.value != initial[0]:
                        changes["stock"] = (material.value or "").strip()
                    if quantity.value != initial[1]:
                        try:
                            changes["quantity"] = int((quantity.value or "").strip())
                        except ValueError:
                            changes["quantity"] = (quantity.value or "").strip()
                    if prototype_flag.value != initial[2]:
                        changes["prototype"] = prototype_flag.value
                    workspace.edit_assembly(assembly_id, changes)
                    dialog.close()
                    dialog.delete()
                    update_status()
                    editor.refresh()

                with ui.row():
                    ui.button("Cancel", on_click=dialog.delete)
                    ui.button("Apply", on_click=apply_assembly).mark("apply-assembly")
            dialog.open()

        async def delete_assembly() -> None:
            nonlocal selected_assembly
            assert selected_assembly is not None
            assembly_id = selected_assembly
            if await _confirm(f"Delete assembly {assembly_id} and all its parts?"):
                workspace.delete_assembly(assembly_id)
                selected_assembly = None
                update_status()
                editor.refresh()

        with ui.row():
            ui.button("Edit assembly", on_click=edit_assembly).mark("edit-assembly")
            ui.button("Rename assembly", on_click=lambda: assembly_id_dialog("rename"))
            ui.button("Duplicate assembly", on_click=lambda: assembly_id_dialog("duplicate"))
            ui.button("Delete assembly", on_click=delete_assembly)
        ui.label("Part quantities are per assembly.")
        parts = [
            {"_assembly_id": selected_assembly, "_index": index, **part}
            for index, part in enumerate(assemblies[selected_assembly].get("parts", []))
        ]
        part_grid = (
            ui.aggrid(
                {
                    "columnDefs": [
                        {"field": "id", "headerName": "ID (optional)", "editable": True},
                        {"field": "name", "editable": True},
                        {
                            "field": "length",
                            "headerName": f"Length ({units})",
                            "editable": True,
                            "cellDataType": False,
                        },
                        {
                            "field": "width",
                            "headerName": f"Width ({units})",
                            "editable": True,
                            "cellDataType": False,
                        },
                        {"field": "quantity", "editable": True},
                        {"field": "stock", "headerName": "Material override", "editable": True},
                        {"field": "grain", "editable": True},
                    ],
                    "rowData": parts,
                    "rowSelection": {"mode": "singleRow"},
                    "stopEditingWhenCellsLoseFocus": True,
                }
            )
            .classes("w-full h-80")
            .mark("parts-grid")
        )
        bind_grid_edits(part_grid, "part")

        async def add_part() -> None:
            assert selected_assembly is not None
            workspace.add_part(selected_assembly)
            parts = workspace.document.raw()["assembly"][selected_assembly]["parts"]
            update_status()
            transaction = {
                "add": [{"_assembly_id": selected_assembly, "_index": len(parts) - 1, **parts[-1]}]
            }
            try:
                await ui.run_javascript(
                    f"(() => {{ getElement({part_grid.id}).run_grid_method("
                    f"'applyTransaction', {json.dumps(transaction)}); return true; }})()"
                )
            except TimeoutError:
                ui.notify(
                    "The part was added, but the grid did not respond. Check the connection; "
                    "unsaved edits may need recovery.",
                    type="negative",
                    multi_line=True,
                )

        async def delete_part() -> None:
            row = await part_grid.get_selected_row()
            if not row:
                ui.notify("Select a part row first.", type="warning")
                return
            if await _confirm(f"Delete part {row['name']}?"):
                workspace.delete_part(row["_assembly_id"], row["_index"])
                update_status()
                editor.refresh()

        def duplicate_part(event: GenericEventArguments) -> None:
            row = event.args["row"]
            if not row:
                ui.notify("Select a part row first.", type="warning")
                return
            workspace.duplicate_part(row["_assembly_id"], row["_index"])
            update_status()
            editor.refresh()

        async def edit_part_oversize() -> None:
            row = await part_grid.get_selected_row()
            if not row:
                ui.notify("Select a part row first.", type="warning")
                return
            assembly_id, index = row["_assembly_id"], row["_index"]
            part = workspace.document.raw()["assembly"][assembly_id]["parts"][index]
            oversize = part.get("oversize")
            mode = "axes" if isinstance(oversize, dict) else "none" if oversize is None else "same"
            with ui.dialog() as dialog, ui.card():
                ui.label(f"Oversize: {part.get('name', '')}").classes("text-h6")
                ui.label("Extra cut size in each named axis.")
                kind = ui.select(
                    {"none": "None", "same": "Same on both axes", "axes": "Per axis"},
                    label="Oversize",
                    value=mode,
                ).mark("oversize-mode")
                same = ui.input(
                    f"Same amount ({units})",
                    value=str(oversize) if mode == "same" else "",
                ).mark("oversize-same")
                length = ui.input(
                    f"Length ({units})",
                    value=str(oversize.get("length", 0)) if isinstance(oversize, dict) else "",
                ).mark("oversize-length")
                width = ui.input(
                    f"Width ({units})",
                    value=str(oversize.get("width", 0)) if isinstance(oversize, dict) else "",
                ).mark("oversize-width")
                initial = (kind.value, same.value, length.value, width.value)

                def apply_oversize() -> None:
                    if (kind.value, same.value, length.value, width.value) != initial:
                        if kind.value == "same":
                            value = coerce_dim(same.value or "")
                        elif kind.value == "axes":
                            value = {
                                "length": coerce_dim(length.value or ""),
                                "width": coerce_dim(width.value or ""),
                            }
                        else:
                            value = None
                        workspace.edit_part_oversize(assembly_id, index, value)
                    dialog.close()
                    dialog.delete()
                    update_status()
                    editor.refresh()

                with ui.row():
                    ui.button("Cancel", on_click=dialog.delete)
                    ui.button("Apply", on_click=apply_oversize).mark("apply-oversize")
            dialog.open()

        async def edit_part_banding() -> None:
            row = await part_grid.get_selected_row()
            if not row:
                ui.notify("Select a part row first.", type="warning")
                return
            assembly_id, index = row["_assembly_id"], row["_index"]
            current_raw = workspace.document.raw()
            part = current_raw["assembly"][assembly_id]["parts"][index]
            banding = part.get("banding", {})
            choices = {"": "None", **{key: key for key in current_raw.get("banding", {})}}
            for band in banding.values():
                if band not in choices:
                    choices[band] = f"{band} (missing)"
            with ui.dialog() as dialog, ui.card():
                ui.label(f"Edge banding: {part.get('name', '')}").classes("text-h6")
                ui.label("Left/right follow the length axis; top/bottom follow the width axis.")
                controls = {
                    edge: ui.select(choices, label=edge.title(), value=banding.get(edge, ""))
                    .classes("w-full")
                    .mark(f"band-edge-{edge}")
                    for edge in ("top", "bottom", "left", "right")
                }
                original = {edge: control.value for edge, control in controls.items()}

                def apply_banding() -> None:
                    changes = {
                        edge: control.value
                        for edge, control in controls.items()
                        if control.value != original[edge]
                    }
                    workspace.edit_part_banding(assembly_id, index, changes)
                    dialog.close()
                    dialog.delete()
                    update_status()
                    editor.refresh()

                with ui.row():
                    ui.button("Cancel", on_click=dialog.delete)
                    ui.button("Apply", on_click=apply_banding).mark("apply-part-banding")
            dialog.open()

        def import_parts() -> None:
            assert selected_assembly is not None
            assembly_id = selected_assembly
            table_input: tuple[str, str] | None = None
            header: list[str] = []
            rows: list[tuple[int, list[str]]] = []
            mapping_controls: dict[str, ui.select] = {}
            preview: ImportPreview | None = None
            preview_mapping: dict[str, int] = {}
            with ui.dialog() as dialog, ui.card().classes("w-full max-w-4xl"):
                ui.label(f"Import parts into {assembly_id}").classes("text-h6")
                ui.label("Paste a table with a header row, or load a UTF-8 CSV file.")
                text = ui.textarea("Table data").classes("w-full").mark("import-data")
                delimiter = ui.select(
                    {"csv": "Comma-separated CSV", "tsv": "Tab-separated spreadsheet paste"},
                    value="csv",
                    label="Format",
                ).mark("import-format")

                async def load_file() -> None:
                    if not desktop or app.native.main_window is None:
                        ui.notify("The file picker requires the desktop window.", type="warning")
                        return
                    files = await app.native.main_window.create_file_dialog(
                        file_types=("CSV files (*.csv)", "All files (*.*)")
                    )
                    if files:
                        try:
                            content = await run.io_bound(
                                Path(files[0]).read_text, encoding="utf-8-sig"
                            )
                        except (OSError, UnicodeError) as error:
                            ui.notify(
                                f"Could not read CSV: {error}", type="negative", multi_line=True
                            )
                            return
                        if content is not None:
                            text.set_value(content)
                            delimiter.set_value("csv")

                ui.button("Load CSV file", on_click=load_file).set_enabled(desktop)
                mapping_container = ui.column().classes("w-full")
                result_container = ui.column().classes("w-full")

                def map_columns() -> None:
                    nonlocal table_input, header, rows, preview
                    try:
                        data = text.value or ""
                        mode = delimiter.value or "csv"
                        header, rows = parse_table(data, "\t" if mode == "tsv" else ",")
                    except ValueError as error:
                        ui.notify(str(error), type="negative", multi_line=True)
                        return
                    table_input = (data, mode)
                    preview = None
                    mapping_controls.clear()
                    mapping_container.clear()
                    result_container.clear()
                    options = {index: f"{index + 1}: {name}" for index, name in enumerate(header)}
                    with mapping_container:
                        ui.label("Map source columns to part fields; leave unused fields blank.")
                        with ui.row().classes("w-full"):
                            for field in FIELDS:
                                matches = [
                                    index
                                    for index, name in enumerate(header)
                                    if name.strip().lower() == field
                                ]
                                mapping_controls[field] = ui.select(
                                    options,
                                    label=field.title(),
                                    value=matches[0] if len(matches) == 1 else None,
                                    clearable=True,
                                ).mark(f"import-map-{field}")

                async def preview_import() -> None:
                    nonlocal preview, preview_mapping
                    if table_input != (text.value or "", delimiter.value or "csv"):
                        ui.notify(
                            "Read the column headers again after changing the data.", type="warning"
                        )
                        return
                    mapping = {
                        field: int(control.value)
                        for field, control in mapping_controls.items()
                        if control.value is not None
                    }
                    source = workspace.document.text
                    try:
                        result = await run.io_bound(
                            preview_parts, source, assembly_id, header, rows, mapping
                        )
                    except (ProjectError, ValueError) as error:
                        ui.notify(
                            f"Cannot preview import: {error}", type="negative", multi_line=True
                        )
                        return
                    if result is None:
                        ui.notify("Import preview did not complete.", type="negative")
                        return
                    if workspace.document.text != source or table_input != (
                        text.value or "",
                        delimiter.value or "csv",
                    ):
                        ui.notify("Project or data changed; preview again.", type="warning")
                        return
                    preview, preview_mapping = result, mapping
                    result_container.clear()
                    with result_container:
                        ui.label(
                            "Correct all row errors before importing."
                            if result.errors
                            else f"{len(result.rows)} parts ready to import."
                        )
                        ui.table(
                            row_key="line",
                            columns=[
                                {"name": "line", "label": "Line", "field": "line"},
                                *[
                                    {"name": field, "label": field.title(), "field": field}
                                    for field in mapping
                                ],
                                {"name": "error", "label": "Error", "field": "error"},
                            ],
                            rows=result.rows,
                        ).classes("w-full")

                def commit_import() -> None:
                    current_mapping = {
                        field: int(control.value)
                        for field, control in mapping_controls.items()
                        if control.value is not None
                    }
                    if (
                        preview is None
                        or preview.errors
                        or preview.source != workspace.document.text
                        or preview_mapping != current_mapping
                        or table_input != (text.value or "", delimiter.value or "csv")
                        or selected_assembly != assembly_id
                    ):
                        ui.notify(
                            "Preview the current data without errors before importing.",
                            type="warning",
                        )
                        return
                    workspace.replace_text(preview.result)
                    dialog.delete()
                    update_status()
                    editor.refresh()

                with ui.row():
                    ui.button("Read column headers", on_click=map_columns).mark("import-map")
                    ui.button("Preview", on_click=preview_import).mark("import-preview")
                    ui.button("Import", on_click=commit_import).mark("import-commit")
                    ui.button("Cancel", on_click=dialog.delete)
            dialog.open()

        with ui.row():
            ui.button("Add part", on_click=add_part)
            ui.button("Import parts", on_click=import_parts).mark("import-parts")
            ui.button("Duplicate selected part").on(
                "click", duplicate_part, ["row"], js_handler=selected_row_handler(part_grid)
            )
            ui.button("Delete selected part", on_click=delete_part)
            ui.button("Edit selected part oversize", on_click=edit_part_oversize).mark(
                "edit-oversize"
            )
            ui.button("Edit selected part banding", on_click=edit_part_banding).mark(
                "edit-part-banding"
            )

    with ui.tabs().classes("w-full") as tabs:
        project_tab = ui.tab("Project")
        results_tab = ui.tab("Results")
    with ui.tab_panels(tabs, value=project_tab).classes("w-full"):
        with ui.tab_panel(project_tab):
            editor()
        with ui.tab_panel(results_tab):
            test_fit = ui.checkbox("Test fit")
            prototype = ui.checkbox("Prototype first")
            parameter_search = ui.checkbox("Optimize parameters")
            trials = ui.number("Maximum parameter combinations", value=2000, min=1, step=1)

            def settings() -> RunOptions:
                if trials.value is None or trials.value < 1 or not float(trials.value).is_integer():
                    raise ValueError("Maximum parameter combinations must be a positive integer")
                return RunOptions(
                    test_fit=bool(test_fit.value),
                    prototype_first=bool(prototype.value),
                    optimize_dimensions=bool(parameter_search.value),
                    max_trials=int(trials.value),
                )

            def result_is_current() -> bool:
                try:
                    return workspace.result_is_current(settings())
                except ValueError:
                    return False

            async def apply_parameters() -> None:
                saved = workspace.result
                if saved is None or not result_is_current():
                    ui.notify(
                        "Optimize the current project before applying values.", type="warning"
                    )
                    return
                if not await _confirm("Apply selected parameter values to the project?"):
                    return
                try:
                    if workspace.result is not saved:
                        raise ValueError(
                            "The result changed. Optimize again before applying values."
                        )
                    workspace.apply_parameter_values(settings())
                except (ProjectError, ValueError, OSError) as error:
                    ui.notify(f"Could not apply values: {error}", type="negative", multi_line=True)
                    return
                update_status()
                editor.refresh()

            async def export(kind: ExportKind) -> None:
                saved = workspace.result
                if saved is None or not result_is_current():
                    ui.notify("Optimize the current project before exporting.", type="warning")
                    return
                if not desktop or app.native.main_window is None:
                    ui.notify("Export requires the desktop window.", type="warning")
                    return
                if saved.result.solution.unplaced and not await _confirm(
                    "Some parts are unplaced. Export this incomplete plan?"
                ):
                    return
                extension = {"pdf": "pdf", "csv": "csv", "dxf": "zip"}[kind]
                files = await app.native.main_window.create_file_dialog(
                    dialog_type=webview.FileDialog.SAVE,
                    save_filename=f"cutnest-{kind}.{extension}",
                    file_types=(f"{extension.upper()} files (*.{extension})",),
                )
                if not files:
                    return
                path = Path(files[0])
                if not path.suffix:
                    path = path.with_suffix(f".{extension}")
                if path.suffix.lower() != f".{extension}":
                    ui.notify(f"Choose a .{extension} file.", type="negative")
                    return
                if workspace.document.path and path.resolve() == workspace.document.path:
                    ui.notify("The export cannot overwrite the open project.", type="negative")
                    return
                try:
                    existing = path.read_bytes() if path.exists() else None
                    if existing is not None and not await _confirm(f"Overwrite {path}?"):
                        return
                    if not result_is_current() or workspace.result is not saved:
                        ui.notify(
                            "The result changed. Optimize again before exporting.", type="warning"
                        )
                        return
                    written = await run.io_bound(
                        export_result, saved.result, path, kind, expected=existing
                    )
                except (OSError, ValueError, SaveConflictError) as error:
                    ui.notify(f"Export failed: {error}", type="negative", multi_line=True)
                else:
                    if written is None:
                        ui.notify("Export did not complete.", type="negative")
                    elif not result_is_current():
                        ui.notify(
                            "Exported an earlier revision; the project has since changed.",
                            type="warning",
                        )
                    else:
                        ui.notify(f"Exported {path}", type="positive")

            @ui.refreshable
            def results() -> None:
                nonlocal sheet_index, preview_result, preview_index, preview_image
                if workspace.running:
                    ui.label("Optimizing… Cancellation is not available in this preview.")
                elif workspace.result is None:
                    preview_result = None
                    preview_image = ""
                    ui.label("Optimize to view a cutting plan.")
                else:
                    saved = workspace.result
                    current = result_is_current()
                    if not current:
                        ui.label("Out of date — optimize again.").classes("text-negative")
                    solution = saved.result.solution
                    project = saved.result.project
                    modes = []
                    if saved.settings.test_fit:
                        modes.append("test fit")
                    if saved.settings.prototype_first:
                        modes.append("prototype first")
                    if saved.settings.optimize_dimensions:
                        modes.append("parameter search")
                    ui.label(
                        f"Project: {project.project.name} · Strategy: {solution.strategy} · "
                        f"Run: {', '.join(modes) if modes else 'normal'}"
                    )
                    stats = solution.stats(stocks=project.stock)
                    ui.label(
                        f"{stats['sheets_used']} sheets · {stats['parts_placed']} placed · "
                        f"{stats['parts_unplaced']} unplaced · "
                        f"{stats['total_yield'] * 100:.1f}% yield"
                    ).classes("text-h6")
                    if solution.unplaced:
                        ui.label("Some parts were not placed.").classes("text-negative")
                        if not solution.sheets:
                            ui.label(
                                "No placements were returned. This may indicate a solver failure "
                                "or unavailable stock; check the application logs and constraints."
                            ).classes("text-negative")
                        unplaced = Counter(
                            (
                                part.assembly_id,
                                part.part_id,
                                part.part_name,
                                part.material,
                                part.length,
                                part.width,
                            )
                            for part in solution.unplaced
                        )
                        ui.table(
                            row_key="_index",
                            columns=[
                                {"name": "assembly", "label": "Assembly", "field": "assembly"},
                                {"name": "id", "label": "Part ID", "field": "id"},
                                {"name": "part", "label": "Part", "field": "part"},
                                {"name": "material", "label": "Material", "field": "material"},
                                {
                                    "name": "dimensions",
                                    "label": "Cut dimensions",
                                    "field": "dimensions",
                                },
                                {"name": "quantity", "label": "Quantity", "field": "quantity"},
                            ],
                            rows=[
                                {
                                    "_index": index,
                                    "assembly": assembly,
                                    "id": part_id if part_id is not None else "",
                                    "part": name,
                                    "material": material,
                                    "dimensions": (
                                        f"{from_mm(length, project.project.units):.12g} x "
                                        f"{from_mm(width, project.project.units):.12g} "
                                        f"{project.project.units}"
                                    ),
                                    "quantity": count,
                                }
                                for index, (
                                    (assembly, part_id, name, material, length, width),
                                    count,
                                ) in enumerate(unplaced.items())
                            ],
                        ).classes("w-full")
                        ui.label("The cause may be inventory, size, or other constraints.")
                    if solution.sheets:
                        with ui.expansion("By stock").classes("w-full"):
                            for stock_id, count in solution.sheets_per_stock().items():
                                sheets = [s for s in solution.sheets if s.stock_id == stock_id]
                                total = sum(s.total_area for s in sheets)
                                used = sum(s.used_area for s in sheets)
                                yield_pct = used / total * 100 if total else 0
                                available = project.stock[stock_id].quantity
                                ui.label(
                                    f"{stock_id}: {count}/{available} used · "
                                    f"{sum(len(s.placements) for s in sheets)} parts · "
                                    f"{yield_pct:.1f}% yield"
                                )
                    cost = stats.get("total_cost")
                    ui.label(
                        f"Purchase cost: {cost:.2f}"
                        if cost is not None
                        else "Purchase cost unavailable."
                    )
                    if project.offcut_ids:
                        used = sum(s.stock_id in project.offcut_ids for s in solution.sheets)
                        available = sum(project.stock[i].quantity for i in project.offcut_ids)
                        ui.label(f"Reclaimed offcuts used: {used} of {available}.")
                    metrics = saved.metrics
                    if metrics is not None:
                        if metrics.reusable_area is None or metrics.largest_offcut is None:
                            ui.label("Cut-tree metrics unavailable for this layout.")
                        else:
                            area = fmt_area(metrics.reusable_area, project.project.units)
                            ui.label(
                                f"Reusable scrap: {area} "
                                f"({metrics.reusable_count} pieces) · largest: "
                                f"{fmt_area(metrics.largest_offcut, project.project.units)} · "
                                f"part-fit count: {metrics.part_fit_count}"
                            )
                        if metrics.cuts is not None:
                            ui.label(f"Saw cuts: {metrics.cuts}")
                        if cost is not None and metrics.savings is not None:
                            ui.label(
                                f"Effective cost after reusable scrap: {cost - metrics.savings:.2f}"
                            )
                        if metrics.banding:
                            with ui.expansion("Edge-banding BOM").classes("w-full"):
                                for band in metrics.banding:
                                    band_cost = (
                                        f"{band.cost:.2f}"
                                        if band.cost is not None
                                        else "unavailable"
                                    )
                                    ui.label(
                                        f"{band.name or band.band_id}: "
                                        f"{fmt_run_meters(band.meters, project.project.units)} · "
                                        f"cost {band_cost}"
                                    )
                    if saved.result.parameter_result:
                        outcome = saved.result.parameter_result
                        units = project.project.units
                        ui.label(
                            f"Parameter search: {outcome.trials_run} of {outcome.grid_total} "
                            "combinations evaluated."
                        )
                        ui.table(
                            row_key="parameter",
                            columns=[
                                {"name": "parameter", "label": "Parameter", "field": "parameter"},
                                {
                                    "name": "nominal",
                                    "label": f"Nominal ({units})",
                                    "field": "nominal",
                                },
                                {
                                    "name": "selected",
                                    "label": f"Selected ({units})",
                                    "field": "selected",
                                },
                            ],
                            rows=[
                                {
                                    "parameter": key,
                                    "nominal": format(
                                        from_mm(outcome.nominal.values[key], units), ".12g"
                                    ),
                                    "selected": f"{from_mm(value, units):.12g}",
                                }
                                for key, value in outcome.best.values.items()
                            ],
                        ).classes("w-full")
                        for label, trial in (
                            ("Nominal", outcome.nominal),
                            ("Selected", outcome.best),
                        ):
                            trial_stats = trial.solution.stats(stocks=trial.project.stock)
                            trial_cost = trial_stats["total_cost"]
                            cost_text = (
                                f"{trial_cost:.2f}" if trial_cost is not None else "unavailable"
                            )
                            ui.label(
                                f"Search comparison — {label}: {trial.sheets} sheets, "
                                f"{trial.unplaced} unplaced, "
                                f"{trial_stats['total_yield'] * 100:.1f}% yield, "
                                f"purchase cost {cost_text}."
                            )
                        ui.label(
                            "The displayed plan is the final solve of the selected dimensions."
                        )
                        ui.button("Apply selected values", on_click=apply_parameters).set_enabled(
                            current
                        ).mark("apply-parameter-values")
                    with ui.row():
                        ui.button("Export PDF", on_click=lambda: export("pdf")).set_enabled(
                            current
                        ).mark("export-pdf")
                        ui.button("Export CSV", on_click=lambda: export("csv")).set_enabled(current)
                        ui.button("Export DXF zip", on_click=lambda: export("dxf")).set_enabled(
                            current
                        )
                    ui.label("DXF uses millimetres and is not a CNC toolpath.")
                    if solution.sheets:
                        sheet_index = min(sheet_index, len(solution.sheets) - 1)
                        sheet = solution.sheets[sheet_index]
                        if preview_result is not saved or preview_index != sheet_index:
                            figures = render_figures(
                                replace(solution, sheets=(sheet,)),
                                project,
                                for_screen=True,
                                include_summary=False,
                            )
                            buffer = io.BytesIO()
                            figures[0].savefig(buffer, format="png", dpi=120, bbox_inches="tight")
                            encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
                            preview_image = f"data:image/png;base64,{encoded}"
                            preview_result = saved
                            preview_index = sheet_index
                        ui.image(preview_image).classes("w-full")
                        ui.label(
                            f"Sheet {sheet_index + 1} of {len(solution.sheets)} · {sheet.stock_id}"
                        )

                        def move_sheet(offset: int) -> None:
                            nonlocal sheet_index
                            sheet_index += offset
                            results.refresh()

                        with ui.row():
                            ui.button(
                                "Previous sheet", on_click=lambda: move_sheet(-1)
                            ).set_enabled(sheet_index > 0)
                            ui.button("Next sheet", on_click=lambda: move_sheet(1)).set_enabled(
                                sheet_index + 1 < len(solution.sheets)
                            )
                        units = project.project.units
                        ui.table(
                            row_key="_index",
                            columns=[
                                {"name": "assembly", "label": "Assembly", "field": "assembly"},
                                {"name": "part", "label": "Part", "field": "part"},
                                {"name": "length", "label": f"Length ({units})", "field": "length"},
                                {"name": "width", "label": f"Width ({units})", "field": "width"},
                                {"name": "rotated", "label": "Rotated", "field": "rotated"},
                            ],
                            rows=[
                                {
                                    "_index": index,
                                    "assembly": placement.instance.assembly_id,
                                    "part": placement.instance.part_name,
                                    "length": fmt_length(placement.length, units),
                                    "width": fmt_length(placement.width, units),
                                    "rotated": "Yes" if placement.rotated else "No",
                                }
                                for index, placement in enumerate(sheet.placements)
                            ],
                        ).classes("w-full")

            async def optimize() -> None:
                nonlocal sheet_index
                if workspace.running:
                    return
                try:
                    workspace.validate()
                    run_settings = settings()
                except (ProjectError, TypeError, ValueError) as error:
                    message = f"Cannot optimize: {error}"
                    progress.set_text(message)
                    ui.notify(message, type="negative", multi_line=True)
                    return
                text = workspace.document.text
                raw = workspace.document.raw()
                workspace.running = True
                progress.set_text("Starting optimization…")
                results.refresh()
                loop = asyncio.get_running_loop()

                def on_trial(index: int, total: int) -> None:
                    loop.call_soon_threadsafe(
                        progress.set_text, f"Evaluating parameter combination {index} of {total}…"
                    )

                try:
                    result = await run.io_bound(run_project, raw, run_settings, on_trial=on_trial)
                    if result is not None:
                        progress.set_text("Preparing result summaries…")
                        metrics = await run.io_bound(result_metrics, result)
                except (ProjectError, EngineUnavailable, ParamError, OSError, ValueError) as error:
                    message = f"Optimization failed: {error}"
                    progress.set_text(message)
                    ui.notify(message, type="negative", multi_line=True)
                except Exception as error:
                    logger.exception("Unexpected optimization failure")
                    message = f"Optimization failed: {type(error).__name__}: {error}"
                    progress.set_text(message)
                    ui.notify(message, type="negative", multi_line=True)
                else:
                    if result is None:
                        progress.set_text("Optimization did not complete.")
                        ui.notify("Optimization did not complete.", type="negative")
                    elif metrics is None:
                        progress.set_text("Result summaries did not complete.")
                        ui.notify("Result summaries did not complete.", type="negative")
                    else:
                        workspace.result = SavedResult(result, text, run_settings, metrics)
                        sheet_index = 0
                        progress.set_text(
                            "Optimization complete."
                            if result_is_current()
                            else "Optimization completed for an earlier revision; run again."
                        )
                finally:
                    workspace.running = False
                    results.refresh()

            async def check_grid() -> None:
                try:
                    project = workspace.validate()
                    run_settings = settings()
                    text = workspace.document.text
                    size = await run.io_bound(
                        checked_grid_size, project.param, run_settings.max_trials
                    )
                except (ProjectError, ParamError, TypeError, ValueError) as error:
                    grid_info.set_text(f"Cannot calculate grid: {error}")
                    return
                try:
                    current_settings = settings()
                except ValueError:
                    grid_info.set_text("Project or settings changed; check the grid again.")
                    return
                if size is None:
                    grid_info.set_text("Grid calculation did not complete.")
                elif workspace.document.text != text or current_settings != run_settings:
                    grid_info.set_text("Project or settings changed; check the grid again.")
                else:
                    grid_info.set_text(
                        f"{size} parameter combinations. Each may require a solver run, "
                        "plus a nominal evaluation and final solve."
                    )

            def settings_changed() -> None:
                grid_info.set_text("")
                if not workspace.running:
                    progress.set_text("")
                results.refresh()

            for control in (test_fit, prototype, parameter_search, trials):
                control.on_value_change(lambda _: settings_changed())
            ui.button("Check parameter grid", on_click=check_grid).mark("check-grid")
            grid_info = ui.label().mark("grid-info")
            ui.button("Optimize", on_click=optimize, icon="play_arrow").mark("run-solver")
            progress = ui.label().mark("solver-progress")
            results()
