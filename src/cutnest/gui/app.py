"""Streamlit GUI for CutNest — a form-driven front end for non-coders.

Mirrors the `cutlist.toml` schema as custom editable grids (stock, offcuts,
assemblies & parts, params) plus plain controls for project/options, then shows
the cutting plan inline. Works in millimetres or inches; the project is
normalised to mm for solving, so files round-trip with the `cutnest` CLI.

The grids are built from individual input widgets (not `st.data_editor`) so a
single click edits a cell, Tab moves to the next field, and each row has its own
delete button alongside a dedicated add button.

Launch with `cutnest-gui` (optionally `cutnest-gui path/to/project.toml`, which
opens that file and auto-saves edits back to it), or
`streamlit run .../gui/app.py`.
"""

from __future__ import annotations

import hashlib
import io
import json
import subprocess
import sys
import tempfile
import tomllib
import warnings
import zipfile
from collections import Counter
from copy import deepcopy
from pathlib import Path
from typing import Any

import streamlit as st
import streamlit.components.v1 as components
from matplotlib import rc_context
from matplotlib.figure import Figure
from tomlkit.exceptions import TOMLKitError

from cutnest.export.csv import write_csv
from cutnest.export.dxf import write_dxf
from cutnest.gui.core import (
    EngineUnavailable,
    coerce_dim,
    optimize_settings,
    project_from_raw,
    raw_to_toml,
    rows_to_table,
    solve,
    update_project_toml,
)
from cutnest.loader import ProjectError
from cutnest.model import Options, Project, migrate_assembly_stock
from cutnest.pack.base import Sheet, Solution
from cutnest.pack.cut_metrics import estimate_manual_cut_metrics
from cutnest.pack.cut_tree import (
    NonGuillotinableError,
    recoverable_offcuts_per_sheet,
)
from cutnest.pack.metrics import (
    banding_bom,
    reusable_cost_savings,
    total_cuts_count,
    total_reusable_offcut_area,
)
from cutnest.pack.refine import leftovers, useful_leftovers
from cutnest.render.pdf import (
    _assembly_letter_map,
    _format_setting_sheet,
    part_label,
    render_figures,
    render_pdf,
)
from cutnest.units import (
    MM_PER_INCH,
    fmt_area,
    fmt_dims,
    fmt_length,
    fmt_run_meters,
    from_mm,
    length_suffix,
    parse_measure,
)

GRAIN_CHOICES = ["", "length", "width"]
PROTOTYPE_FILL_LABELS = {
    True: "Fill gaps with other parts",
    False: "Prototype parts only",
}
EDGE_OPTIONS = ["top", "bottom", "left", "right"]
UNIT_LABELS = {"mm": "Millimetres (mm)", "inch": "Inches (in)"}
SETUP_VIEW = "📐 Setup"
RESULTS_VIEW = "📊 Results"
# Grid columns holding physical lengths — converted when the unit toggle flips
# (mirrors cutnest.units._DIMENSION_KEYS for the GUI's editable state).
_GRID_NUM_DIMS = {
    "g_stock": ("length", "width", "thickness"),
    "g_offcut": ("length", "width", "thickness"),
    "g_param": ("value", "min", "max", "step"),
}
_PART_DIMS = ("length", "width")  # text columns: may also hold "param.<id>"
_WORK_LENGTH_KEYS = frozenset(
    {
        "rail_length",
        "rail_overhang",
        "awkward_short_side",
        "awkward_long_side",
        "mitre_capacity",
        "max_cut_span",
        "max_piece_long_side",
        "max_piece_short_side",
    }
)
_OPT_DIM_KEYS = (
    "opt_kerf",
    "opt_part_spacing",
    "opt_trim_edge",
    "opt_min_reusable_side",
    "opt_max_reusable_side",
)
_GRID_KEYS = ("g_stock", "g_offcut", "g_param", "g_asm")  # + g_parts__<aid>


# --- unit conversion (display only; solving always normalises to mm) --------
def _conv_num(value: float, old: str, new: str) -> float:
    mm = value * MM_PER_INCH if old == "inch" else float(value)
    # mm to 2 dp (0.01 mm is below saw tolerance), inches to 4 dp; keeps
    # mm<->inch<->mm round-trips from drifting (2440 -> 96.063 -> 2440.0).
    return round(mm / MM_PER_INCH, 4) if new == "inch" else round(mm, 2)


def _fmt_num(value: float) -> str:
    """A compact string for a text dimension cell ("600", "23.622")."""
    return f"{value:.4f}".rstrip("0").rstrip(".")


def _conv_text_cell(s: Any, old: str, new: str) -> Any:
    """Convert a dimension text cell, leaving parameter references unchanged."""
    text = str(s).strip()
    if not text or text.startswith("param."):
        return s
    try:
        return _fmt_num(_conv_num(parse_measure(text), old, new))
    except (ValueError, ZeroDivisionError):
        return s


def _num_or_none(value: Any) -> float | None:
    """Parse an optional numeric cell ('' -> None, else float, else None)."""
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


# --- default / blank state --------------------------------------------------
def _blank_stock() -> list[dict]:
    return [
        {
            "id": "ply18",
            "material": "plywood",
            "length": 2440.0,
            "width": 1220.0,
            "thickness": 18.0,
            "quantity": 10,
            "grain": "",
            "cost": "",
        }
    ]


def _blank_parts() -> list[dict]:
    return [
        {
            "name": "side",
            "length": "600",
            "width": "300",
            "quantity": 2,
            "stock": "plywood",
            "grain": "",
            "banding": [],
        }
    ]


def _default_options() -> dict[str, Any]:
    o = Options().model_dump(exclude={"work"})
    o["max_reusable_side"] = 0.0  # GUI sentinel: 0 = no cap (-> None)
    return o


def _next_uid() -> int:
    ss = st.session_state
    ss["_uid_seq"] = ss.get("_uid_seq", 0) + 1
    return ss["_uid_seq"]


def _with_uids(rows: list[dict]) -> list[dict]:
    return [{**r, "_uid": _next_uid()} for r in rows]


def _init_state() -> None:
    """Seed every session_state key exactly once."""
    ss = st.session_state
    ss.setdefault("_uid_seq", 0)
    ss.setdefault("pname", "My project")
    ss.setdefault("units", "mm")
    ss.setdefault("band_thickness", 0.0)
    ss.setdefault("source_banding", {})
    if "g_stock" not in ss:
        ss["g_stock"] = _with_uids(_blank_stock())
    ss.setdefault("g_offcut", [])
    ss.setdefault("g_param", [])
    if "g_asm" not in ss:
        ss["g_asm"] = _with_uids(
            [{"id": "cabinet", "quantity": 1, "prototype": False, "enabled": True}]
        )
        ss["g_parts__cabinet"] = _with_uids(_blank_parts())
    for field, val in _default_options().items():
        ss.setdefault(f"opt_{field}", val)
    ss.setdefault("run_prototype_fill", True)
    ss.setdefault("run_optimize_settings", False)
    ss.setdefault("view", SETUP_VIEW)
    ss.setdefault("pending_solve", False)


def _persist_settings() -> None:
    """Keep solver/run settings when the Setup view isn't rendered: Streamlit
    drops a widget's state after a run that doesn't draw it (e.g. on Results),
    which would silently reset them before the solve. Re-assigning detaches the
    values from widget cleanup."""
    ss = st.session_state
    for key in [k for k in ss if isinstance(k, str) and k.startswith(("opt_", "run_"))]:
        ss[key] = ss[key]


# --- load a TOML project into state -----------------------------------------
def _part_store_keys() -> list[str]:
    ids = [(m.get("id") or "").strip() for m in st.session_state.get("g_asm", [])]
    return [f"g_parts__{i}" for i in ids if i]


def _prune_widget_keys() -> None:
    """Drop the per-cell widget keys for every grid so the widgets re-seed from
    the underlying row data on the next run (used after load / unit switch)."""
    ss = st.session_state
    prefixes = tuple(f"{k}~" for k in (*_GRID_KEYS, *_part_store_keys()))
    for k in [k for k in ss if isinstance(k, str) and k.startswith(prefixes)]:
        del ss[k]


def _stock_row(sid: str, s: dict) -> dict:
    return {
        "_original": deepcopy(s),
        "id": sid,
        "material": s.get("material", "unknown"),
        "length": s.get("length"),
        "width": s.get("width"),
        "thickness": s.get("thickness"),
        "quantity": s.get("quantity"),
        "grain": s.get("grain") or "",
        "cost": s.get("cost"),
        "purchase": s.get("purchase", False),
    }


