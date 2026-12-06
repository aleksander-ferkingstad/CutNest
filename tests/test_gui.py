"""Tests for the optional Streamlit GUI.

Split in two: the Streamlit-free `core` layer + the app's pure unit-conversion
helpers (fast, no session), and a few `AppTest` smoke runs that drive the real
widget tree (units toggle, one-click row delete). Skipped entirely when the
GUI extra is not installed.
"""

from __future__ import annotations

import tomllib
from dataclasses import replace
from xml.etree import ElementTree

import pytest

pytest.importorskip("tomli_w")
pytest.importorskip("streamlit")

from streamlit.testing.v1 import AppTest

from cutnest.expand import expand
from cutnest.gui import core
from cutnest.gui.app import (
    _conv_num,
    _conv_text_cell,
    _fig_svg,
    _sheet_breakdown,
    _sheet_dimension_rows,
)
from cutnest.loader import ProjectError
from cutnest.model import Project
from cutnest.pack.base import Placement, Sheet, Solution
from cutnest.render.pdf import render_figures

from .conftest import REPO_ROOT, SAMPLE_CUTLIST

APP = str(REPO_ROOT / "src" / "cutnest" / "gui" / "app.py")


# --- core layer -------------------------------------------------------------
def test_fixture_validates_through_core():
    with SAMPLE_CUTLIST.open("rb") as f:
        raw = tomllib.load(f)
    project = core.project_from_raw(raw)
    assert project.stock
    assert project.assembly


def test_inch_project_normalises_to_mm():
    raw = {
        "project": {"name": "i", "units": "inch"},
        "stock": {
            "ply": {"material": "p", "length": 96, "width": 48, "thickness": 0.75, "quantity": 5}
        },
        "assembly": {
            "a": {"parts": [{"stock": "p", "name": "x", "length": 24, "width": 12, "quantity": 2}]}
        },
    }
    p = core.project_from_raw(raw)
    assert p.stock["ply"].length == pytest.approx(96 * 25.4)
    assert p.assembly["a"].parts[0].width == pytest.approx(12 * 25.4)


def test_raw_to_toml_round_trips():
    with SAMPLE_CUTLIST.open("rb") as f:
        raw = tomllib.load(f)
    reparsed = tomllib.loads(core.raw_to_toml(raw))
    assert list(core.project_from_raw(reparsed).stock) == list(core.project_from_raw(raw).stock)


def test_invalid_project_raises_project_error():
    with pytest.raises(ProjectError):
        core.project_from_raw({"project": {"name": "x", "units": "mm"}})  # no stock/assembly


def test_rows_to_table_drops_blank_ids():
    rows = [{"id": "a", "v": 1}, {"id": "  ", "v": 2}, {"v": 3}]
    assert core.rows_to_table(rows, lambda r: {"v": r["v"]}) == {"a": {"v": 1}}


@pytest.mark.parametrize(
    "value,expected",
    [(600, 600.0), ("600", 600.0), ("12.5", 12.5), ("param.h", "param.h"), ("  ", "")],
)
def test_coerce_dim(value, expected):
    assert core.coerce_dim(value) == expected


# --- unit-conversion helpers ------------------------------------------------
def test_conv_num_round_trip_is_stable():
    assert _conv_num(2440, "mm", "inch") == pytest.approx(96.063)
    # round-trips back with no meaningful drift (sub-micron)
    assert _conv_num(_conv_num(2440, "mm", "inch"), "inch", "mm") == pytest.approx(2440.0, abs=1e-6)


@pytest.mark.parametrize(
    "value,old,new,expected",
    [
        ("600", "mm", "inch", "23.622"),
        ("param.h", "mm", "inch", "param.h"),
        ("23 1/2", "inch", "mm", "23 1/2"),
        ("", "mm", "inch", ""),
    ],
)
def test_conv_text_cell(value, old, new, expected):
    assert _conv_text_cell(value, old, new) == expected


