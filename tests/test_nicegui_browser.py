"""Browser regressions for editing and replacing a project."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

pytest.importorskip("nicegui")
pytest.importorskip("playwright")

from playwright.sync_api import Page, expect, sync_playwright

from cutnest.nicegui.document import ProjectDocument
from cutnest.nicegui.recovery import RecoveryStore

from .conftest import SAMPLE_CUTLIST

pytestmark = pytest.mark.skipif(
    os.environ.get("CUTNEST_RUN_BROWSER_TESTS") != "1",
    reason="set CUTNEST_RUN_BROWSER_TESTS=1 and install a Playwright Chromium browser",
)


@pytest.fixture
def editor(tmp_path: Path):
    project = tmp_path / "project.toml"
    project.write_text(
        SAMPLE_CUTLIST.read_text()
        + '\n[offcut.scrap]\nmaterial = "plywood"\nlength = 800\nwidth = 400\nthickness = 18\n'
    )
    recovery = tmp_path / "recovery"
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    script = """
import sys
from pathlib import Path
from nicegui import ui
from cutnest.nicegui.app import create_page
from cutnest.nicegui.recovery import RecoveryStore
project, recovery, port = sys.argv[1:]
ui.page("/")(lambda: create_page(
    Path(project), desktop=False, recovery=RecoveryStore(Path(recovery))
))
ui.run(host="127.0.0.1", port=int(port), show=False, reload=False, show_welcome_message=False)
"""
    log_path = tmp_path / "server.log"
    env = {key: value for key, value in os.environ.items() if key != "PYTEST_CURRENT_TEST"}
    with log_path.open("w+") as log:
        server = subprocess.Popen(
            [sys.executable, "-c", script, str(project), str(recovery), str(port)],
            stdout=log,
            stderr=subprocess.STDOUT,
            env=env,
        )
        try:
            url = f"http://127.0.0.1:{port}/"
            deadline = time.monotonic() + 30
            while True:
                try:
                    with urllib.request.urlopen(url, timeout=1):
                        break
                except (OSError, urllib.error.URLError):
                    if server.poll() is not None or time.monotonic() >= deadline:
                        log.flush()
                        pytest.fail(f"Browser test server failed to start: {log_path.read_text()}")
                    time.sleep(0.1)
            with sync_playwright() as playwright:
                channel = os.environ.get("CUTNEST_TEST_BROWSER_CHANNEL")
                browser = playwright.chromium.launch(channel=channel, headless=True)
                try:
                    page = browser.new_page(viewport={"width": 1280, "height": 800})
                    page.goto(url)
                    yield page, project, recovery
                finally:
                    browser.close()
        finally:
            server.terminate()
            server.wait(timeout=10)


def _edit_cell(page: Page, grid: int, field: str, value: str) -> None:
    cell = (
        page.locator(".nicegui-aggrid")
        .nth(grid)
        .locator(f'.ag-row[row-index="0"] .ag-cell[col-id="{field}"]')
    )
    cell.dblclick()
    cell.locator("input").fill(value)


def test_new_confirms_active_invalid_edit_and_keeps_recovery(editor):
    page, project, recovery = editor
    _edit_cell(page, 0, "length", "-1")
    page.get_by_role("button", name="New", exact=True).click()
    expect(page.get_by_text("The current project has unsaved changes.")).to_be_visible()
    page.get_by_role("button", name="Cancel", exact=True).click()
    expect(page.get_by_text("Unsaved:", exact=False).first).to_be_visible()
    assert ProjectDocument.open(project).raw()["stock"]["plywood-18mm"]["length"] == 2420
    records = RecoveryStore(recovery).list()
    assert len(records) == 1
    assert ProjectDocument.from_text(records[0].text).raw()["stock"]["plywood-18mm"]["length"] == -1
    page.get_by_role("button", name="New", exact=True).click()
    page.get_by_role("button", name="Save / Resolve", exact=True).click()
    expect(page.get_by_text("Could not save project:", exact=False)).to_be_visible()
    assert RecoveryStore(recovery).list()[0].text == records[0].text
    page.get_by_role("button", name="New", exact=True).click()
    page.get_by_role("button", name="Discard", exact=True).click()
    expect(page.get_by_text("My project · mm")).to_be_visible()
    assert RecoveryStore(recovery).list() == []


def test_reload_waits_for_active_valid_edit(editor):
    page, project, _ = editor
    _edit_cell(page, 0, "length", "2500")
    grid_id = page.locator(".nicegui-aggrid").first.get_attribute("id")
    page.get_by_role("button", name="Reload", exact=True).click()
    page.wait_for_function(
        "id => document.querySelector('.nicegui-aggrid')?.id !== id", arg=grid_id
    )
    expect(
        page.locator(".nicegui-aggrid").first.locator(
            '.ag-row[row-index="0"] .ag-cell[col-id="length"]'
        )
    ).to_have_text("2500")
    assert ProjectDocument.open(project).raw()["stock"]["plywood-18mm"]["length"] == 2500


def test_recovery_restore_keeps_current_draft_when_cancelled(editor):
    page, project, recovery = editor
    store = RecoveryStore(recovery)
    old = store.create()
    old.write(project.read_text(), "older project")
    old.close()
    _edit_cell(page, 0, "length", "-1")
    page.get_by_role("button", name="Recover draft", exact=True).click()
    page.locator(".row").filter(has_text="older project").get_by_role(
        "button", name="Restore"
    ).click()
    page.get_by_role("button", name="Continue", exact=True).click()
    confirmation = page.locator(".q-card").filter(
        has_text="The current project has unsaved changes."
    )
    expect(confirmation).to_be_visible()
    confirmation.get_by_role("button", name="Cancel", exact=True).click()
    assert len(store.list()) == 2
    page.locator(".row").filter(has_text="older project").get_by_role(
        "button", name="Restore"
    ).click()
    page.get_by_role("button", name="Continue", exact=True).click()
    confirmation.get_by_role("button", name="Discard", exact=True).click()
    expect(page.get_by_text("Recovered unsaved draft", exact=False)).to_be_visible()
    assert len(store.list()) == 1


def test_switch_assembly_preserves_active_part_edit(editor):
    page, project, _ = editor
    _edit_cell(page, 4, "name", "edited part")
    page.get_by_label("Assembly", exact=True).click()
    page.get_by_role("option", name="80cm-cabinet", exact=True).click()
    expect(page.get_by_label("Assembly", exact=True)).to_have_value("80cm-cabinet")
    parts = ProjectDocument.open(project).raw()["assembly"]["60cm-cabinet"]["parts"]
    assert parts[0]["name"] == "edited part"


def test_duplicate_uses_active_part_edit(editor):
    page, project, _ = editor
    grid = page.locator(".nicegui-aggrid").nth(4)
    grid.locator('.ag-row[row-index="0"] input[type="checkbox"]').check()
    _edit_cell(page, 4, "name", "edited before duplicate")
    grid_id = grid.get_attribute("id")
    page.get_by_role("button", name="Duplicate selected part", exact=True).click()
    page.wait_for_function(
        "id => document.querySelectorAll('.nicegui-aggrid')[4]?.id !== id", arg=grid_id
    )
    parts = ProjectDocument.open(project).raw()["assembly"]["60cm-cabinet"]["parts"]
    assert parts[0]["name"] == "edited before duplicate"
    assert parts[-1]["name"] == "edited before duplicate"
    assert "id" not in parts[-1]


@pytest.mark.parametrize(
    ("grid_index", "button", "section", "original", "duplicate", "length"),
    [
        (0, "Duplicate stock", "stock", "plywood-18mm", "stock1", 2500),
        (1, "Duplicate selected offcut", "offcut", "scrap", "offcut1", 750),
    ],
)
def test_duplicate_inventory_uses_active_edit(
    editor, grid_index, button, section, original, duplicate, length
):
    page, project, _ = editor
    grid = page.locator(".nicegui-aggrid").nth(grid_index)
    grid.locator('.ag-row[row-index="0"] input[type="checkbox"]').check()
    _edit_cell(page, grid_index, "length", str(length))
    grid_id = grid.get_attribute("id")
    page.get_by_role("button", name=button, exact=True).click()
    page.wait_for_function(
        "(args) => document.querySelectorAll('.nicegui-aggrid')[args.index]?.id !== args.id",
        arg={"index": grid_index, "id": grid_id},
    )
    saved = ProjectDocument.open(project).raw()[section]
    assert saved[original]["length"] == length
    assert saved[duplicate]["length"] == length


def test_keyboard_focus_commits_before_new(editor):
    page, _, _ = editor
    _edit_cell(page, 0, "length", "-1")
    button = page.get_by_role("button", name="New", exact=True)
    button.focus()
    button.press("Enter")
    expect(page.get_by_text("The current project has unsaved changes.")).to_be_visible()


def test_escape_cancels_edit_before_new(editor):
    page, project, recovery = editor
    _edit_cell(page, 0, "length", "-1")
    page.keyboard.press("Escape")
    page.get_by_role("button", name="New", exact=True).click()
    expect(page.get_by_text("My project · mm")).to_be_visible()
    assert RecoveryStore(recovery).list() == []
    assert ProjectDocument.open(project).raw()["stock"]["plywood-18mm"]["length"] == 2420