def _offcut_row(oid: str, o: dict) -> dict:
    return {
        "_original": deepcopy(o),
        "id": oid,
        "material": o.get("material", "unknown"),
        "length": o.get("length"),
        "width": o.get("width"),
        "thickness": o.get("thickness"),
        "quantity": o.get("quantity"),
        "cost": o.get("cost"),
    }


def _param_row(pid: str, p: dict) -> dict:
    return {
        "id": pid,
        "value": p.get("value"),
        "min": p.get("min"),
        "max": p.get("max"),
        "step": p.get("step", 5.0),
    }


def _part_row(p: dict) -> dict:
    return {
        "_original": deepcopy(p),
        "name": p.get("name"),
        "length": str(p.get("length")),
        "width": str(p.get("width")),
        "quantity": p.get("quantity"),
        "stock": p.get("stock") or "",
        "grain": p.get("grain") or "",
        "banding": list((p.get("banding") or {}).keys()),
    }


def _load_options_into_state(raw: dict[str, Any]) -> None:
    ss = st.session_state
    opts = _default_options()
    opts.update(raw.get("options", {}))
    if opts.get("max_reusable_side") is None:
        opts["max_reusable_side"] = 0.0
    for field, val in opts.items():
        ss[f"opt_{field}"] = val
    # Calibration has no GUI controls; keep a loaded table in its source units.
    ss["opt_work"] = raw.get("options", {}).get("work")


def _load_raw_into_state(raw: dict[str, Any]) -> None:
    """Populate editable state from a parsed TOML dict (in its own units)."""
    ss = st.session_state
    for key in list(ss):
        if isinstance(key, str) and key.startswith("purchase_sheet__"):
            del ss[key]
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        migrate_assembly_stock(raw)
    notices = [str(w.message) for w in caught]
    if "respect_grain" in raw.get("options", {}):
        notices.append(
            "[options].respect_grain is obsolete and ignored: each part's Grain setting "
            "now decides whether it may rotate."
        )
    if raw.get("options", {}).get("allow_rotation") is False:
        notices.append(
            "[options].allow_rotation is obsolete and ignored: ungrained parts can rotate."
        )
    ss.load_notices = notices
    ss.pname = raw.get("project", {}).get("name", "Imported project")
    ss.units = raw.get("project", {}).get("units", "mm")
    bands = raw.get("banding", {})
    ss.source_banding = deepcopy(bands)
    ss.band_thickness = next((b.get("thickness", 0.0) for b in bands.values()), 0.0) or 0.0

    ss.g_stock = _with_uids([_stock_row(sid, s) for sid, s in raw.get("stock", {}).items()])
    ss.g_offcut = _with_uids([_offcut_row(oid, o) for oid, o in raw.get("offcut", {}).items()])
    ss.g_param = _with_uids([_param_row(pid, p) for pid, p in raw.get("param", {}).items()])

    for k in [k for k in ss if isinstance(k, str) and k.startswith("g_parts__")]:
        del ss[k]
    assemblies = raw.get("assembly", {})
    ss.g_asm = _with_uids(
        [
            {
                "id": aid,
                "quantity": asm.get("quantity", 1),
                "prototype": asm.get("prototype", False),
                "enabled": asm.get("enabled", True),
            }
            for aid, asm in assemblies.items()
        ]
    )
    for aid, asm in assemblies.items():
        ss[f"g_parts__{aid}"] = _with_uids([_part_row(p) for p in asm.get("parts", [])])

    _load_options_into_state(raw)
    _prune_widget_keys()


# --- unit toggle ------------------------------------------------------------
def _switch_units(old: str, new: str) -> None:
    """Convert every dimension field in place from `old` to `new` units, then
    drop the widget keys so the inputs re-seed from the converted values."""
    ss = st.session_state
    for key, cols in _GRID_NUM_DIMS.items():
        for row in ss.get(key, []):
            for c in cols:
                if isinstance(row.get(c), (int, float)):
                    row[c] = _conv_num(row[c], old, new)
    for k in _part_store_keys():
        for row in ss.get(k, []):
            for c in _PART_DIMS:
                row[c] = _conv_text_cell(row.get(c, ""), old, new)
            oversize = row.get("_original", {}).get("oversize")
            if isinstance(oversize, dict):
                for axis in ("length", "width"):
                    if isinstance(oversize.get(axis), (int, float)):
                        oversize[axis] = _conv_num(oversize[axis], old, new)
                    elif isinstance(oversize.get(axis), str):
                        oversize[axis] = _conv_text_cell(oversize[axis], old, new)
            elif isinstance(oversize, (int, float)):
                row["_original"]["oversize"] = _conv_num(oversize, old, new)
            elif isinstance(oversize, str):
                row["_original"]["oversize"] = _conv_text_cell(oversize, old, new)
    for ok in _OPT_DIM_KEYS:
        if isinstance(ss.get(ok), (int, float)):
            ss[ok] = _conv_num(ss[ok], old, new)
    work = ss.get("opt_work")
    if isinstance(work, dict):
        converted = {}
        for key, value in work.items():
            if key == "tools" and isinstance(value, dict):
                converted[key] = {
                    name: {
                        profile_key: _conv_num(profile_value, old, new)
                        if profile_key in _WORK_LENGTH_KEYS
                        and isinstance(profile_value, (int, float))
                        else profile_value
                        for profile_key, profile_value in profile.items()
                    }
                    for name, profile in value.items()
                }
            else:
                converted[key] = (
                    _conv_num(value, old, new)
                    if key in _WORK_LENGTH_KEYS and isinstance(value, (int, float))
                    else value
                )
        ss["opt_work"] = converted
    if isinstance(ss.get("band_thickness"), (int, float)) and ss["band_thickness"]:
        ss["band_thickness"] = _conv_num(ss["band_thickness"], old, new)
    for band in ss.source_banding.values():
        if isinstance(band.get("thickness"), (int, float)):
            band["thickness"] = _conv_num(band["thickness"], old, new)
    ss.units = new
    _prune_widget_keys()


# --- assemble a TOML-shaped dict from state ---------------------------------
def _opt(value: Any) -> Any:
    if isinstance(value, str) and not value.strip():
        return None
    return value


def _parts_from_rows(rows: list[dict[str, Any]], band_id: str | None) -> list[dict[str, Any]]:
    parts = []
    for p in rows:
        name = (p.get("name") or "").strip()
        if not name:
            continue
        original = p.get("_original") or {}
        part = {
            **original,
            "name": name,
            "length": coerce_dim(p.get("length")),
            "width": coerce_dim(p.get("width")),
            "quantity": p.get("quantity"),
            "stock": _opt(p.get("stock")),
            "grain": _opt(p.get("grain")),
        }
        edges = p.get("banding") or []
        if band_id and edges:
            original_edges = original.get("banding") or {}
            part["banding"] = {edge: original_edges.get(edge, band_id) for edge in edges}
        else:
            part.pop("banding", None)
        parts.append(part)
    return parts


def _options_from_state() -> dict[str, Any]:
    ss = st.session_state
    out = {f: ss.get(f"opt_{f}") for f in _default_options() if f != "max_reusable_side"}
    cap = ss.get("opt_max_reusable_side") or 0.0
    out["max_reusable_side"] = cap if cap > 0 else None
    if ss.get("opt_work"):
        out["work"] = ss["opt_work"]
    return out


def _assemble_raw() -> dict[str, Any]:
    ss = st.session_state
    band_thickness = ss.get("band_thickness", 0.0) or 0.0
    bands = deepcopy(ss.source_banding)
    band_id = next(iter(bands), "edgeband") if band_thickness > 0 else None
    if band_id and not bands:
        bands[band_id] = {"thickness": band_thickness, "name": "edge band"}
    elif band_id and bands[band_id].get("thickness") != band_thickness:
        for band in bands.values():
            band["thickness"] = band_thickness

    raw: dict[str, Any] = {
        "project": {"name": ss.pname, "units": ss.units},
        "options": _options_from_state(),
        "stock": rows_to_table(
            ss.g_stock,
            lambda r: {
                **r.get("_original", {}),
                "material": r.get("material") or "unknown",
                "length": r.get("length"),
                "width": r.get("width"),
                "thickness": r.get("thickness"),
                "quantity": r.get("quantity"),
                "grain": _opt(r.get("grain")),
                "cost": _num_or_none(r.get("cost")),
                "purchase": bool(r.get("purchase")),
            },
        ),
        "assembly": {
            aid: {
                "quantity": meta.get("quantity", 1),
                "prototype": meta.get("prototype", False),
                "enabled": meta.get("enabled", True),
                "parts": _parts_from_rows(ss.get(f"g_parts__{aid}", []), band_id),
            }
            for meta in ss.g_asm
            if (aid := (meta.get("id") or "").strip())
        },
    }
    offcut = rows_to_table(
        ss.g_offcut,
        lambda r: {
            **r.get("_original", {}),
            "material": r.get("material") or "unknown",
            "length": r.get("length"),
            "width": r.get("width"),
            "thickness": r.get("thickness"),
            "quantity": r.get("quantity"),
            "cost": _num_or_none(r.get("cost")),
        },
    )
    if offcut:
        raw["offcut"] = offcut
    param = rows_to_table(
        ss.g_param,
        lambda r: {
            "value": r.get("value"),
            "min": r.get("min"),
            "max": r.get("max"),
            "step": r.get("step", 5.0),
        },
    )
    if param:
        raw["param"] = param
    # A single global band, applied to whichever edges each part selected.
    if band_id and bands:
        raw["banding"] = bands
    return raw


