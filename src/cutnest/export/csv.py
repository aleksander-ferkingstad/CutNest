"""Write a per-part CSV cut list for downstream tools.

The CSV is one row per placed part, plus tail rows for any unplaced
parts so the file is a complete record of the run. Rows are ordered
``(stock, sheet, y, x)`` so they read top-down, left-to-right on each
sheet — exactly how a cutter would walk the layout. Coordinates are
in the project's units relative to the **nominal** sheet origin (top-left,
trim band included), matching the PDF drawing.

Intentionally simple, hand-readable schema: no embedded JSON, no
multi-line cells, integer values wherever possible. The columns are
stable enough that the CSV can be imported into Excel / Google
Sheets, diffed line-by-line, or fed into a CAM script without a
parser library.
"""

from __future__ import annotations

import csv
from collections.abc import Iterator
from pathlib import Path

from cutnest.expand import PartInstance
from cutnest.model import Project
from cutnest.pack.base import Solution
from cutnest.units import from_mm, length_suffix

# Column order is part of the file's contract. Add new columns at the end so
# downstream consumers that index by position keep working. Dimension columns
# are suffixed with the project's unit (``_mm`` / ``_in``); values are written
# in that unit, preserving fractional coordinates and dimensions.
_BASE_COLUMNS: tuple[str, ...] = ("sheet", "stock", "assembly", "copy", "part_id", "part_name")


def _columns(units: str) -> tuple[str, ...]:
    s = length_suffix(units)
    return (
        *_BASE_COLUMNS,
        f"x_{s}",
        f"y_{s}",
        f"length_{s}",
        f"width_{s}",
        "rotated",
        f"native_length_{s}",
        f"native_width_{s}",
        "grain",
        "plan_sheet",
    )


# The millimetre column contract (the default). Inch projects use `_in` columns.
COLUMNS: tuple[str, ...] = _columns("mm")


def write_csv(solution: Solution, project: Project, path: str | Path) -> Path:
    """Write the solution's per-part cut list to ``path`` and return it.

    Coordinates include the sheet's trim-edge offset so x / y are absolute on
    the nominal sheet (i.e. they match the numbers a cutter would mark with a
    tape measure from the sheet's top-left corner before squaring it), and are
    written in the project's unit (``[project].units``).
    """
    units = project.project.units
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)

    with out.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(_columns(units))
        writer.writerows(_iter_placed_rows(solution, units))
        writer.writerows(_iter_unplaced_rows(solution, units))

    return out


def _cell(v: float | None, units: str) -> str:
    if v is None:
        return ""
    value = from_mm(v, units)
    if value == 0:
        return "0"
    text = str(value)
    return text[:-2] if text.endswith(".0") else text


def _fmt_bool(v: bool) -> str:
    # Use TRUE/FALSE so Excel/Sheets auto-detect as boolean rather
    # than as the strings "true"/"false".
    return "TRUE" if v else "FALSE"


def _instance_tail(inst: PartInstance, units: str) -> tuple[str, str, str, str, str, str, str]:
    """Fields that come from the `PartInstance` itself, identical for
    placed and unplaced rows."""
    return (
        inst.assembly_id,
        str(inst.assembly_index + 1),
        "" if inst.part_id is None else str(inst.part_id),
        inst.part_name,
        # native dimensions live on the instance regardless of placement.
        _cell(inst.length, units),
        _cell(inst.width, units),
        inst.grain or "",
    )


def _iter_placed_rows(solution: Solution, units: str) -> Iterator[tuple[str, ...]]:
    for plan_sheet, sheet in enumerate(solution.sheets, start=1):
        trim = sheet.trim_edge
        # Sort placements top-down, left-to-right for natural reading.
        for placement in sorted(sheet.placements, key=lambda p: (p.y, p.x)):
            inst = placement.instance
            assembly, copy, part_id, part_name, native_l, native_w, grain = _instance_tail(
                inst, units
            )
            yield (
                str(sheet.index + 1),
                sheet.stock_id,
                assembly,
                copy,
                part_id,
                part_name,
                _cell(placement.x + trim, units),
                _cell(placement.y + trim, units),
                _cell(placement.length, units),
                _cell(placement.width, units),
                _fmt_bool(placement.rotated),
                native_l,
                native_w,
                grain,
                str(plan_sheet),
            )


def _iter_unplaced_rows(solution: Solution, units: str) -> Iterator[tuple[str, ...]]:
    for inst in solution.unplaced:
        assembly, copy, part_id, part_name, native_l, native_w, grain = _instance_tail(inst, units)
        yield (
            "unplaced",
            inst.material,
            assembly,
            copy,
            part_id,
            part_name,
            "",
            "",
            "",
            "",
            "",
            native_l,
            native_w,
            grain,
            "unplaced",
        )
