"""Write per-sheet DXF files for downstream CAM / CNC tools.

One DXF per sheet: most CAM packages (Carbide Create, Fusion 360,
LightBurn, VCarve) expect a single nest per file because each sheet
is its own job at the machine. Combining sheets into one file with
side-by-side layouts is technically possible but forces the operator
to manually split them again, so we don't.

Layer convention (small + stable; users with their own CAM templates
can remap with a one-line script):

* ``SHEET``  — nominal stock outline (raw sheet edge, before squaring).
* ``TRIM``   — usable area after the trim band has been cut off. Only
  emitted when the project actually declares a trim_edge > 0.
* ``PARTS``  — one closed LWPOLYLINE per placed part. CAM software
  picks these up as toolpaths.
* ``LABELS`` — part name + copy number, centred inside each part, so
  the operator can cross-reference the CSV / PDF cut list.

DXF uses a Y-up mathematical coordinate system with the origin at
the bottom-left of the sheet. The packer's model is Y-down with the
origin at the top-left (matching how the PDF prints). The Y flip
happens here, in one place, with the sheet's nominal height.

Unplaced parts are silently omitted — they have no position to write
and the CSV / PDF outputs already record them.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ezdxf import units
from ezdxf.enums import TextEntityAlignment
from ezdxf.filemanagement import new as _new_dxf

from cutnest.model import Project
from cutnest.pack.base import Sheet, Solution

# AutoCAD Color Index (ACI). Picked to read well on both white and
# black CAD backgrounds; the absolute values matter less than the
# fact that the four layers are visually distinguishable.
_COLOR_SHEET = 7  # white-on-dark / black-on-light (auto-contrast)
_COLOR_TRIM = 8  # dark grey
_COLOR_PARTS = 5  # blue
_COLOR_LABELS = 3  # green

_LAYER_SHEET = "SHEET"
_LAYER_TRIM = "TRIM"
_LAYER_PARTS = "PARTS"
_LAYER_LABELS = "LABELS"

# Label text height bounds (mm). Small parts get small text; we clamp
# so the text never disappears entirely on a tiny brace, and never
# grows ludicrously on a 600 x 800 side panel.
_LABEL_MIN_HEIGHT = 4.0
_LABEL_MAX_HEIGHT = 18.0
_LABEL_SCALE = 0.06  # 6% of the part's shorter edge


def write_dxf(solution: Solution, project: Project, path: str | Path) -> list[Path]:
    """Write one DXF per sheet under ``path`` and return the file list.

    ``path`` is treated as a **directory** by default (created if
    missing); each sheet becomes ``sheet-<N>-<stock>.dxf`` inside it.
    If ``path`` instead has a ``.dxf`` suffix, its parent is used as
    the directory and its stem as the filename prefix — so
    ``out/job.dxf`` produces ``out/job-sheet-1-plywood-18mm.dxf``
    etc. This lets callers pick "one folder per job" or "one prefix
    per job" without a second flag.

    Returns the list of paths actually written (one per sheet in
    solution order).
    """
    project_units = project.project.units
    target = Path(path)

    if target.suffix.lower() == ".dxf":
        out_dir = target.parent if str(target.parent) else Path(".")
        # Keep the "sheet" marker so the filename always reads as
        # "<job>-sheet-<N>-<stock>" — the cutter immediately sees
        # which sheet of the job they're loading.
        prefix = f"{target.stem}-sheet"
    else:
        out_dir = target
        prefix = "sheet"

    out_dir.mkdir(parents=True, exist_ok=True)

    written: list[Path] = []
    for plan_sheet, sheet in enumerate(solution.sheets, start=1):
        # Include the stock id in the filename so a multi-stock job
        # produces obviously different files (plywood-18mm vs
        # hardboard-6mm) even at a glance.
        name = f"{prefix}-{plan_sheet}-{sheet.stock_id}.dxf"
        out_path = out_dir / name
        _write_sheet_dxf(sheet, out_path, project_units)
        written.append(out_path)
    return written


def _write_sheet_dxf(sheet: Sheet, path: Path, project_units: str) -> None:
    doc = _new_dxf(setup=True)
    # Emit geometry in the project's unit so CAM opens it 1:1. Internal mm are
    # scaled to inches when requested; the DXF unit header is set to match.
    inch = project_units == "inch"
    scale = 1.0 / 25.4 if inch else 1.0
    doc.units = units.IN if inch else units.MM

    # Define every layer up front so the file's layer table is
    # predictable even on empty / trim-less sheets — downstream
    # tooling that maps layers to operations doesn't need to handle
    # missing-layer corner cases.
    layers = doc.layers
    layers.add(_LAYER_SHEET, color=_COLOR_SHEET)
    layers.add(_LAYER_TRIM, color=_COLOR_TRIM)
    layers.add(_LAYER_PARTS, color=_COLOR_PARTS)
    layers.add(_LAYER_LABELS, color=_COLOR_LABELS)

    msp = doc.modelspace()
    sheet_l = sheet.nominal_length
    sheet_w = sheet.nominal_width

    # Nominal sheet outline. Anchored at (0, 0); since DXF Y-up and
    # our top-down model both put this rectangle symmetrically about
    # the centre, no flip is needed for the outline itself.
    _rect(msp, 0.0, 0.0, sheet_l * scale, sheet_w * scale, layer=_LAYER_SHEET)

    # Usable-area outline, drawn only if there's a trim band to show.
    trim = sheet.trim_edge
    if trim > 0:
        _rect(
            msp,
            trim * scale,
            trim * scale,
            sheet.length * scale,
            sheet.width * scale,
            layer=_LAYER_TRIM,
        )

    for placement in sheet.placements:
        # Top-left of the placement, in nominal-sheet coordinates.
        x_tl = placement.x + trim
        y_tl_top_down = placement.y + trim
        # Flip to DXF (Y-up, origin bottom-left): the part's bottom
        # edge in DXF sits at (sheet_height - top_edge_top_down - height).
        x_bl = x_tl
        y_bl = sheet_w - y_tl_top_down - placement.width
        _rect(
            msp,
            x_bl * scale,
            y_bl * scale,
            placement.length * scale,
            placement.width * scale,
            layer=_LAYER_PARTS,
        )

        # Label: part name + 1-based copy index so the operator can
        # cross-reference the CSV (`assembly` + `copy` columns).
        inst = placement.instance
        label = f"{inst.part_name} #{inst.assembly_index + 1}"
        short_side = min(placement.length, placement.width)
        height = max(_LABEL_MIN_HEIGHT, min(_LABEL_MAX_HEIGHT, short_side * _LABEL_SCALE)) * scale
        text = msp.add_text(label, dxfattribs={"layer": _LAYER_LABELS, "height": height})
        text.set_placement(
            ((x_bl + placement.length / 2) * scale, (y_bl + placement.width / 2) * scale),
            align=TextEntityAlignment.MIDDLE_CENTER,
        )

    doc.saveas(path)


def _rect(msp: Any, x: float, y: float, length: float, width: float, *, layer: str) -> None:
    """Add a closed LWPOLYLINE rectangle at (x, y) with the given size.

    ``length`` is the horizontal extent, ``width`` is the vertical
    extent — same convention as the rest of the codebase.
    """
    msp.add_lwpolyline(
        [
            (x, y),
            (x + length, y),
            (x + length, y + width),
            (x, y + width),
        ],
        close=True,
        dxfattribs={"layer": layer},
    )