# --- custom editable grid ---------------------------------------------------
def _init_cell(col: dict, row: dict) -> Any:
    v = row.get(col["key"])
    kind = col["kind"]
    if kind == "num":
        return float(v) if isinstance(v, (int, float)) else 0.0
    if kind == "int":
        return int(v) if isinstance(v, (int, float)) else 1
    if kind == "check":
        return bool(v)
    if kind == "multiselect":
        return list(v) if isinstance(v, list) else []
    if kind == "select":
        return v if v in col["options"] else col["options"][0]
    if kind == "material":
        # A missing key (new row) takes the default; a blank stays blank so the
        # cell shows as unset instead of silently picking a material.
        return col.get("default", "") if v is None else str(v)
    return "" if v is None else str(v)


def _cell_widget(col: dict, wk: str) -> None:
    kind = col["kind"]
    label = col["label"]
    if kind == "num":
        st.number_input(
            label,
            min_value=col.get("min", 0.0),
            step=col.get("step", 1.0),
            key=wk,
            label_visibility="collapsed",
        )
    elif kind == "int":
        st.number_input(
            label, min_value=col.get("min", 1), step=1, key=wk, label_visibility="collapsed"
        )
    elif kind == "check":
        st.checkbox(label, key=wk, label_visibility="collapsed")
    elif kind == "select":
        st.selectbox(
            label,
            col["options"],
            format_func=col.get("fmt", str),
            key=wk,
            label_visibility="collapsed",
        )
    elif kind == "material":
        options = list(col["options"])
        current = st.session_state.get(wk, "")
        if current not in options:
            options.append(current)  # keep blank/unknown values visible, never swap them
        st.selectbox(label, options, format_func=col["fmt"], key=wk, label_visibility="collapsed")
    elif kind == "multiselect":
        st.multiselect(
            label, col["options"], placeholder="none", key=wk, label_visibility="collapsed"
        )
    else:  # text
        st.text_input(
            label, placeholder=col.get("placeholder", ""), key=wk, label_visibility="collapsed"
        )


def custom_grid(state_key: str, columns: list[dict], *, add_label: str) -> list[dict]:
    """A spreadsheet-style editor built from plain widgets: single-click to edit,
    Tab between fields, a 🗑 button per row and a dedicated add button. Rows carry
    a stable ``_uid`` so widget keys survive add/delete without mis-mapping."""
    ss = st.session_state
    rows: list[dict] = ss.setdefault(state_key, [])
    widths = [c["w"] for c in columns] + [0.45]

    with st.container(border=True):
        head = st.columns(widths, vertical_alignment="bottom")
        for col, hc in zip(columns, head, strict=False):
            hc.caption(col["label"])
        for row in rows:
            uid = row["_uid"]
            cells = st.columns(widths, vertical_alignment="center")
            for col, cc in zip(columns, cells, strict=False):
                wk = f"{state_key}~{uid}~{col['key']}"
                if wk not in ss:
                    ss[wk] = _init_cell(col, row)
                with cc:
                    _cell_widget(col, wk)
                row[col["key"]] = ss[wk]
            if cells[-1].button("🗑", key=f"{state_key}~del~{uid}", help="Delete this row"):
                ss[state_key] = [r for r in rows if r["_uid"] != uid]
                st.rerun()
        if st.button(add_label, key=f"{state_key}~add"):
            last = rows[-1] if rows else {}
            rows.append(
                {
                    "_uid": _next_uid(),
                    **{c["key"]: _init_cell(c, last if c.get("inherit") else {}) for c in columns},
                }
            )
            st.rerun()
    return rows


def _txt(key: str, label: str, w: float, **kw: Any) -> dict:
    return {"key": key, "label": label, "kind": "text", "w": w, **kw}


def _numc(key: str, label: str, w: float = 1.0, **kw: Any) -> dict:
    return {"key": key, "label": label, "kind": "num", "w": w, **kw}


def _stock_materials() -> dict[str, str]:
    """Stock materials in grid order, mapped to a dropdown label with thickness."""
    ss = st.session_state
    suf = length_suffix(ss.units)
    thicknesses: dict[str, list[str]] = {}
    for row in ss.get("g_stock", []):
        mat = (row.get("material") or "").strip()
        if not mat or row.get("_original", {}).get("is_offcut"):
            continue
        found = thicknesses.setdefault(mat, [])
        t = row.get("thickness")
        if isinstance(t, (int, float)) and (text := _fmt_num(t)) not in found:
            found.append(text)
    return {
        mat: f"{mat} — {' / '.join(ts)} {suf}" if ts else mat for mat, ts in thicknesses.items()
    }


def _material_col(key: str, label: str, w: float, materials: dict[str, str], **kw: Any) -> dict:
    def fmt(value: str) -> str:
        if not value:
            return "⚠ choose material"
        if value in materials:
            return materials[value]
        if all(m.strip() in materials for m in value.split("|") if m.strip()):
            return value
        return f"⚠ {value} (not in stock)"

    return {
        "key": key,
        "label": label,
        "kind": "material",
        "options": list(materials),
        "default": next(iter(materials), ""),
        "fmt": fmt,
        "w": w,
        **kw,
    }


# --- setup tab --------------------------------------------------------------
def _render_setup() -> None:
    ss = st.session_state
    suf = length_suffix(ss.units)
    for notice in ss.get("load_notices", []):
        st.info(notice)
    ss.pname = st.text_input("Project name", value=ss.pname)
    _render_banding(suf)

    with st.expander("Tunable dimensions / params (optional)"):
        st.caption(
            "Reference these from a part's length/width as `param.<id>`; "
            "`cutnest --optimize-params` searches them."
        )
        custom_grid(
            "g_param",
            [
                _txt("id", "ID", 1.2),
                _numc("value", f"Nominal ({suf})"),
                _numc("min", f"Min ({suf})"),
                _numc("max", f"Max ({suf})"),
                _numc("step", f"Step ({suf})"),
            ],
            add_label="+ Add param",
        )

    save_status = st.container()

    _render_options(suf)

    st.subheader("Stock")
    st.caption(
        "Sheet material the saw draws from. `material` groups the sheets a part may use. "
        "Qty is the number on hand; enter 0 when sheets must be bought."
    )
    custom_grid(
        "g_stock",
        [
            _txt("id", "ID", 1.1),
            _txt("material", "Material", 1.3),
            _numc("length", f"Length ({suf})"),
            _numc("width", f"Width ({suf})"),
            _numc("thickness", f"Thick ({suf})"),
            {"key": "quantity", "label": "Qty", "kind": "int", "w": 0.7, "min": 0},
            {
                "key": "grain",
                "label": "Grain",
                "kind": "select",
                "options": GRAIN_CHOICES,
                "w": 1.0,
            },
            _txt("cost", "Cost/sheet", 1.0, placeholder="—"),
        ],
        add_label="+ Add stock",
    )
    materials = _stock_materials()
    _render_purchase_sheets(materials, suf)

    with st.expander("Reclaimed offcuts (optional) — free scrap fed back as stock"):
        st.caption(
            "Choose the same material as the full sheets. The optimizer automatically "
            "uses matching offcuts and sheets for each part."
        )
        custom_grid(
            "g_offcut",
            [
                _txt("id", "ID", 1.1),
                _material_col("material", "Material", 1.3, materials),
                _numc("length", f"Length ({suf})"),
                _numc("width", f"Width ({suf})"),
                _numc("thickness", f"Thick ({suf})"),
                {"key": "quantity", "label": "Qty", "kind": "int", "w": 0.7, "min": 0},
                _txt("cost", "Cost", 1.0, placeholder="—"),
            ],
            add_label="+ Add offcut",
        )

    _render_assemblies(suf, materials)

    with save_status:
        try:
            _auto_save(raw_to_toml(_assemble_raw()))
        except (TypeError, ValueError, TOMLKitError) as e:
            st.error(f"Auto-save unavailable: {e}")


