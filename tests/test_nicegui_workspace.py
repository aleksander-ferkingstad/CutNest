"""State behavior shared by the NiceGUI widgets."""

import pytest

pytest.importorskip("tomlkit")

from cutnest.loader import ProjectError
from cutnest.nicegui.document import ProjectDocument
from cutnest.nicegui.workspace import Workspace

from .conftest import SAMPLE_CUTLIST


def test_valid_edit_is_saved_without_discarding_other_fields(tmp_path):
    path = tmp_path / "project.toml"
    path.write_text(SAMPLE_CUTLIST.read_text())
    workspace = Workspace(ProjectDocument.open(path))
    before = workspace.document.raw()
    workspace.edit_cell(("assembly", "60cm-cabinet", "parts", 0, "length"), "110")
    saved = ProjectDocument.open(path).raw()
    assert saved["assembly"]["60cm-cabinet"]["parts"][0]["length"] == 110
    assert saved["assembly"]["60cm-cabinet"]["parts"][0]["id"] == 1
    assert saved["stock"] == before["stock"]
    assert workspace.status.startswith("Saved")


def test_invalid_edit_stays_in_draft_without_changing_file(tmp_path):
    path = tmp_path / "project.toml"
    original = SAMPLE_CUTLIST.read_text()
    path.write_text(original)
    workspace = Workspace(ProjectDocument.open(path))
    workspace.edit_cell(("stock", "plywood-18mm", "length"), "-1")
    assert workspace.status.startswith("Unsaved:")
    assert workspace.document.dirty
    assert path.read_text() == original


def test_conflicting_edit_keeps_external_file(tmp_path):
    path = tmp_path / "project.toml"
    path.write_text(SAMPLE_CUTLIST.read_text())
    workspace = Workspace(ProjectDocument.open(path))
    path.write_text("external edit")
    workspace.edit_cell(("stock", "plywood-18mm", "length"), "2400")
    assert workspace.status.startswith("Unsaved:")
    assert path.read_text() == "external edit"


def test_add_part_is_unsaved_until_completed_and_retains_original(tmp_path):
    path = tmp_path / "project.toml"
    path.write_text(SAMPLE_CUTLIST.read_text())
    workspace = Workspace(ProjectDocument.open(path))
    before = workspace.document.raw()["assembly"]["60cm-cabinet"]["parts"]
    workspace.add_part("60cm-cabinet")
    assert workspace.status.startswith("Unsaved:")
    assert ProjectDocument.open(path).raw()["assembly"]["60cm-cabinet"]["parts"] == before
    index = len(before)
    workspace.edit_cell(("assembly", "60cm-cabinet", "parts", index, "name"), "New part")
    workspace.edit_cell(("assembly", "60cm-cabinet", "parts", index, "length"), "100")
    workspace.edit_cell(("assembly", "60cm-cabinet", "parts", index, "width"), "200")
    saved = ProjectDocument.open(path).raw()["assembly"]["60cm-cabinet"]["parts"]
    assert saved[:-1] == before
    assert saved[-1]["name"] == "New part"
    assert "id" not in saved[-1]


def test_deleting_referenced_stock_does_not_save_invalid_project(tmp_path):
    path = tmp_path / "project.toml"
    original = SAMPLE_CUTLIST.read_text()
    path.write_text(original)
    workspace = Workspace(ProjectDocument.open(path))
    workspace.delete_stock("hardboard-6mm")
    assert workspace.status.startswith("Unsaved:")
    assert path.read_text() == original


def test_optional_fields_can_be_changed_and_removed(tmp_path):
    path = tmp_path / "project.toml"
    path.write_text(SAMPLE_CUTLIST.read_text())
    workspace = Workspace(ProjectDocument.open(path))
    stock = ("stock", "plywood-18mm")
    workspace.edit_cell((*stock, "cost"), "42.5")
    workspace.edit_cell((*stock, "grain"), "length")
    workspace.edit_cell(("assembly", "60cm-cabinet", "parts", 0, "id"), "")
    saved = ProjectDocument.open(path).raw()
    assert saved["stock"]["plywood-18mm"]["cost"] == 42.5
    assert saved["stock"]["plywood-18mm"]["grain"] == "length"
    assert "id" not in saved["assembly"]["60cm-cabinet"]["parts"][0]
    workspace.edit_cell((*stock, "cost"), "")
    assert "cost" not in ProjectDocument.open(path).raw()["stock"]["plywood-18mm"]
    workspace.edit_cell((*stock, "cost"), 0)
    assert ProjectDocument.open(path).raw()["stock"]["plywood-18mm"]["cost"] == 0


def test_source_edits_validate_before_replacing_document(tmp_path):
    path = tmp_path / "project.toml"
    original = SAMPLE_CUTLIST.read_text()
    path.write_text(original)
    workspace = Workspace(ProjectDocument.open(path))
    with pytest.raises(ProjectError):
        workspace.replace_text('[project]\nname = "incomplete"\n')
    with pytest.raises(ProjectError):
        workspace.replace_text("project = []\n")
    assert path.read_text() == original
    workspace.replace_text(original.replace('name = "kitchen-cabinets"', 'name = "changed"'))
    assert ProjectDocument.open(path).raw()["project"]["name"] == "changed"