@pytest.mark.parametrize("units,horizontal,vertical", [("mm", "25.4", "203.2"), ("inch", "1", "8")])
def test_sheet_dimensions_match_vector_labels_and_rotated_cut_sizes(units, horizontal, vertical):
    project = Project.model_validate(
        {
            "project": {"name": "Small parts", "units": units},
            "stock": {
                "ply": {
                    "material": "plywood",
                    "length": 1000,
                    "width": 500,
                    "thickness": 18,
                    "quantity": 1,
                }
            },
            "assembly": {
                "cabinet": {
                    "quantity": 2,
                    "prototype": True,
                    "parts": [
                        {
                            "id": 7,
                            "name": "strip <small>",
                            "stock": "plywood",
                            "length": 200,
                            "width": 23.4,
                            "quantity": 1,
                            "oversize": {"length": 1.6, "width": 1},
                        }
                    ],
                }
            },
            "options": {"cut_method": "free"},
        }
    )
    inst = expand(project).instances[0]
    rotated = Placement(inst, 0, 0, inst.width, inst.length, True)
    upright = Placement(inst, 100, 0, inst.length, inst.width, False)
    second_copy = replace(upright, instance=replace(inst, assembly_index=1), y=100)
    sheet = Sheet(
        "ply",
        0,
        1000,
        500,
        (rotated, replace(rotated, x=50), upright, second_copy),
    )

    rows = _sheet_dimension_rows(sheet, project)

    suffix = "in" if units == "inch" else "mm"
    assert rows[0] == {
        "Label": "PA7",
        "Part": "strip <small>",
        "Assembly": "cabinet",
        "Copy": "1/2",
        f"Horizontal ({suffix})": horizontal,
        f"Vertical ({suffix})": vertical,
        "Rotated": "R",
        "Qty": 2,
    }
    assert len(rows) == 3
    assert rows[1][f"Horizontal ({suffix})"] == vertical
    assert rows[1][f"Vertical ({suffix})"] == horizontal
    assert rows[1]["Rotated"] == ""
    assert rows[2]["Label"] == "A7"
    assert rows[2]["Copy"] == "2/2"

    fig = render_figures(
        Solution("test", (sheet,), ()), project, for_screen=True, include_summary=False
    )[0]
    svg = ElementTree.fromstring(_fig_svg(fig))
    ns = {"svg": "http://www.w3.org/2000/svg"}
    texts = [node.text for node in svg.findall(".//svg:text", ns)]
    assert "PA7" in texts
    assert "A7" in texts
    assert ("25" if units == "mm" else "1.000") in texts
    assert ("203" if units == "mm" else "8.000") in texts
    assert not svg.findall(".//svg:image", ns)


# --- AppTest smoke ----------------------------------------------------------
def _set_cell(at, state_key, row_index, col, value):
    """Edit a custom-grid cell via its per-cell widget key, then rerun."""
    uid = at.session_state[state_key][row_index]["_uid"]
    at.session_state[f"{state_key}~{uid}~{col}"] = value
    at.run()


def _click(at, key):
    for b in at.button:
        if b.proto.id.endswith(key) or getattr(b, "key", None) == key:
            return b.click().run()
    raise AssertionError(f"button {key!r} not found")


def test_app_renders_without_error():
    at = AppTest.from_file(APP, default_timeout=90).run()
    assert not at.exception
    assert at.session_state["view"] == "📐 Setup"  # starts on the Setup view


def test_optimize_navigates_to_results_and_solves():
    """Pressing Optimize must switch to the Results view and produce a result."""
    at = AppTest.from_file(APP, default_timeout=120).run()
    for b in at.button:
        if "Optimize" in b.label:
            b.click()
    at.run()
    assert at.session_state["view"] == "📊 Results"
    assert not at.session_state["pending_solve"]  # solve ran (flag cleared)
    assert "result" in at.session_state and at.session_state["result"]  # noqa: RUF019
    assert not at.exception
    assert any("Horizontal (mm)" in table.value.columns for table in at.dataframe)