def _render_purchase_sheets(materials: dict[str, str], suf: str) -> None:
    ss = st.session_state
    st.caption(
        "For each material, choose the full sheet to buy if the available stock is insufficient. "
        "Parts can use any matching sheet or offcut."
    )
    for material, label in materials.items():
        rows = [
            row
            for row in ss.g_stock
            if (row.get("material") or "").strip() == material
            and (row.get("id") or "").strip()
            and not row.get("_original", {}).get("is_offcut")
        ]
        if not rows:
            continue
        ids = [row["id"] for row in rows]
        selected = next((row["id"] for row in rows if row.get("purchase")), ids[0])
        key = f"purchase_sheet__{material}"
        if ss.get(key) not in ids:
            ss[key] = selected
        labels = {
            row["id"]: (
                f"{row['id']} — {_fmt_num(row.get('length') or 0)} x "
                f"{_fmt_num(row.get('width') or 0)} {suf}"
            )
            for row in rows
        }
        chosen = st.selectbox(
            f"Purchase sheet for {label}",
            ids,
            key=key,
            format_func=lambda stock_id, labels=labels: labels[stock_id],
            help="Additional sheets will use this stock's size, grain and price.",
        )
        for row in rows:
            row["purchase"] = row["id"] == chosen


def _duplicate_assembly(aid: str) -> None:
    """Copy assembly ``aid`` (settings and parts) under a fresh ``<aid>-copy`` id."""
    ss = st.session_state
    taken = {(m.get("id") or "").strip() for m in ss.g_asm}
    new_id, n = f"{aid}-copy", 2
    while new_id in taken:
        new_id, n = f"{aid}-copy-{n}", n + 1
    meta = next(m for m in ss.g_asm if (m.get("id") or "").strip() == aid)
    ss.g_asm.append({**meta, "id": new_id, "_uid": _next_uid()})
    ss[f"g_parts__{new_id}"] = [
        {**deepcopy(row), "banding": list(row.get("banding") or []), "_uid": _next_uid()}
        for row in ss.get(f"g_parts__{aid}", [])
    ]


def _set_assembly_exclusion(uid: int) -> None:
    for row in st.session_state.g_asm:
        if row["_uid"] == uid:
            row["enabled"] = not st.session_state[f"asm_exclude__{uid}"]


def _render_assemblies(suf: str, materials: dict[str, str]) -> None:
    ss = st.session_state
    st.subheader("Assemblies & parts")
    st.caption(
        "An assembly is a group of parts (e.g. one cabinet). Set its quantity and "
        "prototype flag below, then edit its parts in the matching section. "
        "Exclude assemblies to leave them out of the plan without deleting them."
    )
    old_ids = {row["_uid"]: (row.get("id") or "").strip() for row in ss.g_asm}
    asm = _assembly_grid()
    for row in asm:
        old = old_ids[row["_uid"]]
        new = (row.get("id") or "").strip()
        old_key, new_key = f"g_parts__{old}", f"g_parts__{new}"
        other_ids = {
            (other.get("id") or "").strip() for other in asm if other["_uid"] != row["_uid"]
        }
        if old and new and old != new and old_key in ss and new not in other_ids:
            for key in list(ss):
                if isinstance(key, str) and key.startswith((f"{old_key}~", f"{new_key}~")):
                    del ss[key]
            ss[new_key] = ss[old_key]
            del ss[old_key]
    asm_ids = [m["id"] for m in asm if (m.get("id") or "").strip()]
    st.caption(
        "Length/width accept a number, a fraction (e.g. `23 1/2` in inch mode) "
        "or a `param.<id>` reference. Grain locks a part to the sheet grain; "
        "leave it at 'any' to let it rotate. 'Banded edges' adds edge banding "
        "on the selected sides (set the thickness above)."
    )
    for aid in dict.fromkeys(asm_ids):
        meta = next(row for row in asm if row["id"] == aid)
        enabled = meta.get("enabled", True)
        exclude_key = f"asm_exclude__{meta['_uid']}"
        ss.setdefault(exclude_key, not enabled)
        with st.container(border=True):
            st.markdown(f"#### Assembly: {aid}" + (" — excluded" if not enabled else ""))
            exclude, duplicate = st.columns(2)
            with exclude:
                st.checkbox(
                    "Exclude",
                    key=exclude_key,
                    on_change=_set_assembly_exclusion,
                    args=(meta["_uid"],),
                    help="Leave this assembly out of the cutting plan. Its parts and settings "
                    "stay saved and editable. Uncheck to include it again.",
                )
            with duplicate:
                st.button(
                    "⧉ Duplicate",
                    key=f"asm_duplicate__{aid}",
                    on_click=_duplicate_assembly,
                    args=(aid,),
                    help="Copy this assembly and its parts under a new id.",
                )
            custom_grid(
                f"g_parts__{aid}",
                [
                    _txt("name", "Name", 1.4),
                    _txt("length", f"Length ({suf})", 1.0),
                    _txt("width", f"Width ({suf})", 1.0),
                    {"key": "quantity", "label": "Qty", "kind": "int", "w": 0.7},
                    _material_col("stock", "Material", 1.6, materials, inherit=True),
                    {
                        "key": "grain",
                        "label": "Grain",
                        "kind": "select",
                        "options": GRAIN_CHOICES,
                        "fmt": lambda g: g or "any",
                        "w": 0.9,
                    },
                    {
                        "key": "banding",
                        "label": "Banded edges",
                        "kind": "multiselect",
                        "options": EDGE_OPTIONS,
                        "w": 1.8,
                    },
                ],
                add_label="+ Add part",
            )


def _assembly_grid() -> list[dict]:
    return custom_grid(
        "g_asm",
        [
            _txt("id", "ID", 1.3),
            {"key": "quantity", "label": "Qty to build", "kind": "int", "w": 1.0},
            {"key": "prototype", "label": "Prototype?", "kind": "check", "w": 0.9},
        ],
        add_label="+ Add assembly",
    )


def _render_banding(suf: str) -> None:
    ss = st.session_state
    with st.expander("Edge banding"):
        st.caption(
            "One global band glued to whichever part edges you select above. "
            "A banded edge is cut smaller by the band thickness so the part "
            "finishes on size. Set 0 to disable banding."
        )
        ss.band_thickness = st.number_input(
            f"Edge banding thickness ({suf})  ·  0 = off",
            min_value=0.0,
            value=float(ss.get("band_thickness", 0.0) or 0.0),
            step=0.1,
        )


def _render_options(suf: str) -> None:
    with st.expander("Solver options", expanded=True):
        c1, c2 = st.columns(2)
        with c1:
            st.selectbox(
                "Cut method",
                ["guillotine", "free"],
                key="opt_cut_method",
                help="Guillotine uses straight cuts across the whole remaining piece; "
                "free allows shapes to be nested for CNC, laser or similar machines.",
            )
            st.selectbox(
                "Guillotine stages",
                [2, 3],
                key="opt_cut_stages",
                help="Number of alternating cut directions: 2 gives a rip-then-crosscut "
                "layout; 3 allows an extra stage for more flexible layouts. "
                "Ignored for free cutting.",
            )
            st.selectbox(
                "First cut direction",
                ["any", "horizontal", "vertical"],
                key="opt_first_cut",
                help="Choose the direction of the first guillotine cuts, or let the solver "
                "choose. Ignored for free cutting.",
            )
            st.checkbox(
                "Prefer repeatable settings",
                key="opt_prefer_fewer_cuts",
                help="Compare guillotine layouts with the same objective and sheet count and "
                "keep the one with fewer distinct repeat-stop settings, then fewer saw passes. "
                "This runs extra solver searches.",
                disabled=st.session_state.opt_cut_method != "guillotine",
            )
            st.selectbox(
                "Minimize",
                ["sheets", "cost"],
                key="opt_objective",
                help="Sheets minimizes the number of full sheets. Cost minimizes their "
                "total price; it can choose more sheets when those are cheaper. "
                "Cost requires a price for every stock type.",
            )
            st.number_input(
                f"Kerf ({suf})",
                min_value=0.0,
                key="opt_kerf",
                help="Width of material removed by the saw blade or cutting tool.",
            )
            st.number_input(
                f"Part spacing ({suf})",
                min_value=0.0,
                key="opt_part_spacing",
                help="Extra clearance between parts on top of the kerf (CNC tabs / tool radius).",
            )
        with c2:
            st.number_input(
                f"Edge trim ({suf})",
                min_value=0.0,
                key="opt_trim_edge",
                help="Amount trimmed from each edge of a sheet before parts are cut.",
            )
            st.caption(
                "Layouts consolidate gaps where possible. Yield measures part area; "
                "leftover size and piece count describe the remainder separately."
            )
            with st.expander("Offcut accounting (optional)"):
                st.caption(
                    "These filters only affect reusable-scrap and credit estimates, not packing. "
                    "Both at 0 counts all scraps. Blade/spacing slivers are excluded "
                    "from the separate leftover-quality figures."
                )
                st.number_input(
                    f"Min reusable offcut side ({suf})",
                    min_value=0.0,
                    key="opt_min_reusable_side",
                    help="Ignore leftovers narrower than this when estimating reusable scrap.",
                )
                st.number_input(
                    f"Max reusable offcut side ({suf}, 0 = no cap)",
                    min_value=0.0,
                    key="opt_max_reusable_side",
                    help="Optional upper limit for scrap accounting; 0 includes large pieces.",
                )
        st.divider()
        st.caption(
            "Assemblies marked Prototype are automatically packed onto the first sheets. "
            "Parts without grain can rotate; grained parts follow the sheet grain."
        )
        prototype_off = not any(
            row.get("enabled", True)
            and st.session_state.get(f"g_asm~{row['_uid']}~prototype", row.get("prototype"))
            for row in st.session_state.g_asm
        )
        st.radio(
            "First sheets",
            list(PROTOTYPE_FILL_LABELS),
            format_func=PROTOTYPE_FILL_LABELS.get,
            key="run_prototype_fill",
            horizontal=True,
            help="Filling gaps can save sheets by adding other parts. 'Prototype parts only' "
            "keeps the first sheets to one build, so you can cut just those as a test.",
            disabled=prototype_off,
        )


