"""Streamlit GUI for CutNest — a form-driven front end for non-coders.

Mirrors the `cutlist.toml` schema as editable grids (stock, offcuts, parts,
banding, params) plus plain controls for project/options, then shows the
cutting plan inline. Works in millimetres or inches; the project is normalised
to mm for solving, so files round-trip with the `cutnest` CLI.

Launch with `cutnest-gui` (optionally `cutnest-gui path/to/project.toml`, which
opens that file and auto-saves edits back to it), or
`streamlit run .../gui/app.py`.
"""

from __future__ import annotations

import hashlib
import io
import sys
import tempfile
import tomllib
import zipfile
from pathlib import Path
from typing import Any

import streamlit as st

from cutnest.export.csv import write_csv
from cutnest.export.dxf import write_dxf
from cutnest.gui.core import (
    EngineUnavailable,
    coerce_dim,
    project_from_raw,
    raw_to_toml,
    rows_to_table,
    solve,
)
from cutnest.loader import ProjectError
from cutnest.model import Options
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
from cutnest.render.pdf import render_figures, render_pdf
from cutnest.units import MM_PER_INCH, fmt_area, fmt_dims, fmt_run_meters, length_suffix

GRAIN_CHOICES = ["", "length", "width"]
UNIT_LABELS = {"mm": "Millimetres (mm)", "inch": "Inches (in)"}
# Grid columns whose values are physical lengths — converted when the user
# flips the unit toggle (mirrors cutnest.units._DIMENSION_KEYS for the GUI).
_STOCK_DIMS = ("length", "width", "thickness")
_PARAM_DIMS = ("value", "min", "max", "step")
_PART_DIMS = ("length", "width")  # text columns: may also hold "param.<id>"
_OPT_DIM_KEYS = (
    "opt_kerf",
    "opt_part_spacing",
    "opt_trim_edge",
    "opt_min_reusable",
    "opt_max_reusable",
)
_DELETE_COL = "__del__"  # internal helper column for one-click row delete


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
    """Convert a part length/width text cell, leaving param refs / fractions."""
    text = str(s).strip()
    if not text or text.startswith("param."):
        return s
    try:
        return _fmt_num(_conv_num(float(text), old, new))
    except ValueError:
        return s  # fractional like "23 1/2" — leave for the inch parser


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
            "cost": None,
        }
    ]


def _blank_parts() -> list[dict]:
    return [
        {
            "name": "side",
            "length": "600",
            "width": "300",
            "quantity": 2,
            "stock": "",
            "grain": "",
        }
    ]


def _default_options() -> dict[str, Any]:
    o = Options().model_dump()
    o["max_reusable_side"] = 0.0  # GUI sentinel: 0 = no cap (-> None)
    return o


def _init_state() -> None:
    """Seed every session_state key exactly once."""
    ss = st.session_state
    ss.setdefault("pname", "My project")
    ss.setdefault("units", "mm")
    ss.setdefault("g_stock", _blank_stock())
    ss.setdefault("g_offcut", [])
    ss.setdefault("g_band", [])
    ss.setdefault("g_param", [])
    ss.setdefault(
        "g_asm", [{"id": "cabinet", "stock": "plywood", "quantity": 1, "prototype": False}]
    )
    ss.setdefault("g_parts__cabinet", _blank_parts())
    # option widgets are keyed individually so the unit toggle can rewrite them
    defaults = _default_options()
    for field, val in defaults.items():
        ss.setdefault(f"opt_{field}", val)
    ss.setdefault("run_test_fit", False)
    ss.setdefault("run_prototype", False)


# --- load a TOML project into state -----------------------------------------
def _stock_row(sid: str, s: dict) -> dict:
    return {
        "id": sid,
        "material": s.get("material", "unknown"),
        "length": s.get("length"),
        "width": s.get("width"),
        "thickness": s.get("thickness"),
        "quantity": s.get("quantity"),
        "grain": s.get("grain") or "",
        "cost": s.get("cost"),
    }