def test_results_show_sheets_used_by_stock():
    project_file = REPO_ROOT / "benchmarks" / "projects" / "kitchen-v2.toml"
    at = AppTest.from_file(APP, default_timeout=120).run()
    at.file_uploader[0].upload(project_file.name, project_file.read_bytes(), "application/toml")
    at.run()
    for button in at.button:
        if "Optimize" in button.label:
            button.click()
    at.run()
    assert not at.exception
    solution, _ = at.session_state["result"]
    sheets_per_stock = solution.sheets_per_stock()
    metrics = {m.label: m.value for m in at.metric}
    for stock, thickness in {"plywood-18mm": 18, "plywood-15mm": 15, "plywood-12mm": 12}.items():
        assert metrics[stock] == f"{sheets_per_stock[stock]} x {thickness} mm"


@pytest.mark.parametrize(
    "units,thickness,expected",
    [("mm", 18.5, "18.5 mm"), ("inch", 0.75, "0.75 in")],
)
def test_sheet_breakdown_distinguishes_stocks_and_offcuts(units, thickness, expected):
    raw = {
        "project": {"name": "test", "units": units},
        "stock": {
            "ply": {
                "material": "p",
                "length": 96,
                "width": 48,
                "thickness": thickness,
                "quantity": 3,
            },
            "unused": {
                "material": "p",
                "length": 96,
                "width": 48,
                "thickness": thickness,
                "quantity": 1,
            },
        },
        "offcut": {
            "scrap": {
                "material": "p",
                "length": 48,
                "width": 24,
                "thickness": thickness,
                "quantity": 1,
            },
        },
        "assembly": {
            "a": {
                "parts": [
                    {"stock": "p", "name": "panel", "length": 12, "width": 12, "quantity": 1}
                ],
            }
        },
    }
    project = core.project_from_raw(raw)
    sheets = tuple(
        Sheet(stock_id=stock_id, index=index, length=100, width=100, placements=())
        for stock_id, index in [("ply", 0), ("scrap", 0), ("ply", 1)]
    )
    solution = Solution(strategy="test", sheets=sheets, unplaced=())
    assert _sheet_breakdown(solution, project) == [
        (
            "p",
            f"2 x {expected}",
            "Sheet size: 96.000 x 48.000 in · stock ply"
            if units == "inch"
            else "Sheet size: 96 x 48 mm · stock ply",
        ),
        (
            "p · reclaimed offcut",
            f"1 x {expected}",
            "Sheet size: 48.000 x 24.000 in · stock scrap"
            if units == "inch"
            else "Sheet size: 48 x 24 mm · stock scrap",
        ),
    ]
    assert _sheet_breakdown(Solution(strategy="test", sheets=(), unplaced=()), project) == []


def test_units_toggle_converts_and_round_trips():
    at = AppTest.from_file(APP, default_timeout=90).run()
    at.session_state["opt_work"] = {
        "rail_length": 2800,
        "tools": {
            "table_saw": {
                "max_cut_span": 800,
                "max_piece_long_side": 1200,
                "setup_s": 30,
            }
        },
    }
    at.radio[0].set_value("inch").run()
    assert at.session_state["units"] == "inch"
    assert at.session_state["g_stock"][0]["length"] == pytest.approx(96.063)
    work = at.session_state["opt_work"]
    assert work["rail_length"] == pytest.approx(2800 / 25.4)
    assert work["tools"]["table_saw"]["max_cut_span"] == pytest.approx(800 / 25.4, abs=1e-4)
    assert work["tools"]["table_saw"]["max_piece_long_side"] == pytest.approx(1200 / 25.4, abs=1e-4)
    assert work["tools"]["table_saw"]["setup_s"] == 30
    at.radio[0].set_value("mm").run()
    # round-trips cleanly back to the original (no drift)
    assert at.session_state["g_stock"][0]["length"] == pytest.approx(2440.0, abs=1e-6)
    assert not at.exception