# --- results tab ------------------------------------------------------------
def _fig_svg(fig: Figure) -> str:
    buf = io.StringIO()
    with rc_context({"svg.fonttype": "none"}):
        fig.savefig(buf, format="svg", bbox_inches="tight")
    return buf.getvalue()


def _sheet_dimension_rows(sheet: Sheet, project: Project) -> list[dict[str, str | int]]:
    units = project.project.units
    suffix = length_suffix(units)
    letters = _assembly_letter_map(project)
    prototypes = frozenset(aid for aid, asm in project.assembly.items() if asm.prototype)
    counts = Counter((p.instance, p.length, p.width, p.rotated) for p in sheet.placements)
    return [
        {
            "Label": part_label(inst, letters, prototypes),
            f"Horizontal ({suffix})": _fmt_num(from_mm(length, units)),
            f"Vertical ({suffix})": _fmt_num(from_mm(width, units)),
            "Qty": count,
            "Part": inst.part_name,
            "Copy": f"{inst.assembly_index + 1}/{project.assembly[inst.assembly_id].quantity}",
            "Rotated": "R" if rotated else "",
            "Assembly": inst.assembly_id,
        }
        for (inst, length, width, rotated), count in counts.items()
    ]


def _setting_reference_rows(solution: Solution, project: Project) -> list[dict[str, str]]:
    letters = _assembly_letter_map(project)
    units = project.project.units
    work = estimate_manual_cut_metrics(solution.sheets, kerf=project.options.kerf)
    return [
        {
            "Cut lines": "Vertical / length-axis"
            if batch.axis == "x"
            else "Horizontal / width-axis",
            f"Inferred span ({length_suffix(units)})": _fmt_num(from_mm(batch.dimension, units)),
            "Inferred slice cuts": str(batch.slice_cuts),
            "Use": "Repeated" if batch.slice_cuts > 1 else "One-off",
            "Sheet / part references": "; ".join(
                _format_setting_sheet(sheet, project, letters, include_dimensions=True)
                for sheet in batch.sheets
            ),
        }
        for batch in work.setting_batches
    ]


def _setting_reference(solution: Solution, project: Project) -> None:
    if project.options.cut_method != "guillotine":
        return
    with st.expander("Repeat-stop reference"):
        st.caption(
            "Inferred spans may include kerf, gaps or intermediate blanks: they are "
            "not finished part sizes or dimensions to set on a stop. An 83 mm span "
            "can refer to an 80 mm part plus 3 mm kerf. Bracketed sizes are actual "
            "part cut sizes in native orientation; use the per-sheet table for rotation. "
            "Prepare the required blanks before batching matching part dimensions. "
            "Slice-cut counts use the same estimate, not a verified cut order. "
            "This is not a verified cutting sequence or a count of actual adjustments."
        )
        st.dataframe(_setting_reference_rows(solution, project), hide_index=True, width="stretch")


def _pdf_bytes(solution, project) -> bytes:
    with tempfile.TemporaryDirectory() as td:
        return Path(render_pdf(solution, project, Path(td) / "plan.pdf")).read_bytes()


def _exports(solution, project) -> None:
    c1, c2, c3 = st.columns(3)
    c1.download_button(
        "⬇ PDF plan",
        _pdf_bytes(solution, project),
        file_name="cutting-plan.pdf",
        mime="application/pdf",
        width="stretch",
    )
    with tempfile.TemporaryDirectory() as td:
        csv_path = Path(td) / "cutlist.csv"
        write_csv(solution, project, csv_path)
        c2.download_button(
            "⬇ CSV cut list",
            csv_path.read_bytes(),
            file_name="cutlist.csv",
            mime="text/csv",
            width="stretch",
        )
        dxf_files = write_dxf(solution, project, Path(td) / "dxf")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            for f in dxf_files:
                zf.write(f, arcname=Path(f).name)
        c3.download_button(
            "⬇ DXF (zip)",
            buf.getvalue(),
            file_name="dxf.zip",
            mime="application/zip",
            width="stretch",
        )


def _sheet_breakdown(solution: Solution, project: Project) -> list[tuple[str, str, str]]:
    units = project.project.units
    counts = solution.sheets_per_stock()
    entries = []
    for stock_id in sorted(counts, key=lambda sid: (-project.stock[sid].thickness, sid)):
        stock = project.stock[stock_id]
        thickness = _fmt_num(from_mm(stock.thickness, units))
        label = stock.material
        if stock.is_offcut:
            label += " · reclaimed offcut"
        value = f"{counts[stock_id]}/{stock.quantity} x {thickness} {length_suffix(units)}"
        detail = f"Sheet size: {fmt_dims(stock.length, stock.width, units)}"
        if stock_id != stock.material:
            detail += f" · stock {stock_id}"
        if stock_id in solution.extra_stock:
            detail += f" · short {solution.extra_stock[stock_id]}"
        entries.append((label, value, detail))
    return entries


