"""Private, locked recovery snapshots for committed but unsaved edits."""

from __future__ import annotations

import errno
import json
import os
import tempfile
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import IO

from cutnest.pack.packsolver import user_bin_dir


class RecoveryBusyError(Exception):
    """Another window still owns this draft."""


@dataclass(frozen=True)
class RecoveryRecord:
    id: str
    source: str | None
    updated: str
    text: str


@dataclass(frozen=True)
class RecoveryProblem:
    path: Path
    error: str
    id: str | None


def recovery_dir() -> Path:
    return user_bin_dir().parent / "drafts"


def _lock(file: IO[bytes]) -> None:
    if os.name == "nt":
        import msvcrt

        file.seek(0)
        try:
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as error:
            if error.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise RecoveryBusyError("This draft is open in another window.") from error
            raise
    else:
        import fcntl

        try:
            fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RecoveryBusyError("This draft is open in another window.") from error


def _unlock(file: IO[bytes]) -> None:
    if os.name == "nt":
        import msvcrt

        file.seek(0)
        msvcrt.locking(file.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(file.fileno(), fcntl.LOCK_UN)


class RecoveryLease:
    """An exclusive, process-lifetime claim on one recovery record."""

    def __init__(self, store: RecoveryStore, record_id: str, lock: IO[bytes]) -> None:
        self.store = store
        self.id = record_id
        self._lock_file = lock

    def read(self) -> RecoveryRecord:
        return self.store.read(self.id)

    def write(self, text: str, source: str | None) -> None:
        record = {
            "version": 1,
            "source": source,
            "updated": datetime.now(UTC).isoformat(),
            "text": text,
        }
        temporary: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(dir=self.store.directory, delete=False) as file:
                temporary = Path(file.name)
                file.write(json.dumps(record, ensure_ascii=False).encode("utf-8"))
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, self.store.path(self.id))
            temporary = None
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def clear(self) -> None:
        self.store.path(self.id).unlink(missing_ok=True)

    def close(self) -> None:
        try:
            _unlock(self._lock_file)
        finally:
            self._lock_file.close()


class RecoveryStore:
    """Store recovery snapshots without touching the original project."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory

    def _ensure_directory(self) -> None:
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.directory.is_symlink():
            raise OSError("Recovery directory must not be a symbolic link.")
        if os.name != "nt" and self.directory.stat().st_mode & 0o077:
            raise OSError(f"Recovery directory permissions must be private: {self.directory}")

    def path(self, record_id: str) -> Path:
        if len(record_id) != 32 or any(char not in "0123456789abcdef" for char in record_id):
            raise ValueError("Invalid recovery ID.")
        return self.directory / f"{record_id}.json"

    def claim(self, record_id: str) -> RecoveryLease:
        self._ensure_directory()
        self.path(record_id)
        flags = os.O_RDWR | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(self.directory / f"{record_id}.lock", flags, 0o600)
        file = os.fdopen(descriptor, "a+b")
        try:
            file.seek(0, os.SEEK_END)
            if file.tell() == 0:
                file.write(b"\0")
                file.flush()
            _lock(file)
        except (OSError, RecoveryBusyError):
            file.close()
            raise
        return RecoveryLease(self, record_id, file)

    def create(self) -> RecoveryLease:
        return self.claim(uuid.uuid4().hex)

    def read(self, record_id: str) -> RecoveryRecord:
        path = self.path(record_id)
        if path.is_symlink():
            raise ValueError(f"Recovery file {path} must not be a symbolic link.")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (UnicodeError, json.JSONDecodeError) as error:
            raise ValueError(f"Recovery file {path} is invalid: {error}") from error
        if (
            not isinstance(data, dict)
            or data.get("version") != 1
            or not isinstance(data.get("text"), str)
            or not isinstance(data.get("updated"), str)
            or (data.get("source") is not None and not isinstance(data["source"], str))
        ):
            raise ValueError(f"Recovery file {path} has an invalid format.")
        return RecoveryRecord(record_id, data.get("source"), data["updated"], data["text"])

    def inspect(self) -> tuple[list[RecoveryRecord], list[RecoveryProblem]]:
        if self.directory.is_symlink():
            raise OSError("Recovery directory must not be a symbolic link.")
        if not self.directory.exists():
            return [], []
        self._ensure_directory()
        records: list[RecoveryRecord] = []
        problems: list[RecoveryProblem] = []
        for path in self.directory.glob("*.json"):
            try:
                records.append(self.read(path.stem))
            except FileNotFoundError:
                continue
            except (OSError, ValueError) as error:
                try:
                    self.path(path.stem)
                except ValueError:
                    record_id = None
                else:
                    record_id = path.stem
                problems.append(RecoveryProblem(path, str(error), record_id))
        return (
            sorted(records, key=lambda record: record.updated, reverse=True),
            sorted(problems, key=lambda problem: problem.path.name),
        )

    def list(self) -> list[RecoveryRecord]:
        records, problems = self.inspect()
        if problems:
            problem = problems[0]
            raise ValueError(f"Could not read recovery file {problem.path}: {problem.error}")
        return records