def test_one_click_row_delete():
    at = AppTest.from_file(APP, default_timeout=90).run()
    before = len(at.session_state["g_stock"])
    uid = at.session_state["g_stock"][0]["_uid"]
    _click(at, f"g_stock~del~{uid}")
    assert len(at.session_state["g_stock"]) == before - 1
    assert not at.exception


def test_add_row_button():
    at = AppTest.from_file(APP, default_timeout=90).run()
    before = len(at.session_state["g_stock"])
    _click(at, "g_stock~add")
    assert len(at.session_state["g_stock"]) == before + 1
    assert not at.exception


_MM_PROJECT = """
[project]
name = "t"
units = "mm"
[stock.ply]
material = "p"
length = 2440
width = 1220
thickness = 18
quantity = 5
[assembly.a]
parts = [{ name = "s", length = 600, width = 300, quantity = 2, stock = "p" }]
"""


def test_auto_save_opens_without_rewrite_then_saves_edits(tmp_path):
    """Launching with a path must not rewrite the file on open, but must
    auto-save once the user edits something."""
    import sys

    f = tmp_path / "p.toml"
    f.write_text(_MM_PROJECT)
    original = f.read_text()
    saved = sys.argv
    try:
        sys.argv = ["app.py", str(f)]
        at = AppTest.from_file(APP, default_timeout=90).run()
        assert at.session_state["toml_path"] is not None
        assert f.read_text() == original  # opening did not rewrite it
        # edit a stock dimension, rerun -> auto-saved
        _set_cell(at, "g_stock", 0, "length", 2500.0)
        assert f.read_text() != original
        assert "2500" in f.read_text()
        assert not at.exception
    finally:
        sys.argv = saved


def test_dropped_file_auto_saves_to_working_dir(tmp_path, monkeypatch):
    """A browser-dropped file has no disk path, so it auto-saves to CWD/<name>:
    opening doesn't write, but an edit does."""
    monkeypatch.chdir(tmp_path)
    at = AppTest.from_file(APP, default_timeout=90).run()
    at.file_uploader[0].upload("dropped.toml", _MM_PROJECT.encode(), "application/toml")
    at.run()
    target = (tmp_path / "dropped.toml").resolve()
    assert at.session_state["toml_path"] == target
    assert not target.exists()  # opening must not write
    _set_cell(at, "g_stock", 0, "length", 2500.0)
    assert target.exists()
    assert "2500" in target.read_text()
    assert not at.exception


# --- first-cut + edge-banding ----------------------------------------------
def test_first_cut_changes_layout():
    """Forcing the first guillotine cut horizontal vs vertical yields different
    layouts — verifies the option is plumbed through to the solver."""
    with open(REPO_ROOT / "benchmarks" / "projects" / "kitchen.toml", "rb") as f:
        raw = tomllib.load(f)

    def layout(direction):
        p = core.project_from_raw(raw)
        sol = core.solve(p, p.options.model_copy(update={"first_cut": direction}))
        return tuple(
            sorted(
                (s.index, round(pl.x, 1), round(pl.y, 1)) for s in sol.sheets for pl in s.placements
            )
        )

    assert layout("horizontal") != layout("vertical")


def test_gui_applies_edge_banding():
    """A global band thickness + per-part banded edges produce a banded project."""
    at = AppTest.from_file(APP, default_timeout=120).run()
    at.session_state["band_thickness"] = 2.0
    uid = at.session_state["g_parts__cabinet"][0]["_uid"]
    at.session_state[f"g_parts__cabinet~{uid}~banding"] = ["top", "left"]
    at.run()
    for b in at.button:
        if "Optimize" in b.label:
            b.click()
    at.run()
    assert "result" in at.session_state and at.session_state["result"]  # noqa: RUF019
    _sol, project = at.session_state["result"]
    assert project.banding  # a [banding.*] entry was created
    banded = [p for a in project.assembly.values() for p in a.parts if p.banding]
    assert banded and set(banded[0].banding) == {"top", "left"}
    assert not at.exception


