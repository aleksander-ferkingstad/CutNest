"""Editable TOML documents with conflict-aware, atomic saves."""

from __future__ import annotations

import copy
import hashlib
import os
import stat
import tempfile
from pathlib import Path
from typing import Any

import tomlkit
from tomlkit.toml_document import TOMLDocument

from cutnest.gui.core import project_from_raw
from cutnest.loader import ProjectError
from cutnest.model import Project

_UNSET = object()


class SaveConflictError(Exception):
    """The target changed since it was opened or last saved."""


def _fingerprint(content: bytes) -> bytes:
    return hashlib.sha256(content).digest()


class ProjectDocument:
    """Preserve the editable source separately from the normalized project."""

    def __init__(
        self, document: TOMLDocument, *, path: Path | None = None, source: bytes | None = None
    ) -> None:
        self.document = document
        self.path = path
        self._saved_fingerprint = _fingerprint(source) if source is not None else None
        self._saved_text = tomlkit.dumps(document)

    @classmethod
    def open(cls, path: Path) -> ProjectDocument:
        path = path.expanduser().resolve()
        source = path.read_bytes()
        document = tomlkit.parse(source.decode("utf-8"))
        result = cls(document, path=path, source=source)
        result.validate()
        return result

    @classmethod
    def from_text(cls, text: str) -> ProjectDocument:
        return cls(tomlkit.parse(text))

    @property
    def dirty(self) -> bool:
        return self.path is None or self.text != self._saved_text

    @property
    def text(self) -> str:
        return tomlkit.dumps(self.document)

    def raw(self) -> dict[str, Any]:
        return self.document.unwrap()

    def validate(self) -> Project:
        # Model validators inject IDs and fold offcuts, so never pass editable state.
        raw = self.raw()
        if "project" in raw and not isinstance(raw["project"], dict):
            raise ProjectError("project: expected a table")
        return project_from_raw(copy.deepcopy(raw))

    def set_value(self, path: tuple[str | int, ...], value: Any) -> None:
        if not path:
            raise ValueError("a document path is required")
        node: Any = self.document
        for key in path[:-1]:
            node = node[key]
        node[path[-1]] = value

    def remove_value(self, path: tuple[str | int, ...]) -> None:
        if not path:
            raise ValueError("a document path is required")
        node: Any = self.document
        for key in path[:-1]:
            node = node[key]
        if path[-1] in node:
            del node[path[-1]]

    def save(
        self,
        path: Path | None = None,
        *,
        overwrite: bool = False,
        expected_current: bytes | None | object = _UNSET,
    ) -> None:
        """Validate and atomically save, refusing unnoticed external changes."""
        self.validate()
        target = path.expanduser().resolve() if path is not None else self.path
        if target is None:
            raise ValueError("choose a save location")
        same_target = target == self.path
        expected = self._saved_fingerprint if same_target else None
        current = target.read_bytes() if target.exists() else None
        if expected_current is not _UNSET and current != expected_current:
            raise SaveConflictError(f"{target} changed since overwrite confirmation")
        if not overwrite and (
            (same_target and (current is None or _fingerprint(current) != expected))
            or (not same_target and current is not None)
        ):
            raise SaveConflictError(f"{target} already exists or was changed externally")

        payload = self.text.encode("utf-8")
        mode = stat.S_IMODE(target.stat().st_mode) if current is not None else None
        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as temporary:
                temp_path = Path(temporary.name)
                temporary.write(payload)
                temporary.flush()
                os.fsync(temporary.fileno())
            if mode is not None:
                temp_path.chmod(mode)
            # Check again just before replacement; unrelated programs may still race.
            latest = target.read_bytes() if target.exists() else None
            if latest != current:
                raise SaveConflictError(f"{target} changed while saving")
            os.replace(temp_path, target)
            temp_path = None
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)
        self.path = target
        self._saved_fingerprint = _fingerprint(payload)
        self._saved_text = self.text
