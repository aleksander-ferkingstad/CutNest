"""Recovery snapshots protect unsaved drafts without overwriting projects."""

import os

import pytest

pytest.importorskip("tomlkit")

from cutnest.nicegui.document import ProjectDocument, SaveConflictError
from cutnest.nicegui.recovery import RecoveryBusyError, RecoveryLease, RecoveryStore
from cutnest.nicegui.workspace import Workspace

from .conftest import SAMPLE_CUTLIST


def test_invalid_draft_can_be_recovered_as_unsaved_copy(tmp_path):
    path = tmp_path / "project.toml"
    original = SAMPLE_CUTLIST.read_text()
    path.write_text(original)
    store = RecoveryStore(tmp_path / "recovery")
    workspace = Workspace(ProjectDocument.open(path), recovery=store)
    workspace.edit_cell(("stock", "plywood-18mm", "length"), "-1")
    record = store.list()[0]
    assert record.source == str(path.resolve())
    assert record.text == workspace.document.text
    assert path.read_text() == original
    if os.name != "nt":
        assert store.directory.stat().st_mode & 0o077 == 0
        assert store.path(record.id).stat().st_mode & 0o077 == 0
    with pytest.raises(RecoveryBusyError):
        store.claim(record.id)

    workspace.release_recovery()
    path.write_text("external change")
    restored = Workspace(recovery=store)
    restored.restore_recovery(record.id)
    assert restored.document.path is None
    assert restored.document.raw()["stock"]["plywood-18mm"]["length"] == -1
    restored.edit_cell(("stock", "plywood-18mm", "length"), "2400")
    with pytest.raises(SaveConflictError):
        restored.save_as(path)
    assert path.read_text() == "external change"
    assert store.list()[0].text == restored.document.text
    target = tmp_path / "recovered.toml"
    restored.save_as(target)
    assert ProjectDocument.open(target).raw()["stock"]["plywood-18mm"]["length"] == 2400
    assert store.list() == []


def test_recovery_write_failure_is_reported_with_unsaved_draft(tmp_path, monkeypatch):
    path = tmp_path / "project.toml"
    original = SAMPLE_CUTLIST.read_text()
    path.write_text(original)
    store = RecoveryStore(tmp_path / "recovery")
    workspace = Workspace(ProjectDocument.open(path), recovery=store)

    def fail(_lease, _text, _source):
        raise OSError("disk unavailable")

    monkeypatch.setattr(RecoveryLease, "write", fail)
    workspace.edit_cell(("stock", "plywood-18mm", "length"), "-1")
    assert "draft recovery unavailable: disk unavailable" in workspace.status
    assert workspace.document.dirty
    assert path.read_text() == original


def test_successful_save_and_explicit_replacement_clear_recovery(tmp_path):
    path = tmp_path / "project.toml"
    path.write_text(SAMPLE_CUTLIST.read_text())
    store = RecoveryStore(tmp_path / "recovery")
    workspace = Workspace(ProjectDocument.open(path), recovery=store)
    workspace.edit_cell(("stock", "plywood-18mm", "length"), "-1")
    assert len(store.list()) == 1
    workspace.edit_cell(("stock", "plywood-18mm", "length"), "2400")
    assert store.list() == []
    workspace.edit_cell(("stock", "plywood-18mm", "length"), "-1")
    assert len(store.list()) == 1
    workspace.replace(ProjectDocument.open(path))
    assert store.list() == []


def test_two_windows_keep_independent_conflicting_drafts(tmp_path):
    path = tmp_path / "project.toml"
    path.write_text(SAMPLE_CUTLIST.read_text())
    store = RecoveryStore(tmp_path / "recovery")
    first = Workspace(ProjectDocument.open(path), recovery=store)
    second = Workspace(ProjectDocument.open(path), recovery=store)
    first.edit_cell(("stock", "plywood-18mm", "length"), "-1")
    second.edit_cell(("stock", "plywood-18mm", "length"), "-2")
    assert {record.text for record in store.list()} == {first.document.text, second.document.text}
    for record in store.list():
        with pytest.raises(RecoveryBusyError):
            store.claim(record.id)
    first.replace(ProjectDocument.open(path))
    assert [record.text for record in store.list()] == [second.document.text]
    second.release_recovery()
    record = store.list()[0]
    restored = Workspace(recovery=store)
    restored.restore_recovery(record.id)
    assert restored.document.text == second.document.text
    restored.release_recovery()


def test_corrupt_recovery_is_reported_and_left_untouched(tmp_path):
    store = RecoveryStore(tmp_path / "recovery")
    lease = store.create()
    store.path(lease.id).write_text("{broken")
    lease.close()
    valid = store.create()
    valid.write(SAMPLE_CUTLIST.read_text(), "healthy")
    valid.close()
    records, problems = store.inspect()
    assert [record.id for record in records] == [valid.id]
    assert [problem.id for problem in problems] == [lease.id]
    assert "invalid" in problems[0].error
    with pytest.raises(ValueError, match="invalid"):
        store.list()
    assert store.path(lease.id).read_text() == "{broken"


def test_unrecognized_recovery_file_is_reported_without_claiming(tmp_path):
    store = RecoveryStore(tmp_path / "recovery")
    store.directory.mkdir(mode=0o700)
    path = store.directory / "unexpected.json"
    path.write_text("{}")
    records, problems = store.inspect()
    assert not records
    assert [(problem.path, problem.id) for problem in problems] == [(path, None)]
    assert path.exists()