def _offcut_row(oid: str, o: dict) -> dict:
    return {
        "id": oid,
        "material": o.get("material", "unknown"),
        "length": o.get("length"),
        "width": o.get("width"),
        "thickness": o.get("thickness"),
        "quantity": o.get("quantity"),
        "cost": o.get("cost"),
    }


def _part_row(p: dict) -> dict:
    return {
        "name": p.get("name"),
        "length": str(p.get("length")),
        "width": str(p.get("width")),
        "quantity": p.get("quantity"),
        "stock": p.get("stock") or "",
        "grain": p.get("grain") or "",
    }


def _part_store_keys() -> list[str]:
    """The `g_parts__<aid>` store keys for the current assemblies (excludes the
    `__v` / `__ed__` bookkeeping keys a startswith-scan would also match)."""
    ids = [(m.get("id") or "").strip() for m in st.session_state.get("g_asm", [])]
    return [f"g_parts__{i}" for i in ids if i]


def _bump_grid_versions() -> None:
    """Force every keyed grid widget to re-seed from session_state next run."""
    ss = st.session_state
    grids = ["g_stock", "g_offcut", "g_band", "g_param", "g_asm", *_part_store_keys()]
    for key in grids:
        ss[key + "__v"] = ss.get(key + "__v", 0) + 1


def _load_raw_into_state(raw: dict[str, Any]) -> None:
    """Populate editable state from a parsed TOML dict (in its own units)."""
    ss = st.session_state
    ss.pname = raw.get("project", {}).get("name", "Imported project")
    ss.units = raw.get("project", {}).get("units", "mm")
    ss.g_stock = [_stock_row(sid, s) for sid, s in raw.get("stock", {}).items()]
    ss.g_offcut = [_offcut_row(oid, o) for oid, o in raw.get("offcut", {}).items()]
    ss.g_band = [
        {"id": bid, "thickness": b.get("thickness"), "cost": b.get("cost"), "name": b.get("name")}
        for bid, b in raw.get("banding", {}).items()
    ]
    ss.g_param = [
        {
            "id": pid,
            "value": p.get("value"),
            "min": p.get("min"),
            "max": p.get("max"),
            "step": p.get("step", 5.0),
        }
        for pid, p in raw.get("param", {}).items()
    ]

    for k in [k for k in ss if k.startswith("g_parts__")]:  # drop stale part stores
        del ss[k]
    ss.g_asm = []
    for aid, asm in raw.get("assembly", {}).items():
        ss.g_asm.append(
            {
                "id": aid,
                "stock": asm.get("stock") or "",
                "quantity": asm.get("quantity", 1),
                "prototype": asm.get("prototype", False),
            }
        )
        ss[f"g_parts__{aid}"] = [_part_row(p) for p in asm.get("parts", [])]

    opts = _default_options()
    opts.update(raw.get("options", {}))
    if opts.get("max_reusable_side") is None:
        opts["max_reusable_side"] = 0.0
    for field, val in opts.items():
        ss[f"opt_{field}"] = val
    _bump_grid_versions()


# --- unit toggle ------------------------------------------------------------
def _conv_num_cols(rows: list[dict], cols: tuple[str, ...], old: str, new: str) -> None:
    for row in rows:
        for c in cols:
            if isinstance(row.get(c), (int, float)):
                row[c] = _conv_num(row[c], old, new)