def _stats_panel(solution, project) -> None:
    u = project.project.units
    stats = solution.stats(stocks=project.stock)
    opts = project.options
    cols = st.columns(4)
    cols[0].metric("Sheets used", stats["sheets_used"])
    cols[1].metric("Parts placed", stats["parts_placed"])
    cols[2].metric("Parts unplaced", stats["parts_unplaced"])
    cols[3].metric(
        "Overall yield",
        f"{stats['total_yield'] * 100:.1f}%",
        help="Part area divided by usable sheet area after edge trim. Consolidating "
        "leftovers does not inflate this percentage.",
    )
    if opts.cut_method == "guillotine":
        scrap = leftovers(solution.sheets, opts)
        substantial = useful_leftovers(scrap, opts)
        quality = st.columns(2)
        largest = substantial.largest
        quality[0].metric(
            "Largest substantial leftover",
            fmt_dims(largest.length, largest.width, u) if largest else "None",
            help="Largest rectangle meeting the substantial-size threshold below, from "
            "the recovered cut tree. Not a guarantee that it fits your next project.",
        )
        quality[1].metric(
            "Substantial leftovers",
            len(substantial.regions),
            help=f"Rectangles with short sides at least "
            f"{fmt_length(opts.min_reusable_side or 100.0, u)} {length_suffix(u)}. "
            "This is a size estimate, not a guarantee they fit your next project.",
        )
        total = sum(sheet.total_area for sheet in solution.sheets)
        if total:
            part_area = sum(sheet.used_area for sheet in solution.sheets)
            substantial_area = sum(region.area for region in substantial.regions)
            all_leftover_area = sum(region.area for region in scrap.regions)
            narrow_area = all_leftover_area - substantial_area
            gaps = max(0.0, total - part_area - all_leftover_area)
            st.caption(
                f"Usable-area balance: parts {part_area / total:.1%} · "
                f"substantial leftovers {substantial_area / total:.1%} · "
                f"narrow leftovers {narrow_area / total:.1%} · "
                f"cutting gaps / slivers {gaps / total:.1%}. "
                "Estimated from the recovered rectangles; edge trim is excluded."
            )

    if solution.extra_stock:
        shortages = ", ".join(
            f"{stock_id}: {count}" for stock_id, count in sorted(solution.extra_stock.items())
        )
        st.warning(f"Additional full sheets needed — {shortages}. Counts show used / available.")

    breakdown = _sheet_breakdown(solution, project)
    if breakdown:
        st.markdown("#### Sheets by stock")
        st.caption("Each count shows sheets used / sheets available.")
        for start in range(0, len(breakdown), 3):
            entries = breakdown[start : start + 3]
            cols = st.columns(len(entries))
            for col, (label, value, detail) in zip(cols, entries, strict=True):
                with col.container(border=True):
                    st.metric(label, value)
                    st.caption(detail)

    extra = st.columns(5)
    if stats.get("total_cost") is not None:
        stock_cost = stats["total_cost"]
        extra[0].metric(
            "Stock cost",
            f"{stock_cost:.2f}",
            help="Value of all stock used, including sheets already on hand.",
        )
        savings = reusable_cost_savings(solution, project.stock, project.options)
        if savings:
            extra[1].metric(
                "Effective cost",
                f"{stock_cost - savings:.2f}",
                delta=f"-{savings:.2f}",
                delta_color="inverse",
                help="after reusable offcuts",
            )
    if opts.cut_method == "guillotine":
        work = estimate_manual_cut_metrics(solution.sheets, kerf=opts.kerf)
        extra[2].metric(
            "Estimated settings",
            work.job_settings,
            help="Distinct inferred slice spans by cut direction, including possible kerf/gaps "
            "and intermediate blanks. Assumes batching across sheets; includes one-off "
            "blank cuts, not just "
            "reused settings. Not the actual number of tool adjustments.",
        )
        extra[3].metric("Total cuts", total_cuts_count(solution, opts))
    try:
        area = total_reusable_offcut_area(solution, opts)
        pieces = sum(
            len(r)
            for _, r in recoverable_offcuts_per_sheet(
                solution.sheets, min_side=opts.min_reusable_side, max_side=opts.max_reusable_side
            )
        )
        if pieces:
            extra[4].metric("Reusable scrap", fmt_area(area, u), help=f"{pieces} piece(s)")
    except NonGuillotinableError:
        pass

    if solution.unplaced:
        st.error(
            f"{len(solution.unplaced)} part(s) could not be placed. Check stock dimensions, "
            "grain, the selected purchase sheet and solver warnings."
        )
    if project.offcut_ids:
        used = sum(1 for s in solution.sheets if s.stock_id in project.offcut_ids)
        avail = sum(project.stock[i].quantity for i in project.offcut_ids)
        st.caption(f"Reclaimed offcuts used: {used} of {avail} piece(s).")

    _by_stock_table(solution, project)
    _banding_table(solution, project, u)


def _by_stock_table(solution, project) -> None:
    agg: dict[str, dict[str, float]] = {}
    for s in solution.sheets:
        a = agg.setdefault(s.stock_id, {"sheets": 0, "used": 0.0, "total": 0.0, "parts": 0})
        a["sheets"] += 1
        a["used"] += s.used_area
        a["total"] += s.total_area
        a["parts"] += len(s.placements)
    if not agg:
        return
    rows = [
        {
            "stock": sid,
            "sheets": f"{int(a['sheets'])}/{project.stock[sid].quantity}",
            "parts": int(a["parts"]),
            "yield": f"{(a['used'] / a['total'] * 100) if a['total'] else 0:.1f}%",
        }
        for sid, a in agg.items()
    ]
    with st.expander("By stock", expanded=True):
        st.dataframe(rows, hide_index=True, width="stretch")


def _banding_table(solution, project, u: str) -> None:
    bands = banding_bom(solution, project.banding)
    if not bands:
        return
    with st.expander("Edge-banding BOM", expanded=True):
        st.dataframe(
            [
                {
                    "band": b.name or b.band_id,
                    "length": fmt_run_meters(b.meters, u),
                    "cost": "" if b.cost is None else f"{b.cost:.2f}",
                }
                for b in bands
            ],
            hide_index=True,
            width="stretch",
        )


def _plan_grid(solution, project) -> None:
    u = project.project.units
    figs = render_figures(solution, project, for_screen=True, include_summary=False)
    n = len(figs)
    st.write("### Cutting plan")
    st.caption(
        "Part dimensions lists readable cut sizes matched to the drawing labels. "
        "Download a sheet as SVG to zoom without losing sharpness."
    )
    ncols = 2
    for start in range(0, n, ncols):
        cols = st.columns(ncols, gap="medium", vertical_alignment="top")
        for j, col in enumerate(cols):
            i = start + j
            if i >= n:
                break
            sheet = solution.sheets[i]
            with col:
                svg = _fig_svg(figs[i])
                st.image(svg, width="stretch")
                st.caption(
                    f"Sheet {i + 1}/{n} · {sheet.stock_id} · "
                    f"{fmt_dims(sheet.nominal_length, sheet.nominal_width, u)} · "
                    f"{len(sheet.placements)} parts · {sheet.yield_fraction * 100:.0f}% yield"
                )
                with st.expander("Part dimensions", expanded=True):
                    st.caption(
                        "Horizontal = top edge; vertical = left edge, as drawn. "
                        "Cut sizes include oversize and edge-banding allowances."
                    )
                    st.dataframe(
                        _sheet_dimension_rows(sheet, project),
                        hide_index=True,
                        width="stretch",
                    )
                st.download_button(
                    "⬇ Sheet SVG",
                    svg,
                    file_name=f"cutting-plan-sheet-{i + 1}.svg",
                    mime="image/svg+xml",
                    key=f"sheet_svg_{i}",
                )


# --- auto-save --------------------------------------------------------------
def _initial_toml_path() -> Path | None:
    for arg in sys.argv[1:]:
        if arg.endswith(".toml"):
            return Path(arg).expanduser().resolve()
    return None


def _online_mode() -> bool:
    return "--online" in sys.argv[1:]


def _auto_save(toml_text: str) -> None:
    """Auto-save the project to its target path whenever the content changes.

    A browser upload never reveals the file's real disk location; a destination
    must be chosen explicitly. Launching with a path saves in place. The first
    render is adopted as a baseline so opening does not rewrite the file.
    """
    ss = st.session_state
    if _online_mode():
        if ss.get("_browser_source") is not None:
            current = tomllib.loads(toml_text)
            if ss.get("_browser_state") is None:
                ss._browser_state = current
            ss._browser_text = update_project_toml(ss._browser_source, ss._browser_state, current)
        else:
            ss._browser_text = toml_text
        st.download_button(
            "⬇ Download a copy",
            ss._browser_text,
            file_name=ss.get("_browser_name", "cutlist.toml"),
            mime="text/plain",
        )
        return
    path: Path | None = ss.get("toml_path")
    digest = hashlib.sha256(toml_text.encode("utf-8")).hexdigest()
    if path is None:
        if ss.get("_upload_source") is not None and ss.get("_upload_state") is None:
            ss._upload_state = tomllib.loads(toml_text)
        status = "Not auto-saving — choose a save location or download a copy."
    elif ss.get("_saved_hash") is None:
        try:
            source = path.read_text(encoding="utf-8") if path.exists() else None
            disk_hash = (
                hashlib.sha256(source.encode("utf-8")).hexdigest() if source is not None else None
            )
            ss._disk_hash = ss.pop("_opened_disk_hash", disk_hash)
            ss._saved_state = tomllib.loads(toml_text)
            ss._saved_hash = digest
            status = (
                f"✓ Auto-saving edits to `{path}`"
                if disk_hash == ss._disk_hash
                else f"⚠️ {path} changed outside CutNest; edits were not saved."
            )
        except (OSError, UnicodeDecodeError) as e:
            status = f"⚠️ Could not read auto-save target {path}: {e}"
    elif ss._saved_hash != digest:
        try:
            source = path.read_text(encoding="utf-8") if path.exists() else None
            disk_hash = (
                hashlib.sha256(source.encode("utf-8")).hexdigest() if source is not None else None
            )
            if disk_hash != ss.get("_disk_hash"):
                status = f"⚠️ {path} changed outside CutNest; edits were not saved."
            else:
                current = tomllib.loads(toml_text)
                updated = (
                    update_project_toml(source, ss._saved_state, current)
                    if source is not None
                    else toml_text
                )
                path.write_text(updated, encoding="utf-8")
                ss._saved_hash = digest
                ss._saved_state = current
                ss._disk_hash = hashlib.sha256(updated.encode("utf-8")).hexdigest()
                status = f"✓ Auto-saved to `{path}`"
        except (OSError, UnicodeDecodeError, TOMLKitError) as e:
            status = f"⚠️ Could not auto-save to {path}: {e}"
    else:
        status = f"✓ Auto-saving edits to `{path}`"
    _save_controls(toml_text, status=status)


