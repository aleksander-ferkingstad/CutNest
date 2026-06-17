"""Write a per-part CSV cut list for downstream tools.

The CSV is one row per placed part, plus tail rows for any unplaced
parts so the file is a complete record of the run. Rows are ordered
``(stock, sheet, y, x)`` so they read top-down, left-to-right on each
sheet — exactly how a cutter would walk the layout. Coordinates are
in millimetres relative to the **nominal** sheet origin (top-left,
trim band included), matching what the PDF prints.

Intentionally simple, hand-readable schema: no embedded JSON, no
multi-line cells, integer mm wherever possible. The columns are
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

# Column order is part of the file's contract. Add new columns at the
# end so downstream consumers that index by position keep working.
COLUMNS: tuple[str, ...] = (
    "sheet",
    "stock",
    "assembly",
    "copy",
    "part_id",
    "part_name",
    "x_mm",
    "y_mm",
    "length_mm",
    "width_mm",
    "rotated",
    "native_length_mm",
    "native_width_mm",
    "grain",
)


def write_csv(solution: Solution, project: Project, path: str | Path) -> Path:
    """Write the solution's per-part cut list to ``path`` and return it.

    Coordinates include the sheet's trim-edge offset so x / y are
    absolute on the nominal sheet (i.e. they match the numbers a
    cutter would mark with a tape measure from the sheet's top-left
    corner before squaring it).

    ``project`` is reserved for future per-row enrichment (e.g.
    pulling in stock thickness or per-assembly notes) and currently
    only used to keep the writer's signature symmetric with
    ``render_pdf``.
    """
    del project  # currently unused; see docstring
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)

    with out.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(COLUMNS)
        writer.writerows(_iter_placed_rows(solution))
        writer.writerows(_iter_unplaced_rows(solution))

    return out


def _fmt_int(v: float | int | None) -> str:
    if v is None:
        return ""
    return f"{round(v)}"


def _fmt_bool(v: bool) -> str:
    # Use TRUE/FALSE so Excel/Sheets auto-detect as boolean rather
    # than as the strings "true"/"false".
    return "TRUE" if v else "FALSE"


def _instance_tail(inst: PartInstance) -> tuple[str, str, str, str, str, str, str]:
    """Fields that come from the `PartInstance` itself, identical for
    placed and unplaced rows."""
    return (
        inst.assembly_id,
        str(inst.assembly_index + 1),
        "" if inst.part_id is None else str(inst.part_id),
        inst.part_name,
        # native dimensions live on the instance regardless of placement.
        _fmt_int(inst.length),
        _fmt_int(inst.width),
        inst.grain or "",
    )


def _iter_placed_rows(solution: Solution) -> Iterator[tuple[str, ...]]:
    for sheet in solution.sheets:
        trim = sheet.trim_edge
        # Sort placements top-down, left-to-right for natural reading.
        for placement in sorted(sheet.placements, key=lambda p: (p.y, p.x)):
            inst = placement.instance
            assembly, copy, part_id, part_name, native_l, native_w, grain = _instance_tail(inst)
            yield (
                str(sheet.index + 1),
                sheet.stock_id,
                assembly,
                copy,
                part_id,
                part_name,
                _fmt_int(placement.x + trim),
                _fmt_int(placement.y + trim),
                _fmt_int(placement.length),
                _fmt_int(placement.width),
                _fmt_bool(placement.rotated),
                native_l,
                native_w,
                grain,
            )


def _iter_unplaced_rows(solution: Solution) -> Iterator[tuple[str, ...]]:
    for inst in solution.unplaced:
        assembly, copy, part_id, part_name, native_l, native_w, grain = _instance_tail(inst)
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
        )