def _switch_units(old: str, new: str) -> None:
    """Convert every dimension field in place from `old` to `new` units."""
    ss = st.session_state
    _conv_num_cols(ss.get("g_stock", []), _STOCK_DIMS, old, new)
    _conv_num_cols(ss.get("g_offcut", []), _STOCK_DIMS, old, new)
    _conv_num_cols(ss.get("g_param", []), _PARAM_DIMS, old, new)
    _conv_num_cols(ss.get("g_band", []), ("thickness",), old, new)
    for k in _part_store_keys():
        for row in ss.get(k, []):
            for c in _PART_DIMS:
                row[c] = _conv_text_cell(row.get(c, ""), old, new)
    for ok in _OPT_DIM_KEYS:
        if isinstance(ss.get(ok), (int, float)):
            ss[ok] = _conv_num(ss[ok], old, new)
    ss.units = new
    _bump_grid_versions()


# --- assemble a TOML-shaped dict from state ---------------------------------
def _opt(value: Any) -> Any:
    if isinstance(value, str) and not value.strip():
        return None
    return value


def _parts_from_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    parts = []
    for p in rows:
        name = (p.get("name") or "").strip()
        if not name:
            continue
        parts.append(
            {
                "name": name,
                "length": coerce_dim(p.get("length")),
                "width": coerce_dim(p.get("width")),
                "quantity": p.get("quantity"),
                "stock": _opt(p.get("stock")),
                "grain": _opt(p.get("grain")),
            }
        )
    return parts


def _options_from_state() -> dict[str, Any]:
    ss = st.session_state
    out = {f: ss.get(f"opt_{f}") for f in _default_options() if f != "max_reusable_side"}
    cap = ss.get("opt_max_reusable") or 0.0
    out["max_reusable_side"] = cap if cap > 0 else None
    return out


def _assemble_raw() -> dict[str, Any]:
    ss = st.session_state
    raw: dict[str, Any] = {
        "project": {"name": ss.pname, "units": ss.units},
        "options": _options_from_state(),
        "stock": rows_to_table(
            ss.g_stock,
            lambda r: {
                "material": r.get("material") or "unknown",
                "length": r.get("length"),
                "width": r.get("width"),
                "thickness": r.get("thickness"),
                "quantity": r.get("quantity"),
                "grain": _opt(r.get("grain")),
                "cost": _opt(r.get("cost")),
            },
        ),
        "assembly": {
            aid: {
                "stock": _opt(meta.get("stock")),
                "quantity": meta.get("quantity", 1),
                "prototype": meta.get("prototype", False),
                "parts": _parts_from_rows(ss.get(f"g_parts__{aid}", [])),
            }
            for meta in ss.g_asm
            if (aid := (meta.get("id") or "").strip())
        },
    }
    offcut = rows_to_table(
        ss.g_offcut,
        lambda r: {
            "material": r.get("material") or "unknown",
            "length": r.get("length"),
            "width": r.get("width"),
            "thickness": r.get("thickness"),
            "quantity": r.get("quantity"),
            "cost": _opt(r.get("cost")),
        },
    )
    if offcut:
        raw["offcut"] = offcut
    band = rows_to_table(
        ss.g_band,
        lambda r: {
            "thickness": r.get("thickness"),
            "cost": _opt(r.get("cost")),
            "name": _opt(r.get("name")),
        },
    )
    if band:
        raw["banding"] = band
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
    return raw


# --- editable grid with one-click row delete --------------------------------
def editable_rows(label: str, column_config: dict, state_key: str) -> list[dict]:
    """Inline-editable table (st.data_editor) with built-in `+` add and a
    one-click 🗑 delete column. Persists in session_state[state_key]; a versioned
    widget key avoids the keyed-editor's stale positional-edit bug on row
    removal. (Approach verified against Streamlit 1.58.)"""
    ss = st.session_state
    ss.setdefault(state_key, [])
    ss.setdefault(state_key + "__v", 0)

    st.caption(f"{label}  ·  tick the 🗑 box to delete a row · type in the blank bottom row to add.")
    display = [{**r, _DELETE_COL: False} for r in ss[state_key]]
    cfg = dict(column_config)
    cfg[_DELETE_COL] = st.column_config.CheckboxColumn(
        "🗑", help="Tick to delete this row", default=False
    )

    edited = list(
        st.data_editor(
            display,
            num_rows="dynamic",
            column_config=cfg,
            column_order=[*column_config.keys(), _DELETE_COL],
            key=f"{state_key}__ed__{ss[state_key + '__v']}",
            width="stretch",
        )
    )
    kept = [r for r in edited if not r.get(_DELETE_COL)]
    cleaned = [{k: v for k, v in r.items() if k != _DELETE_COL} for r in kept]
    ss[state_key] = cleaned  # assign BEFORE rerun so same-interaction edits survive
    if len(kept) != len(edited):  # a row was deleted -> fresh widget next run
        ss[state_key + "__v"] += 1
        st.rerun()
    return cleaned