def _save_controls(toml_text: str, *, status: str) -> None:
    """Status line plus an expander to retarget the save location / download."""
    ss = st.session_state
    if status.startswith("⚠️"):
        st.error(status)
    else:
        st.caption(status)
    with st.expander("Change save location · download a copy"):
        current = str(ss.get("toml_path") or "")
        new = st.text_input(
            "Save to (absolute path)",
            value=current,
            placeholder=str(Path.cwd() / "cutlist.toml"),
            help="Edits are written here automatically.",
        )
        if st.button("Set save location") and new.strip():
            p = Path(new).expanduser()
            if not p.is_absolute() or not p.parent.is_dir() or p.suffix.lower() != ".toml":
                st.error("Enter an absolute .toml path inside an existing folder.")
            else:
                try:
                    source = p.read_text(encoding="utf-8") if p.exists() else None
                    upload = ss.get("_upload_source")
                    current_path = ss.get("toml_path")
                    same_file = current_path is not None and p.resolve() == current_path.resolve()
                    same_file_unchanged = (
                        same_file
                        and source is not None
                        and (
                            hashlib.sha256(source.encode("utf-8")).hexdigest()
                            == ss.get("_disk_hash")
                        )
                    )
                    if source is not None and not (
                        same_file_unchanged or (not same_file and source == upload)
                    ):
                        st.error("That file already exists and differs from the opened project.")
                        return
                    if source is None and upload is not None:
                        source = upload
                    baseline = ss.get("_saved_state") if same_file else ss.get("_upload_state")
                    updated = (
                        update_project_toml(source, baseline, tomllib.loads(toml_text))
                        if source is not None and baseline is not None
                        else toml_text
                    )
                    p.write_text(updated, encoding="utf-8")
                    ss.toml_path = p
                    ss._saved_hash = hashlib.sha256(toml_text.encode("utf-8")).hexdigest()
                    ss._disk_hash = hashlib.sha256(updated.encode("utf-8")).hexdigest()
                    ss._saved_state = tomllib.loads(toml_text)
                    st.toast(f"Saved to {p}", icon="✅")
                    st.rerun()
                except (OSError, UnicodeDecodeError, TOMLKitError) as e:
                    st.error(f"Could not save to {p}: {e}")
        fname = ss.toml_path.name if ss.get("toml_path") else "cutlist.toml"
        st.download_button("⬇ Download a copy", toml_text, file_name=fname, mime="text/plain")


# --- app shell --------------------------------------------------------------
def _open_path_once() -> None:
    """If launched with a .toml path, load it once and remember the path."""
    ss = st.session_state
    if "toml_path" in ss:
        return
    p = None if _online_mode() else _initial_toml_path()
    ss.toml_path = p
    if p is not None and p.is_file():
        try:
            _load_raw_into_state(tomllib.loads(p.read_text("utf-8")))
        except (tomllib.TOMLDecodeError, UnicodeDecodeError, OSError) as e:
            st.error(f"Could not read {p}: {e}")


def _load_browser_project() -> None:
    ss = st.session_state
    event = ss.pop("_browser_pending", None)
    if event is None:
        return
    try:
        source = event["source"]
        raw = tomllib.loads(source)
        _load_raw_into_state(raw)
        ss._browser_source = source
        ss._browser_state = None
        ss._browser_name = event["name"]
        ss._browser_token = event["token"]
        ss.view = SETUP_VIEW
        ss.result = None
        ss.result_error = None
        ss.pending_solve = False
    except (KeyError, TypeError, tomllib.TOMLDecodeError) as e:
        st.error(f"Could not read project: {e}")


def _render_browser_picker() -> None:
    ss = st.session_state
    picker = components.declare_component(
        "browser_project", path=str(Path(__file__).with_name("browser_project"))
    )
    event = picker(
        token=ss.get("_browser_token"),
        text=ss.get("_browser_text"),
        key="browser_project",
        default=None,
    )
    if isinstance(event, dict) and event.get("token") != ss.get("_browser_seen"):
        ss._browser_seen = event.get("token")
        ss._browser_pending = event
        st.rerun()


def _handle_upload() -> None:
    ss = st.session_state
    uploaded = st.file_uploader("Upload a TOML project", type=["toml"])
    if uploaded is None or ss.get("_loaded_file_id") == uploaded.file_id:
        return
    try:
        source = uploaded.getvalue().decode("utf-8")
        _load_raw_into_state(tomllib.loads(source))
        ss._loaded_file_id = uploaded.file_id
        ss.toml_path = None
        ss.pop("_saved_hash", None)
        ss.pop("_opened_disk_hash", None)
        ss._upload_source = source
        ss._upload_state = None
        ss.view = SETUP_VIEW
        ss.result = None
        ss.result_error = None
        ss.pending_solve = False
        st.info("Uploaded projects need a save location, or can be downloaded as a copy.")
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
        st.error(f"Could not read TOML: {e}")


def _open_local_project() -> None:
    """Choose a project on the machine running CutNest and save edits in place."""
    ss = st.session_state
    if not st.button("Open project", help="Choose a local TOML file to edit and auto-save."):
        return
    initial = ss.toml_path.parent if ss.toml_path else Path.cwd()
    try:
        result = subprocess.run(
            [sys.executable, "-m", "cutnest.gui.file_picker", str(initial)],
            capture_output=True,
            text=True,
            check=True,
        )
        selected = json.loads(result.stdout)
        if not selected:
            return
        path = Path(selected).resolve()
        source = path.read_text(encoding="utf-8")
        raw = tomllib.loads(source)
        _load_raw_into_state(raw)
        ss.toml_path = path
        ss.pop("_saved_hash", None)
        ss.pop("_upload_source", None)
        ss.pop("_upload_state", None)
        ss._opened_disk_hash = hashlib.sha256(source.encode("utf-8")).hexdigest()
        ss.view = SETUP_VIEW
        ss.result = None
        ss.result_error = None
        ss.pending_solve = False
        st.rerun()
    except subprocess.CalledProcessError as e:
        st.error(f"Could not open the native file picker: {e.stderr.strip()}")
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, json.JSONDecodeError) as e:
        st.error(f"Could not open project: {e}")


def _toolbar() -> bool:
    """Render the upload row + a units / optimize row; return True if Optimize clicked."""
    ss = st.session_state
    if not _online_mode():
        _open_local_project()
        with st.expander("Can't use the native file picker?"):
            _handle_upload()
    units_col, run_col = st.columns([2, 3], vertical_alignment="bottom")
    with units_col:
        chosen = st.radio(
            "Units",
            ["mm", "inch"],
            format_func=lambda x: UNIT_LABELS[x],
            index=["mm", "inch"].index(ss.units),
            horizontal=True,
        )
        if chosen != ss.units:
            _switch_units(ss.units, chosen)
            st.rerun()
    with run_col:
        normal, settings = st.columns(2)
        if normal.button("⚙ Optimize", type="primary", width="stretch"):
            ss.run_optimize_settings = False
            return True
        if settings.button(
            "Find simplest settings",
            width="stretch",
            disabled=ss.opt_cut_method != "guillotine",
            help="Compare 2/3 stages and allowed first-cut directions. Preserve the selected "
            "sheets/cost objective and yield, then prefer fewer estimated settings and cuts, "
            "better leftovers, and fewer main stages when otherwise tied. "
            "Shows same-material alternatives when fewer settings need more cuts. "
            "Eight samples per combination, up to 48 trials; can take longer than Optimize. "
            "Kerf, grain, trim, inventory and prototypes are unchanged.",
        ):
            ss.run_optimize_settings = True
            return True
    return False


def _run_solve() -> None:
    """Build, validate and solve the project; stash result/error in state."""
    ss = st.session_state
    try:
        project = project_from_raw(_assemble_raw())
        ss.settings_result = None
        if ss.run_optimize_settings:
            comparison = optimize_settings(
                project, project.options, prototype_fill=ss.run_prototype_fill
            )
            solution = comparison.selected.solution
            options = comparison.selected.options
            project = project.model_copy(update={"options": options})
            ss.settings_result = comparison
            ss.settings_applied = False
            ss.settings_choice = 0
        else:
            solution = solve(
                project,
                project.options,
                prototype_first=any(
                    asm.enabled and asm.prototype for asm in project.assembly.values()
                ),
                prototype_fill=ss.run_prototype_fill,
            )
    except (ProjectError, EngineUnavailable) as e:
        ss.result, ss.result_error = None, str(e)
    else:
        ss.result, ss.result_error = (solution, project), None


