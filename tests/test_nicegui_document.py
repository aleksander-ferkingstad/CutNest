"""Tests for the experimental GUI's project document."""

from __future__ import annotations

import pytest

pytest.importorskip("tomlkit")

from cutnest.gui.core import project_from_raw
from cutnest.loader import ProjectError
from cutnest.nicegui.document import ProjectDocument, SaveConflictError

from .conftest import SAMPLE_CUTLIST


def test_open_and_edit_preserves_comments_and_other_fields(tmp_path):
    source = SAMPLE_CUTLIST.read_text()
    path = tmp_path / "project.toml"
    path.write_text("# user's comment\n" + source)
    document = ProjectDocument.open(path)
    assert not document.dirty
    original = document.raw()
    document.set_value(("project", "name"), "changed")
    document.save()
    assert "# user's comment" in path.read_text()
    saved = ProjectDocument.open(path).raw()
    assert saved["project"]["name"] == "changed"
    assert saved["assembly"] == original["assembly"]
    assert saved["stock"] == original["stock"]
    assert project_from_raw(saved)


def test_conflicting_external_edit_is_not_overwritten(tmp_path):
    path = tmp_path / "project.toml"
    path.write_text(SAMPLE_CUTLIST.read_text())
    document = ProjectDocument.open(path)
    document.set_value(("project", "name"), "local")
    path.write_text("external change")
    with pytest.raises(SaveConflictError):
        document.save()
    assert path.read_text() == "external change"
    assert document.dirty


def test_invalid_draft_is_not_saved(tmp_path):
    path = tmp_path / "project.toml"
    original = SAMPLE_CUTLIST.read_text()
    path.write_text(original)
    document = ProjectDocument.open(path)
    stock = next(iter(document.raw()["stock"]))
    document.set_value(("stock", stock, "length"), -1)
    with pytest.raises(ProjectError):
        document.save()
    assert path.read_text() == original
    assert document.dirty


def test_save_as_requires_explicit_overwrite(tmp_path):
    document = ProjectDocument.from_text(SAMPLE_CUTLIST.read_text())
    path = tmp_path / "existing.toml"
    path.write_text("existing")
    with pytest.raises(SaveConflictError):
        document.save(path)
    assert path.read_text() == "existing"
    document.save(path, overwrite=True)
    assert not document.dirty
    assert ProjectDocument.open(path).raw() == document.raw()


def test_confirmed_overwrite_rejects_a_subsequent_external_change(tmp_path):
    path = tmp_path / "project.toml"
    path.write_text(SAMPLE_CUTLIST.read_text())
    document = ProjectDocument.open(path)
    document.set_value(("project", "name"), "local")
    path.write_text("external version one")
    confirmed = path.read_bytes()
    path.write_text("external version two")
    with pytest.raises(SaveConflictError, match="since overwrite confirmation"):
        document.save(overwrite=True, expected_current=confirmed)
    assert path.read_text() == "external version two"
    assert document.dirty