def _num(label: str, *, min_value: float = 0.0, **kw: Any):
    return st.column_config.NumberColumn(label, min_value=min_value, **kw)


# --- input tab --------------------------------------------------------------
def _render_setup() -> None:
    ss = st.session_state
    u = ss.units
    suf = length_suffix(u)
    ss.pname = st.text_input("Project name", value=ss.pname)

    st.subheader("Stock")
    st.write("Sheet material the saw draws from. `material` groups the sheets a part may use.")
    editable_rows(
        "Each row is one kind of sheet.",
        {
            "id": st.column_config.TextColumn("ID", required=True),
            "material": st.column_config.TextColumn("Material", required=True),
            "length": _num(f"Length ({suf})", min_value=0.0, required=True),
            "width": _num(f"Width ({suf})", min_value=0.0, required=True),
            "thickness": _num(f"Thickness ({suf})", min_value=0.0, required=True),
            "quantity": _num("Qty available", min_value=1, step=1, required=True),
            "grain": st.column_config.SelectboxColumn("Grain", options=GRAIN_CHOICES),
            "cost": _num("Cost / sheet"),
        },
        "g_stock",
    )

    with st.expander("Reclaimed offcuts (optional) — free scrap fed back as stock"):
        editable_rows(
            "Pieces the solver consumes before opening fresh sheets.",
            {
                "id": st.column_config.TextColumn("ID", required=True),
                "material": st.column_config.TextColumn("Material", required=True),
                "length": _num(f"Length ({suf})", min_value=0.0, required=True),
                "width": _num(f"Width ({suf})", min_value=0.0, required=True),
                "thickness": _num(f"Thickness ({suf})", min_value=0.0, required=True),
                "quantity": _num("Qty", min_value=1, step=1, required=True),
                "cost": _num("Cost"),
            },
            "g_offcut",
        )

    st.subheader("Assemblies & parts")
    st.write("An assembly is a group of parts (e.g. one cabinet). Pick one to edit its parts.")
    asm = editable_rows(
        "Each row is one assembly.",
        {
            "id": st.column_config.TextColumn("ID", required=True),
            "stock": st.column_config.TextColumn("Default material"),
            "quantity": _num("Qty to build", min_value=1, step=1, required=True),
            "prototype": st.column_config.CheckboxColumn("Prototype?"),
        },
        "g_asm",
    )
    asm_ids = [m["id"] for m in asm if (m.get("id") or "").strip()]
    if asm_ids:
        if ss.get("asm_pick") not in asm_ids:
            ss.asm_pick = asm_ids[0]
        chosen = st.selectbox("Edit parts for assembly", asm_ids, key="asm_pick")
        editable_rows(
            f"Parts in '{chosen}'. Length/width accept a number, a fraction "
            f"(e.g. 23 1/2 in inch mode) or a `param.<id>` reference.",
            {
                "name": st.column_config.TextColumn("Name", required=True),
                "length": st.column_config.TextColumn(f"Length ({suf})", required=True),
                "width": st.column_config.TextColumn(f"Width ({suf})", required=True),
                "quantity": _num("Qty", min_value=1, step=1, required=True),
                "stock": st.column_config.TextColumn("Material override"),
                "grain": st.column_config.SelectboxColumn("Grain", options=GRAIN_CHOICES),
            },
            f"g_parts__{chosen}",
        )

    with st.expander("Edge banding (optional)"):
        editable_rows(
            "Tape glued to part edges; shrinks the cut size so the part finishes on size.",
            {
                "id": st.column_config.TextColumn("ID", required=True),
                "thickness": _num(f"Thickness ({suf})", min_value=0.0, required=True),
                "cost": _num("Cost / m"),
                "name": st.column_config.TextColumn("Name"),
            },
            "g_band",
        )
        st.info("Assign bands to specific part edges in the TOML for now (top/bottom/left/right).")

    with st.expander("Tunable dimensions / params (optional)"):
        editable_rows(
            "Reference these from a part's length/width as `param.<id>`; "
            "'Optimize params' (CLI) searches them.",
            {
                "id": st.column_config.TextColumn("ID", required=True),
                "value": _num(f"Nominal ({suf})", min_value=0.0, required=True),
                "min": _num(f"Min ({suf})", min_value=0.0, required=True),
                "max": _num(f"Max ({suf})", min_value=0.0, required=True),
                "step": _num(f"Step ({suf})", min_value=0.0, required=True),
            },
            "g_param",
        )

    _render_options(suf)


