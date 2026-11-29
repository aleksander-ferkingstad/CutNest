"""Preview bulk part entry before changing a project."""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from typing import Any

from cutnest.gui.core import coerce_dim
from cutnest.loader import ProjectError
from cutnest.nicegui.document import ProjectDocument
from cutnest.nicegui.workspace import Workspace

FIELDS = ("name", "length", "width", "quantity", "id", "stock", "grain")


@dataclass(frozen=True)
class ImportPreview:
    source: str
    assembly: str
    result: str
    rows: list[dict[str, Any]]
    errors: bool


def parse_table(text: str, delimiter: str) -> tuple[list[str], list[tuple[int, list[str]]]]:
    if delimiter not in (",", "\t"):
        raise ValueError("Choose CSV or tab-separated data.")
    try:
        reader = csv.reader(io.StringIO(text.lstrip("\ufeff")), delimiter=delimiter, strict=True)
        header = next(reader, None)
        if not header or not any(cell.strip() for cell in header):
            raise ValueError("Enter a header row and at least one part.")
        rows = [(reader.line_num, row) for row in reader if row]
    except csv.Error as error:
        raise ValueError(f"Could not parse table: {error}") from error
    if not rows:
        raise ValueError("Enter at least one part below the header.")
    return header, rows


def preview_parts(
    source: str,
    assembly: str,
    header: list[str],
    rows: list[tuple[int, list[str]]],
    mapping: dict[str, int],
) -> ImportPreview:
    if not {"name", "length", "width"} <= mapping.keys():
        raise ValueError("Map the name, length and width columns.")
    if any(
        field not in FIELDS or index < 0 or index >= len(header) for field, index in mapping.items()
    ):
        raise ValueError("A column mapping is invalid.")
    if len(set(mapping.values())) != len(mapping):
        raise ValueError("Map each source column to at most one field.")
    document = ProjectDocument.from_text(source)
    workspace = Workspace(document)
    workspace.validate()
    existing = document.raw()["assembly"].get(assembly)
    if existing is None:
        raise ValueError("The selected assembly no longer exists.")
    ids = {part["id"] for part in existing["parts"] if "id" in part}
    preview = []
    for line, row in rows:
        error = ""
        part: dict[str, Any] = {}
        try:
            if len(row) != len(header):
                raise ValueError(f"Expected {len(header)} columns, got {len(row)}.")
            values = {field: row[index].strip() for field, index in mapping.items()}
            for field in ("name", "length", "width"):
                if not values[field]:
                    raise ValueError(f"Enter {field}.")
            part = {
                "name": values["name"],
                "length": coerce_dim(values["length"]),
                "width": coerce_dim(values["width"]),
                "quantity": 1,
            }
            for field in ("id", "quantity"):
                if values.get(field):
                    try:
                        part[field] = int(values[field])
                    except ValueError as exc:
                        raise ValueError(f"{field} must be an integer.") from exc
            for field in ("stock", "grain"):
                if values.get(field):
                    part[field] = values[field]
            if "id" in part and part["id"] in ids:
                raise ValueError(f"Part ID {part['id']} already exists in this assembly.")
            parts = document.document["assembly"][assembly]["parts"]
            parts.append(part)
            try:
                workspace.validate()
            except ProjectError:
                parts.pop()
                raise
            if "id" in part:
                ids.add(part["id"])
        except (ProjectError, ValueError) as exc:
            error = str(exc)
        preview.append(
            {
                "line": line,
                **{
                    field: row[index].strip() if index < len(row) else ""
                    for field, index in mapping.items()
                },
                "error": error,
            }
        )
    return ImportPreview(
        source, assembly, document.text, preview, any(row["error"] for row in preview)
    )
