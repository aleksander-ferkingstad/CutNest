"""Export an immutable solution snapshot to a single selected file."""

from __future__ import annotations

import os
import tempfile
import zipfile
from pathlib import Path
from typing import Literal

from cutnest.export.csv import write_csv
from cutnest.export.dxf import write_dxf
from cutnest.nicegui.document import SaveConflictError
from cutnest.nicegui.solve import RunResult
from cutnest.render.pdf import render_pdf

ExportKind = Literal["pdf", "csv", "dxf"]


def export_result(
    result: RunResult, path: Path, kind: ExportKind, *, expected: bytes | None
) -> Path:
    """Create the export before replacing the destination, checking for races."""
    path = path.expanduser().resolve()
    with tempfile.TemporaryDirectory(dir=path.parent) as directory:
        temporary = Path(directory) / f"export.{kind if kind != 'dxf' else 'zip'}"
        if kind == "pdf":
            render_pdf(result.solution, result.project, temporary)
        elif kind == "csv":
            write_csv(result.solution, result.project, temporary)
        elif kind == "dxf":
            files = write_dxf(result.solution, result.project, Path(directory) / "dxf")
            with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                for file in files:
                    archive.write(file, arcname=file.name)
        else:
            raise ValueError(f"unknown export type: {kind}")
        current = path.read_bytes() if path.exists() else None
        if current != expected:
            raise SaveConflictError(f"{path} changed while preparing the export")
        os.replace(temporary, path)
    return path