# --- materials, assemblies, prototypes --------------------------------------
_LEGACY_PROJECT = """
[project]
name = "legacy"
[stock.ply]
material = "plywood"
length = 2440
width = 1220
thickness = 18
quantity = 5
[stock.hb]
material = "hardboard"
length = 2440
width = 1220
thickness = 6
quantity = 2
[assembly.cab]
stock = "plywood"
quantity = 2
parts = [
  { name = "side", length = 600, width = 300, quantity = 2 },
  { name = "back", length = 600, width = 600, quantity = 1, stock = "hardboard" },
  { name = "shelf", length = 560, width = 300, quantity = 1, stock = "oak" },
]
[options]
respect_grain = true
"""


def _upload(at, text, name="p.toml"):
    at.file_uploader[0].upload(name, text.encode(), "application/toml")
    at.run()


def test_legacy_assembly_material_moves_to_part_dropdowns(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    at = AppTest.from_file(APP, default_timeout=90).run()
    _upload(at, _LEGACY_PROJECT)
    assert not at.exception
    assert [r["stock"] for r in at.session_state["g_parts__cab"]] == [
        "plywood",
        "hardboard",
        "oak",
    ]
    assert "stock" not in at.session_state["g_asm"][0]
    notices = " ".join(info.value for info in at.info)
    assert "[assembly.cab].stock is obsolete" in notices
    assert "respect_grain is obsolete" in notices

    uid = at.session_state["g_parts__cab"][0]["_uid"]
    material = next(s for s in at.selectbox if s.key == f"g_parts__cab~{uid}~stock")
    assert material.options == ["plywood — 18 mm", "hardboard — 6 mm"]
    uid = at.session_state["g_parts__cab"][2]["_uid"]
    missing = next(s for s in at.selectbox if s.key == f"g_parts__cab~{uid}~stock")
    assert missing.options[-1] == "⚠ oak (not in stock)"


def test_set_material_for_all_parts_and_duplicate_assembly(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    at = AppTest.from_file(APP, default_timeout=90).run()
    _upload(at, _LEGACY_PROJECT)
    at.session_state["set_material__cab"] = "hardboard"
    _click(at, "set_material_apply__cab")
    assert {r["stock"] for r in at.session_state["g_parts__cab"]} == {"hardboard"}

    _click(at, "asm_duplicate")
    assert [m["id"] for m in at.session_state["g_asm"]] == ["cab", "cab-copy"]
    assert at.session_state["g_asm"][1]["quantity"] == 2
    assert at.session_state["asm_pick"] == "cab-copy"
    original = at.session_state["g_parts__cab"]
    copy = at.session_state["g_parts__cab-copy"]
    assert [r["name"] for r in copy] == [r["name"] for r in original]
    assert {r["_uid"] for r in copy}.isdisjoint(r["_uid"] for r in original)
    assert not at.exception


def test_prototype_all_without_fill_marks_every_assembly():
    at = AppTest.from_file(APP, default_timeout=120).run()
    at.session_state["run_prototype"] = True
    at.session_state["run_prototype_all"] = True
    at.session_state["run_prototype_fill"] = False
    at.run()
    for b in at.button:
        if "Optimize" in b.label:
            b.click()
    at.run()
    assert not at.exception
    solution, project = at.session_state["result"]
    assert all(asm.prototype for asm in project.assembly.values())
    assert solution.parts_placed == 2


def test_solver_settings_survive_switch_to_results():
    at = AppTest.from_file(APP, default_timeout=120).run()
    at.number_input(key="opt_kerf").set_value(5.0).run()
    for b in at.button:
        if "Optimize" in b.label:
            b.click()
    at.run()
    _solution, project = at.session_state["result"]
    assert project.options.kerf == 5.0
