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
def test_app_renders_without_error():
    at = AppTest.from_file(APP, default_timeout=90).run()
    assert not at.exception
    assert [t.label for t in at.tabs] == ["📐 Setup", "📊 Results"]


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
    wkey = f"g_stock__ed__{at.session_state['g_stock__v']}"
    at.session_state[wkey] = {
        "edited_rows": {0: {"__del__": True}},
        "added_rows": [],
        "deleted_rows": [],
    }
    at.run()
    assert len(at.session_state["g_stock"]) == before - 1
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
        at.session_state["g_stock"][0]["length"] = 2500.0
        at.run()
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
    at.session_state["g_stock"][0]["length"] = 2500.0
    at.run()
    assert target.exists()
    assert "2500" in target.read_text()
    assert not at.exception