def _render_options(suf: str) -> None:
    with st.expander("Solver options", expanded=False):
        c1, c2 = st.columns(2)
        with c1:
            st.selectbox("Cut method", ["guillotine", "free"], key="opt_cut_method")
            st.selectbox(
                "Guillotine stages",
                [2, 3],
                key="opt_cut_stages",
                help="2 = head saw (rip then crosscut), 3 = panel saw.",
            )
            st.selectbox(
                "First cut direction",
                ["any", "horizontal", "vertical"],
                key="opt_first_cut",
                help="Force the first guillotine cut's orientation (rip vs crosscut first).",
            )
            st.selectbox(
                "Minimize",
                ["sheets", "cost"],
                key="opt_objective",
                help="'cost' needs every stock priced.",
            )
            st.number_input(f"Kerf ({suf})", min_value=0.0, key="opt_kerf")
            st.number_input(
                f"Part spacing ({suf})",
                min_value=0.0,
                key="opt_part_spacing",
                help="Extra clearance between parts on top of the kerf (CNC tabs / tool radius).",
            )
        with c2:
            st.checkbox("Allow rotation", key="opt_allow_rotation")
            st.checkbox("Respect grain", key="opt_respect_grain")
            st.number_input(f"Edge trim ({suf})", min_value=0.0, key="opt_trim_edge")
            st.number_input(
                f"Min reusable offcut side ({suf})", min_value=0.0, key="opt_min_reusable"
            )
            st.number_input(
                f"Max reusable offcut side ({suf}, 0 = no cap)",
                min_value=0.0,
                key="opt_max_reusable",
            )
            st.number_input(
                "Solver time budget (s)",
                min_value=0.0,
                max_value=10.0,
                key="opt_deep_budget",
                help="0 uses the 1 s default; higher searches longer (10 s cap).",
            )
        st.divider()
        st.checkbox(
            "Test fit (one of each)",
            key="run_test_fit",
            help="Lay out a single copy of each assembly.",
        )
        st.checkbox(
            "Prototype-first",
            key="run_prototype",
            help="Pack assemblies marked 'prototype' onto the first sheets.",
        )


# --- results tab ------------------------------------------------------------
def _fig_png(fig, dpi: int = 150) -> bytes:
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=dpi, bbox_inches="tight")
    return buf.getvalue()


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


