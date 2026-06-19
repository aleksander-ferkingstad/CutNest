"""Tests for the optional Streamlit GUI.

Split in two: the Streamlit-free `core` layer + the app's pure unit-conversion
helpers (fast, no session), and a few `AppTest` smoke runs that drive the real
widget tree (units toggle, one-click row delete). Skipped entirely when the
GUI extra is not installed.
"""

from __future__ import annotations

import tomllib

import pytest

pytest.importorskip("tomli_w")
pytest.importorskip("streamlit")

from streamlit.testing.v1 import AppTest

from cutnest.gui import core
from cutnest.gui.app import _conv_num, _conv_text_cell
from cutnest.loader import ProjectError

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
            "a": {"stock": "p", "parts": [{"name": "x", "length": 24, "width": 12, "quantity": 2}]}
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


def test_units_toggle_converts_and_round_trips():
    at = AppTest.from_file(APP, default_timeout=90).run()
    at.radio[0].set_value("inch").run()
    assert at.session_state["units"] == "inch"
    assert at.session_state["g_stock"][0]["length"] == pytest.approx(96.063)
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
stock = "p"
parts = [{ name = "s", length = 600, width = 300, quantity = 2 }]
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