def _solve_with_status() -> None:
    """Run the solve inside a live status box so the user sees it working, then
    a clear done/failed result. Called on the Results view right after the user
    presses Optimize (which navigates here)."""
    ss = st.session_state
    with st.status("Optimizing — packing your parts onto sheets…", expanded=True) as status:
        st.write("Running the packing solver…")
        _run_solve()
        if ss.result_error:
            status.update(label="Optimization failed — see details below", state="error")
        else:
            sol, _ = ss.result
            status.update(
                label=f"Done — {sol.sheets_used} sheet(s), {sol.parts_placed} part(s) placed",
                state="complete",
                expanded=False,
            )
    ss.pending_solve = False
    if not ss.result_error:
        sol, _ = ss.result
        st.toast(f"Optimized: {sol.sheets_used} sheets, {sol.parts_placed} parts", icon="✅")


def _render_results() -> None:
    ss = st.session_state
    save_status = st.container()
    if ss.get("pending_solve"):
        _solve_with_status()
    if ss.get("result_error"):
        st.error(ss.result_error)
    elif ss.get("result"):
        solution, project = ss.result
        if ss.get("settings_result"):
            comparison = ss.settings_result
            if len(comparison.choices) > 1:

                def choice_label(index: int) -> str:
                    choice = comparison.choices[index]
                    work = estimate_manual_cut_metrics(
                        choice.trial.solution.sheets, kerf=project.options.kerf
                    )
                    return (
                        f"{choice.label}: {work.job_settings} settings / {work.cuts} cuts · "
                        f"{choice.trial.options.cut_stages} stages / "
                        f"{choice.trial.options.first_cut}"
                    )

                st.radio(
                    "Compared cutlist",
                    range(len(comparison.choices)),
                    key="settings_choice",
                    format_func=choice_label,
                    on_change=_select_compared_layout,
                    help="These are actual sampled layouts with the same best material use. "
                    "Selecting one changes the displayed plan and all exports, "
                    "not the saved settings.",
                )
            selected_trial = (
                comparison.choices[ss.get("settings_choice", 0)].trial
                if comparison.choices
                else comparison.selected
            )
            selected = selected_trial.options
            for warning in comparison.warnings:
                st.warning(warning)
            if not comparison.warnings:
                default = comparison.selected.options
                st.success(
                    f"Compared {len(comparison.trials)} layouts: default for repeat stops is "
                    f"{default.cut_stages} main stages, first cut {default.first_cut}. "
                    "Material objective unchanged."
                )
            st.button(
                "Apply these settings",
                on_click=_apply_settings,
                disabled=ss.get("settings_applied", False) or bool(comparison.warnings),
                help="Save the recommended stage limit and first-cut direction to the project.",
            )
            st.caption(
                "Current plan shown below; no verified recommendation is available."
                if comparison.warnings
                else (
                    "Selected compared layout shown below. "
                    "Project settings are unchanged until you apply."
                )
                if not ss.get("settings_applied")
                else "Recommended settings applied to the project."
            )
            if comparison.baseline is not None:
                before = estimate_manual_cut_metrics(
                    comparison.baseline.solution.sheets, kerf=selected.kerf
                )
                after = estimate_manual_cut_metrics(solution.sheets, kerf=selected.kerf)
                st.caption(
                    "Selected layout: estimated settings "
                    f"{before.job_settings} → {after.job_settings}; "
                    f"cuts {before.cuts} → {after.cuts}, compared with the best verified "
                    "current-setting sample. Distinct settings are not actual tool adjustments."
                )
            with st.expander("Compared layouts"):
                rows = []
                for trial in comparison.trials:
                    candidate = trial.solution
                    work = estimate_manual_cut_metrics(candidate.sheets, kerf=selected.kerf)
                    scrap = leftovers(candidate.sheets, selected)
                    substantial = useful_leftovers(scrap, selected)
                    largest = substantial.largest
                    cost = candidate.total_cost(project.stock)
                    savings = reusable_cost_savings(candidate, project.stock, selected)
                    rows.append(
                        {
                            "Default": trial is comparison.selected and not comparison.warnings,
                            "Displayed": trial is selected_trial,
                            "Current-setting baseline": trial is comparison.baseline,
                            "Search stages": trial.searched_stages,
                            "Sufficient stages": trial.options.cut_stages,
                            "First cut": trial.options.first_cut,
                            "Sheets": candidate.sheets_used,
                            "Unplaced": len(candidate.unplaced),
                            "Yield (%)": round(candidate.stats()["total_yield"] * 100, 2),
                            "Cost": cost,
                            "Effective cost (accounting)": (
                                round(cost - savings, 2)
                                if cost is not None and savings is not None
                                else None
                            ),
                            "Estimated settings": work.job_settings,
                            "Cuts": work.cuts,
                            "Substantial leftovers": len(substantial.regions),
                            "Substantial leftover area": fmt_area(
                                sum(region.area for region in substantial.regions),
                                project.project.units,
                            ),
                            "Largest substantial leftover": (
                                fmt_dims(
                                    largest.length,
                                    largest.width,
                                    project.project.units,
                                )
                                if largest is not None
                                else "None"
                            ),
                        }
                    )
                st.dataframe(rows, hide_index=True, width="stretch")
                st.caption(
                    "Stages are the main alternating directions; an isolated part may "
                    "still need a final trim. At the best material use, dominated layouts "
                    "(no better on settings or cuts, worse on at least one) are not recommended. "
                    "The default favors fewer measured dimensions, even if it needs more cuts; "
                    "the fewest-cuts alternative makes that trade-off explicit. "
                    "One-off blank cuts still require measuring. "
                    "Leftover count alone is not quality: compare area and sizes too. "
                    "Effective cost is an optional offcut-accounting estimate, not "
                    "guaranteed savings or future reuse. "
                    "Results are the best of these bounded searches, "
                    "not a proof of global optimality."
                )
        _stats_panel(solution, project)
        _exports(solution, project)
        _setting_reference(solution, project)
        _plan_grid(solution, project)
    else:
        st.info("Set up your project, then press **⚙ Optimize** — the plan appears here.")
    with save_status:
        try:
            _auto_save(raw_to_toml(_assemble_raw()))
        except (TypeError, ValueError, TOMLKitError) as e:
            st.error(f"Auto-save unavailable: {e}")


def _apply_settings() -> None:
    ss = st.session_state
    options = (
        ss.settings_result.choices[ss.get("settings_choice", 0)].trial.options
        if ss.settings_result.choices
        else ss.settings_result.selected.options
    )
    ss.opt_cut_stages, ss.opt_first_cut = options.cut_stages, options.first_cut
    ss.settings_applied = True


def _select_compared_layout() -> None:
    ss = st.session_state
    trial = ss.settings_result.choices[ss.settings_choice].trial
    _, project = ss.result
    ss.result = trial.solution, project.model_copy(update={"options": trial.options})
    ss.settings_applied = False


def main() -> None:
    st.set_page_config(page_title="CutNest", layout="wide")
    st.markdown(
        "<style>.block-container{max-width:1180px;margin:auto;padding-top:2.2rem;}</style>",
        unsafe_allow_html=True,
    )
    _init_state()
    _persist_settings()
    _open_path_once()
    ss = st.session_state
    if _online_mode():
        _load_browser_project()

    st.title("CutNest")
    st.caption("Sheet cut-list optimizer — describe your stock and parts, get a cutting plan.")

    browser_picker = st.container() if _online_mode() else None
    if _toolbar():  # Optimize pressed -> jump to Results and solve there
        ss.pending_solve = True
        ss.view = "📊 Results"
        st.rerun()

    # A controllable view switcher (st.tabs can't be navigated programmatically,
    # so we drive the active section ourselves to auto-show the result).
    st.segmented_control(
        "View",
        [SETUP_VIEW, RESULTS_VIEW],
        key="view",
        label_visibility="collapsed",
        width="stretch",
    )
    st.divider()
    if (ss.get("view") or SETUP_VIEW) == RESULTS_VIEW:
        _render_results()
    else:
        _render_setup()
    if browser_picker is not None:
        with browser_picker:
            _render_browser_picker()


if __name__ == "__main__":
    main()