def _stats_panel(solution, project) -> None:
    u = project.project.units
    stats = solution.stats(stocks=project.stock)
    opts = project.options
    cols = st.columns(4)
    cols[0].metric("Sheets used", stats["sheets_used"])
    cols[1].metric("Parts placed", stats["parts_placed"])
    cols[2].metric("Parts unplaced", stats["parts_unplaced"])
    cols[3].metric("Overall yield", f"{stats['total_yield'] * 100:.1f}%")

    extra = st.columns(4)
    if stats.get("total_cost") is not None:
        buy = stats["total_cost"]
        extra[0].metric("Buy cost", f"{buy:.2f}")
        savings = reusable_cost_savings(solution, project.stock, project.options)
        if savings:
            extra[1].metric(
                "Effective cost",
                f"{buy - savings:.2f}",
                delta=f"-{savings:.2f}",
                delta_color="inverse",
                help="after reusable offcuts",
            )
    if opts.cut_method == "guillotine":
        extra[2].metric("Total cuts", total_cuts_count(solution, opts))
    try:
        area = total_reusable_offcut_area(solution, opts)
        pieces = sum(
            len(r)
            for _, r in recoverable_offcuts_per_sheet(
                solution.sheets, min_side=opts.min_reusable_side, max_side=opts.max_reusable_side
            )
        )
        if pieces:
            extra[3].metric("Reusable scrap", fmt_area(area, u), help=f"{pieces} piece(s)")
    except NonGuillotinableError:
        pass

    if solution.unplaced:
        st.error(
            f"{len(solution.unplaced)} part(s) could not be placed — they don't fit any stock."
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
    NCOLS = 2
    for start in range(0, n, NCOLS):
        cols = st.columns(NCOLS, gap="medium", vertical_alignment="top")
        for j, col in enumerate(cols):
            i = start + j
            if i >= n:
                break
            sheet = solution.sheets[i]
            with col:
                st.image(_fig_png(figs[i]), width="stretch")
                cap = (
                    f"Sheet {i + 1}/{n} · {sheet.stock_id} · "
                    f"{fmt_dims(sheet.nominal_length, sheet.nominal_width, u)} · "
                    f"{len(sheet.placements)} parts · {sheet.yield_fraction * 100:.0f}% yield"
                )
                st.caption(cap)


# --- auto-save --------------------------------------------------------------
def _initial_toml_path() -> Path | None:
    for arg in sys.argv[1:]:
        if arg.endswith(".toml"):
            return Path(arg).expanduser().resolve()
    return None


def _auto_save(toml_text: str) -> None:
    """Auto-save the project to its target path whenever the content changes.

    A browser upload never reveals the file's real disk location, so dropped
    files are pointed at ``CWD/<name>`` (see `_handle_upload`); launching with a
    path saves in place. The first render for any target is adopted as a baseline
    so merely opening a file never rewrites it — only later edits are written.
    """
    ss = st.session_state
    path: Path | None = ss.get("toml_path")
    digest = hashlib.sha256(toml_text.encode("utf-8")).hexdigest()
    if path is None:
        status = "Not auto-saving — pick a save location below, or download a copy."
    elif ss.get("_saved_hash") is None:
        ss._saved_hash = digest  # baseline: opening must not rewrite the file
        status = f"✓ Auto-saving edits to `{path}`"
    elif ss._saved_hash != digest:
        try:
            path.write_text(toml_text, encoding="utf-8")
            ss._saved_hash = digest
            status = f"✓ Auto-saved to `{path}`"
        except OSError as e:
            status = f"⚠️ Could not auto-save to {path}: {e}"
    else:
        status = f"✓ Auto-saving edits to `{path}`"
    _save_controls(toml_text, status=status)


def _save_controls(toml_text: str, *, status: str) -> None:
    """Status line plus an expander to retarget the save location / download."""
    ss = st.session_state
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
            if not p.is_absolute() or not p.parent.is_dir():
                st.error("Enter an absolute path inside an existing folder.")
            else:
                try:
                    p.write_text(toml_text, encoding="utf-8")
                    ss.toml_path = p
                    ss._saved_hash = hashlib.sha256(toml_text.encode("utf-8")).hexdigest()
                    st.toast(f"Saved to {p}", icon="✅")
                    st.rerun()
                except OSError as e:
                    st.error(f"Could not save to {p}: {e}")
        fname = ss.toml_path.name if ss.get("toml_path") else "cutlist.toml"
        st.download_button("⬇ Download a copy", toml_text, file_name=fname, mime="text/plain")


# --- app shell --------------------------------------------------------------
def _open_path_once() -> None:
    """If launched with a .toml path, load it once and remember the path."""
    ss = st.session_state
    if "toml_path" in ss:
        return
    p = _initial_toml_path()
    ss.toml_path = p
    if p is not None and p.is_file():
        try:
            _load_raw_into_state(tomllib.loads(p.read_text("utf-8")))
        except (tomllib.TOMLDecodeError, UnicodeDecodeError, OSError) as e:
            st.error(f"Could not read {p}: {e}")


def _handle_upload() -> None:
    ss = st.session_state
    uploaded = st.file_uploader(
        "Open a project — drag & drop a .toml here, or click Browse",
        type=["toml"],
        help="Drop a cutlist.toml onto this box, or browse for one. It loads automatically.",
    )
    if uploaded is None or ss.get("_loaded_file_id") == uploaded.file_id:
        return
    try:
        _load_raw_into_state(tomllib.loads(uploaded.getvalue().decode("utf-8")))
        ss._loaded_file_id = uploaded.file_id
        # The browser hides the upload's real path, so target the working dir
        # under the same name; the user can retarget under "Change save location".
        ss.toml_path = (Path.cwd() / uploaded.name).resolve()
        ss.pop("_saved_hash", None)
        st.success(f"Loaded {uploaded.name} — auto-saving to {ss.toml_path}")
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
        st.error(f"Could not read TOML: {e}")


def _toolbar() -> bool:
    """Render the upload row + a units / optimize row; return True if Optimize clicked."""
    ss = st.session_state
    _handle_upload()  # full-width dropzone so drag & drop is obvious
    units_col, _, run_col = st.columns([2, 2, 1.4], vertical_alignment="bottom")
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
        return st.button("⚙ Optimize", type="primary", width="stretch")


def _run_solve() -> None:
    """Build, validate and solve the project; stash result/error in state."""
    ss = st.session_state
    try:
        project = project_from_raw(_assemble_raw())
        with st.spinner("Solving…"):
            solution = solve(
                project, project.options, test_fit=ss.run_test_fit, prototype_first=ss.run_prototype
            )
    except (ProjectError, EngineUnavailable) as e:
        ss.result, ss.result_error = None, str(e)
    else:
        ss.result, ss.result_error = (solution, project), None


def _render_results() -> None:
    ss = st.session_state
    if ss.get("result_error"):
        st.error(ss.result_error)
    elif ss.get("result"):
        solution, project = ss.result
        _stats_panel(solution, project)
        _exports(solution, project)
        _plan_grid(solution, project)
    else:
        st.info("Set up your project, then press **⚙ Optimize**.")


def main() -> None:
    st.set_page_config(page_title="CutNest", layout="wide")
    st.markdown(
        "<style>.block-container{max-width:1180px;margin:auto;padding-top:2.2rem;}</style>",
        unsafe_allow_html=True,
    )
    _init_state()
    _open_path_once()

    st.title("CutNest")
    st.caption("Sheet cut-list optimizer — describe your stock and parts, get a cutting plan.")

    run = _toolbar()
    setup_tab, results_tab = st.tabs(["📐 Setup", "📊 Results"])
    with setup_tab:
        _render_setup()
        try:
            _auto_save(raw_to_toml(_assemble_raw()))
        except Exception as e:  # serialization must never crash the page
            st.caption(f"(auto-save unavailable: {e})")
    if run:
        _run_solve()
    with results_tab:
        _render_results()


if __name__ == "__main__":
    main()
