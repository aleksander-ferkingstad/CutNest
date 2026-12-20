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
    _setting_reference_rows,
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


def test_update_toml_preserves_unchanged_part_comments_when_rows_change():
    source = """[assembly.a]
parts = [
  { name = "first", length = 10 }, # keep this
  { name = "second", length = 20 }, # remove this
]
"""
    previous = tomllib.loads(source)
    current = {
        "assembly": {
            "a": {
                "parts": [
                    {"name": "first", "length": 10},
                    {"name": "third", "length": 30},
                    {"name": "fourth", "length": 40},
                ]
            }
        }
    }
    updated = core.update_project_toml(source, previous, current)
    assert tomllib.loads(updated) == current
    assert "# keep this" in updated
    assert "# remove this" not in updated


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
        ("23 1/2", "inch", "mm", "596.9"),
        ("", "mm", "inch", ""),
    ],
)
def test_conv_text_cell(value, old, new, expected):
    assert _conv_text_cell(value, old, new) == expected


@pytest.mark.parametrize(
    "units,horizontal,vertical", [("mm", "25.400056", "203.2"), ("inch", "1.000002", "8")]
)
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
                            "width": 23.400056,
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
    assert horizontal in texts
    assert vertical in texts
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


@pytest.mark.slow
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
    solution, project = at.session_state["result"]
    sheets_per_stock = solution.sheets_per_stock()
    metrics = {m.label: m.value for m in at.metric}
    for stock, thickness in {"plywood-18mm": 18, "plywood-15mm": 15, "plywood-12mm": 12}.items():
        assert metrics[stock] == (
            f"{sheets_per_stock[stock]}/{project.stock[stock].quantity} x {thickness} mm"
        )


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
            f"2/3 x {expected}",
            "Sheet size: 96.000 x 48.000 in · stock ply"
            if units == "inch"
            else "Sheet size: 96 x 48 mm · stock ply",
        ),
        (
            "p · reclaimed offcut",
            f"1/1 x {expected}",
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


def test_units_toggle_converts_fractional_part_and_hidden_oversize():
    at = AppTest.from_file(APP, default_timeout=90).run()
    text = _MM_PROJECT.replace('units = "mm"', 'units = "inch"').replace(
        'name = "s", length = 600, width = 300',
        'name = "s", length = "23 1/2", width = 12, oversize = { length = "1/2", width = "1/4" }',
    )
    _upload(at, text)
    at.radio[0].set_value("mm").run()
    row = at.session_state["g_parts__a"][0]
    assert float(row["length"]) == pytest.approx(596.9)
    assert float(row["_original"]["oversize"]["length"]) == pytest.approx(12.7)
    assert float(row["_original"]["oversize"]["width"]) == pytest.approx(6.35)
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


def test_project_file_controls_are_at_top_and_options_start_collapsed(tmp_path, monkeypatch):
    import sys

    monkeypatch.setattr(sys, "argv", ["app.py"])
    monkeypatch.chdir(tmp_path)
    at = AppTest.from_file(APP, default_timeout=90).run()
    expected = ["Upload a TOML project", "Save to (absolute path)", "Save", "Units", "View"]

    def control_order():
        return [label for element in at if (label := getattr(element, "label", None)) in expected]

    assert control_order() == expected
    assert any(expander.label == "Solver options" for expander in at.expander)
    assert all(not expander.proto.expanded for expander in at.expander)
    at.session_state["view"] = "📊 Results"
    at.run()
    assert control_order() == expected
    assert not at.exception


def test_online_project_copy_updates_without_exposing_a_server_path(tmp_path, monkeypatch):
    import sys

    monkeypatch.setattr(sys, "argv", ["app.py", "--online"])
    monkeypatch.chdir(tmp_path)
    at = AppTest.from_file(APP, default_timeout=90).run()
    assert not any(widget.label == "Save to (absolute path)" for widget in at.text_input)
    at.number_input(key="opt_trim_edge").set_value(8.0).run()
    assert tomllib.loads(at.session_state["_browser_text"])["options"]["trim_edge"] == 8
    assert at.session_state["toml_path"] is None
    assert not at.exception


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


def test_uploaded_project_auto_saves_each_edit_after_first_save(tmp_path, monkeypatch):
    import sys

    monkeypatch.setattr(sys, "argv", ["app.py"])
    monkeypatch.chdir(tmp_path)
    target = tmp_path / "project.toml"
    original = _MM_PROJECT + "\n# keep this comment\n"
    target.write_text(original)
    at = AppTest.from_file(APP, default_timeout=90).run()
    assert not any(button.label == "Open project" for button in at.button)
    _upload(at, original, "project.toml")
    assert at.session_state["toml_path"] is None
    assert target.read_text() == original
    _set_cell(at, "g_stock", 0, "length", 2500.0)
    assert target.read_text() == original
    _save_project(at, target)
    assert at.session_state["toml_path"] == target
    assert tomllib.loads(target.read_text())["stock"]["ply"]["length"] == 2500
    _set_cell(at, "g_parts__a", 0, "length", "650")
    assert tomllib.loads(target.read_text())["assembly"]["a"]["parts"][0]["length"] == 650
    at.number_input(key="opt_trim_edge").set_value(8.0).run()
    assert tomllib.loads(target.read_text())["options"]["trim_edge"] == 8
    assert "# keep this comment" in target.read_text()
    assert not at.exception


def test_upload_from_results_requires_explicit_save_before_writing(tmp_path, monkeypatch):
    import sys

    monkeypatch.setattr(sys, "argv", ["app.py"])
    monkeypatch.chdir(tmp_path)
    target = tmp_path / "project.toml"
    target.write_text(_MM_PROJECT)
    at = AppTest.from_file(APP, default_timeout=90).run()
    at.session_state["view"] = "📊 Results"
    at.run()
    _upload(at, _MM_PROJECT, "project.toml")
    assert at.session_state["view"] == "📐 Setup"
    assert at.session_state["toml_path"] is None
    _set_cell(at, "g_stock", 0, "length", 2500.0)
    assert target.read_text() == _MM_PROJECT
    _save_project(at, target)
    assert tomllib.loads(target.read_text())["stock"]["ply"]["length"] == 2500
    assert not at.exception


def test_upload_resets_save_target_and_detects_external_edits_after_saving(tmp_path, monkeypatch):
    import sys

    monkeypatch.setattr(sys, "argv", ["app.py"])
    monkeypatch.chdir(tmp_path)
    first = tmp_path / "first.toml"
    second = tmp_path / "second.toml"
    first.write_text(_MM_PROJECT)
    second.write_text(_MM_PROJECT.replace('name = "t"', 'name = "second"'))
    at = AppTest.from_file(APP, default_timeout=90).run()
    _upload(at, first.read_text(), "first.toml")
    _save_project(at, first)
    _set_cell(at, "g_stock", 0, "length", 2500.0)
    first_saved = first.read_text()

    second_source = second.read_text()
    _upload(at, second_source, "second.toml")
    assert at.session_state["toml_path"] is None
    assert at.text_input(key="save_path").value == ""
    _set_cell(at, "g_stock", 0, "length", 2600.0)
    assert first.read_text() == first_saved
    assert second.read_text() == second_source
    _save_project(at, second)
    assert tomllib.loads(second.read_text())["stock"]["ply"]["length"] == 2600

    external = second.read_text() + "\n# edited elsewhere\n"
    second.write_text(external)
    _set_cell(at, "g_stock", 0, "length", 2700.0)
    assert second.read_text() == external
    assert any("changed outside CutNest" in error.value for error in at.error)
    assert not at.exception


def test_auto_save_trim_preserves_kitchen_parts(tmp_path, monkeypatch):
    import sys

    source = REPO_ROOT / "benchmarks" / "projects" / "kitchen-v2.toml"
    target = tmp_path / "kitchen-v2.toml"
    target.write_text("# preserved kitchen comment\n" + source.read_text())
    original = tomllib.loads(target.read_text())
    monkeypatch.setattr(sys, "argv", ["app.py", str(target)])
    at = AppTest.from_file(APP, default_timeout=120).run()
    assert at.number_input(key="opt_trim_edge").value == 10
    at.number_input(key="opt_trim_edge").set_value(8.0).run()
    saved = tomllib.loads(target.read_text())
    assert saved["options"]["trim_edge"] == 8
    assert (
        saved["assembly"]["60cm-cabinet"]["parts"] == original["assembly"]["60cm-cabinet"]["parts"]
    )
    assert "# preserved kitchen comment" in target.read_text()
    _set_cell(at, "g_parts__60cm-cabinet", 0, "length", "790")
    saved = tomllib.loads(target.read_text())
    assert saved["assembly"]["60cm-cabinet"]["parts"][0]["id"] == 1
    assert saved["assembly"]["60cm-cabinet"]["parts"][0]["length"] == 790
    assert "# preserved kitchen comment" in target.read_text()


def test_auto_save_does_not_overwrite_external_edits(tmp_path, monkeypatch):
    import sys

    target = tmp_path / "p.toml"
    target.write_text(_MM_PROJECT)
    monkeypatch.setattr(sys, "argv", ["app.py", str(target)])
    at = AppTest.from_file(APP, default_timeout=90).run()
    external = _MM_PROJECT + "\n# edited elsewhere\n"
    target.write_text(external)
    at.number_input(key="opt_trim_edge").set_value(8.0).run()
    assert target.read_text() == external
    assert any("changed outside CutNest" in error.value for error in at.error)


def test_auto_save_preserves_unedited_part_details_and_bands(tmp_path, monkeypatch):
    import sys

    text = (
        _MM_PROJECT.replace(
            '{ name = "s", length = 600, width = 300, quantity = 2, stock = "p" }',
            '{ id = 4, name = "s", length = 600, width = 300, quantity = 2, '
            'stock = "p", oversize = { length = 3, width = 5 }, '
            'banding = { top = "thin", left = "thick" } }',
        )
        + """
[banding.thin]
thickness = 1
cost = 10
[banding.thick]
thickness = 2
cost = 20
[offcut.scrap]
material = "p"
length = 1000
width = 500
thickness = 18
grain = "width"
[options]
trim_edge = 10
min_reusable_side = 75
max_reusable_side = 700
"""
    )
    target = tmp_path / "detailed.toml"
    target.write_text(text)
    original = tomllib.loads(text)
    monkeypatch.setattr(sys, "argv", ["app.py", str(target)])
    at = AppTest.from_file(APP, default_timeout=120).run()
    at.number_input(key="opt_trim_edge").set_value(8.0).run()
    saved = tomllib.loads(target.read_text())
    assert saved["assembly"]["a"]["parts"] == original["assembly"]["a"]["parts"]
    assert saved["banding"] == original["banding"]
    assert saved["offcut"]["scrap"]["grain"] == "width"
    assert saved["options"]["min_reusable_side"] == 75
    assert saved["options"]["max_reusable_side"] == 700


def test_purchase_sheet_choice_is_saved_in_project():
    at = AppTest.from_file(APP, default_timeout=120).run()
    text = (
        _MM_PROJECT
        + """
[stock.large]
material = "p"
length = 3000
width = 1500
thickness = 18
quantity = 0
"""
    )
    _upload(at, text)
    at.selectbox(key="purchase_sheet__p").set_value("large").run()
    for button in at.button:
        if "Optimize" in button.label:
            button.click()
    at.run()
    _, project = at.session_state["result"]
    assert project.stock["large"].purchase
    assert not project.stock["ply"].purchase


def test_dropped_file_requires_explicit_save_location(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    at = AppTest.from_file(APP, default_timeout=90).run()
    at.file_uploader[0].upload("dropped.toml", _MM_PROJECT.encode(), "application/toml")
    at.run()
    target = (tmp_path / "dropped.toml").resolve()
    assert at.session_state["toml_path"] is None
    _set_cell(at, "g_stock", 0, "length", 2500.0)
    assert not target.exists()
    _save_project(at, target)
    assert target.exists()
    assert "2500" in target.read_text()
    _set_cell(at, "g_stock", 0, "length", 2600.0)
    assert tomllib.loads(target.read_text())["stock"]["ply"]["length"] == 2600
    assert not at.exception


def test_upload_can_save_to_original_without_losing_comments(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    source = _MM_PROJECT.replace('name = "s"', 'id = 7, name = "s"') + "\n# original comment\n"
    target = tmp_path / "source.toml"
    target.write_text(source)
    at = AppTest.from_file(APP, default_timeout=90).run()
    _upload(at, source, "source.toml")
    at.number_input(key="opt_trim_edge").set_value(8.0).run()
    _save_project(at, target)
    assert "# original comment" in target.read_text()
    assert tomllib.loads(target.read_text())["options"]["trim_edge"] == 8
    assert tomllib.loads(target.read_text())["assembly"]["a"]["parts"][0]["id"] == 7
    assert not at.exception


def test_upload_does_not_overwrite_different_existing_project(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    target = tmp_path / "other.toml"
    target.write_text("# another project\n")
    at = AppTest.from_file(APP, default_timeout=90).run()
    _upload(at, _MM_PROJECT)
    _save_project(at, target)
    assert target.read_text() == "# another project\n"
    assert any("already exists and differs" in error.value for error in at.error)
    assert at.session_state["toml_path"] is None


def test_save_without_a_path_reports_an_error_and_does_not_enable_auto_save(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    at = AppTest.from_file(APP, default_timeout=90).run()
    next(button for button in at.button if button.label == "Save").click().run()
    assert at.error
    assert at.session_state["toml_path"] is None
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


def _save_project(at, path):
    at.text_input(key="save_path").set_value(str(path)).run()
    next(button for button in at.button if button.label == "Save").click().run()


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


def test_all_assemblies_are_visible_and_can_be_duplicated(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    at = AppTest.from_file(APP, default_timeout=90).run()
    _upload(at, _LEGACY_PROJECT)
    _click(at, "asm_duplicate__cab")
    assert [m["id"] for m in at.session_state["g_asm"]] == ["cab", "cab-copy"]
    assert at.session_state["g_asm"][1]["quantity"] == 2
    original = at.session_state["g_parts__cab"]
    copy = at.session_state["g_parts__cab-copy"]
    assert [r["name"] for r in copy] == [r["name"] for r in original]
    assert {r["_uid"] for r in copy}.isdisjoint(r["_uid"] for r in original)
    assert any("Assembly: cab-copy" in m.value for m in at.markdown)
    for aid, rows in (("cab", original), ("cab-copy", copy)):
        assert any(s.key == f"g_parts__{aid}~{rows[0]['_uid']}~stock" for s in at.selectbox)
    assert not any(s.label == "Edit parts for assembly" for s in at.selectbox)
    assert not any("Set material for all" in s.label for s in at.selectbox)
    _set_cell(at, "g_parts__cab-copy", 0, "stock", "hardboard")
    assert at.session_state["g_parts__cab-copy"][0]["stock"] == "hardboard"
    assert at.session_state["g_parts__cab"][0]["stock"] == "plywood"
    assert not at.exception


def test_renaming_assembly_keeps_its_parts():
    at = AppTest.from_file(APP, default_timeout=90).run()
    _set_cell(at, "g_asm", 0, "id", "new-name")
    assert at.session_state["g_parts__new-name"][0]["name"] == "side"
    assert any("Assembly: new-name" in m.value for m in at.markdown)
    _set_cell(at, "g_parts__new-name", 0, "name", "edited side")
    _set_cell(at, "g_asm", 0, "id", "cabinet")
    assert at.session_state["g_parts__cabinet"][0]["name"] == "edited side"
    assert not at.exception


def test_assembly_inclusion_is_saved_and_controls_the_plan(tmp_path, monkeypatch):
    import sys

    text = (
        _MM_PROJECT
        + """
[assembly.tray]
prototype = true
parts = [{ id = 4, name = "tray", length = 200, width = 100, quantity = 1, stock = "p" }]
"""
    )
    target = tmp_path / "project.toml"
    target.write_text(text)
    monkeypatch.setattr(sys, "argv", ["app.py", str(target)])
    at = AppTest.from_file(APP, default_timeout=120).run()
    tray_uid = at.session_state["g_asm"][1]["_uid"]
    assembly_uid = at.session_state["g_asm"][0]["_uid"]
    tray_exclude = f"g_asm~{tray_uid}~exclude"
    assembly_exclude = f"g_asm~{assembly_uid}~exclude"
    assert not at.checkbox(key=tray_exclude).value
    elements = list(at)
    overview = next(
        i
        for i, element in enumerate(elements)
        if element.type == "caption" and getattr(element, "value", None) == "Exclude"
    )
    first_details = next(
        i
        for i, element in enumerate(elements)
        if element.type == "markdown" and "Assembly:" in getattr(element, "value", "")
    )
    for uid in (assembly_uid, tray_uid):
        id_index = next(
            i
            for i, element in enumerate(elements)
            if getattr(element, "key", None) == f"g_asm~{uid}~id"
        )
        check_index = next(
            i
            for i, element in enumerate(elements)
            if getattr(element, "key", None) == f"g_asm~{uid}~exclude"
        )
        assert overview < id_index < check_index < first_details
    assert [checkbox.key for checkbox in at.checkbox if checkbox.label == "Exclude"] == [
        assembly_exclude,
        tray_exclude,
    ]
    assert not any(
        button.label in {"Exclude from plan", "Include in plan", "Include only this"}
        for button in at.button
    )
    assert not at.radio(key="run_prototype_fill").disabled

    at.checkbox(key=tray_exclude).check().run()
    saved = tomllib.loads(target.read_text())
    assert saved["assembly"]["tray"]["enabled"] is False
    assert saved["assembly"]["tray"]["parts"][0]["id"] == 4
    assert any("Assembly: tray — excluded" in item.value for item in at.markdown)
    assert at.radio(key="run_prototype_fill").disabled

    at.checkbox(key=tray_exclude).uncheck().run()
    assert tomllib.loads(target.read_text())["assembly"]["tray"]["enabled"]
    assert not at.radio(key="run_prototype_fill").disabled
    at.checkbox(key=assembly_exclude).check().run()
    saved = tomllib.loads(target.read_text())
    assert not saved["assembly"]["a"]["enabled"]
    assert saved["assembly"]["tray"]["enabled"]
    reopened = AppTest.from_file(APP, default_timeout=120).run()
    assert [row["enabled"] for row in reopened.session_state["g_asm"]] == [False, True]
    assert [
        reopened.checkbox(key=f"g_asm~{row['_uid']}~exclude").value
        for row in reopened.session_state["g_asm"]
    ] == [True, False]
    next(button for button in reopened.button if "Optimize" in button.label).click().run()
    solution, project = reopened.session_state["result"]
    assert project.assembly["tray"].prototype
    assert solution.parts_placed == 1
    assert {p.instance.assembly_id for sheet in solution.sheets for p in sheet.placements} == {
        "tray"
    }
    reopened.session_state["view"] = "📐 Setup"
    reopened.run()
    assert [
        reopened.checkbox(key=f"g_asm~{row['_uid']}~exclude").value
        for row in reopened.session_state["g_asm"]
    ] == [True, False]
    assert not reopened.exception


def test_assembly_overview_exclusion_follows_edited_rows():
    at = AppTest.from_file(APP, default_timeout=90).run()
    _upload(
        at,
        _MM_PROJECT
        + """
[assembly.tray]
parts = [{ name = "tray", length = 200, width = 100, quantity = 1, stock = "p" }]
""",
    )
    first_uid = at.session_state["g_asm"][0]["_uid"]
    tray_uid = at.session_state["g_asm"][1]["_uid"]
    at.checkbox(key=f"g_asm~{tray_uid}~exclude").check().run()
    _set_cell(at, "g_asm", 1, "id", "tray-renamed")
    assert at.checkbox(key=f"g_asm~{tray_uid}~exclude").value

    _click(at, "asm_duplicate__tray-renamed")
    copy = at.session_state["g_asm"][2]
    assert copy["id"] == "tray-renamed-copy"
    assert at.checkbox(key=f"g_asm~{copy['_uid']}~exclude").value
    _click(at, f"g_asm~del~{first_uid}")
    assert at.checkbox(key=f"g_asm~{tray_uid}~exclude").value
    assert at.checkbox(key=f"g_asm~{copy['_uid']}~exclude").value

    _click(at, "g_asm~add")
    new_row = at.session_state["g_asm"][-1]
    assert new_row["enabled"]
    assert not at.checkbox(key=f"g_asm~{new_row['_uid']}~exclude").value
    assert not at.exception


@pytest.mark.parametrize("available,short", [(0, 2), (1, 1)])
def test_shortage_is_visible_in_results(available, short):
    at = AppTest.from_file(APP, default_timeout=120).run()
    _set_cell(at, "g_stock", 0, "quantity", available)
    _set_cell(at, "g_parts__cabinet", 0, "length", "2000")
    _set_cell(at, "g_parts__cabinet", 0, "width", "1000")
    for button in at.button:
        if "Optimize" in button.label:
            button.click()
    at.run()
    solution, _ = at.session_state["result"]
    assert solution.parts_placed == 2
    assert solution.extra_stock == {"ply18": short}
    assert any("Additional full sheets needed" in w.value for w in at.warning)
    assert any(f"2/{available}" in m.value for m in at.metric)
    assert not at.exception


def test_marked_assembly_is_prototyped_without_a_global_toggle():
    at = AppTest.from_file(APP, default_timeout=120).run()
    _set_cell(at, "g_asm", 0, "quantity", 2)
    _set_cell(at, "g_asm", 0, "prototype", True)
    at.session_state["run_prototype_fill"] = False
    at.run()
    for b in at.button:
        if "Optimize" in b.label:
            b.click()
    at.run()
    assert not at.exception
    solution, project = at.session_state["result"]
    assert all(asm.prototype for asm in project.assembly.values())
    assert solution.parts_placed == 4
    assert all(p.instance.assembly_index == 0 for p in solution.sheets[0].placements)


def test_settings_comparison_selects_and_saves_two_stages_at_equal_yield(tmp_path, monkeypatch):
    import sys

    target = tmp_path / "project.toml"
    target.write_text(_MM_PROJECT + "\n[options]\ncut_stages = 3\nfirst_cut = 'horizontal'\n")
    monkeypatch.setattr(sys, "argv", ["app.py", str(target)])
    at = AppTest.from_file(APP, default_timeout=120).run()
    next(button for button in at.button if button.label == "Find simplest settings").click().run()
    assert not at.exception
    comparison = at.session_state["settings_result"]
    assert comparison.selected.options.cut_stages == 2
    assert comparison.selected.options.first_cut == "horizontal"
    assert all(trial.options.first_cut == "horizontal" for trial in comparison.trials)
    assert comparison.selected.solution.parts_placed == 2
    assert tomllib.loads(target.read_text())["options"]["cut_stages"] == 3
    next(button for button in at.button if button.label == "Apply these settings").click().run()
    assert tomllib.loads(target.read_text())["options"]["cut_stages"] == 2
    assert (
        tomllib.loads(target.read_text())["assembly"]["a"]["parts"]
        == tomllib.loads(_MM_PROJECT)["assembly"]["a"]["parts"]
    )


@pytest.mark.parametrize("objective,expected_stock", [("cost", "large"), ("sheets", "small")])
def test_settings_comparison_preserves_the_selected_material_objective(
    monkeypatch, objective, expected_stock
):
    raw = tomllib.loads(_MM_PROJECT)
    raw["stock"]["ply"]["cost"] = 10
    raw["stock"]["ply"]["length"] = 500
    raw["stock"]["ply"]["width"] = 500
    raw["stock"]["small"] = raw["stock"].pop("ply")
    raw["stock"]["large"] = {**raw["stock"]["small"], "length": 1000, "width": 1000, "cost": 1}
    raw["assembly"]["a"]["parts"] = [
        {"name": "p", "length": 100, "width": 100, "quantity": 1, "stock": "p"}
    ]
    raw["options"] = {"objective": objective}
    project = core.project_from_raw(raw)

    class Solver:
        name = "test"

        def available(self):
            return True

        def solve(self, plan, options):
            stock_id = "large" if options.first_cut == "horizontal" else "small"
            stock = plan.stocks[stock_id]
            placement = Placement(plan.instances[0], 0, 0, 100, 100, False)
            return Solution(
                self.name, (Sheet(stock_id, 0, stock.length, stock.width, (placement,)),), ()
            )

    monkeypatch.setattr(core, "pool_for", lambda method: (Solver(),))
    monkeypatch.setattr(core, "prepare_strategy", lambda strategy, *args, **kwargs: strategy)
    result = core.optimize_settings(project, project.options)
    assert result.selected.options.objective == objective
    assert result.selected.solution.sheets[0].stock_id == expected_stock
    assert all(
        choice.trial.solution.sheets[0].stock_id == expected_stock for choice in result.choices
    )


def test_settings_comparison_keeps_current_plan_if_staging_cannot_be_verified(monkeypatch):
    project = core.project_from_raw(tomllib.loads(_MM_PROJECT))

    class Solver:
        name = "test"

        def available(self):
            return True

        def solve(self, plan, options):
            placements = tuple(
                Placement(part, index * 600, 0, 600, 300, False)
                for index, part in enumerate(plan.instances)
            )
            return Solution(self.name, (Sheet("ply", 0, 2440, 1220, placements),), ())

    monkeypatch.setattr(core, "pool_for", lambda method: (Solver(),))
    monkeypatch.setattr(core, "prepare_strategy", lambda strategy, *args, **kwargs: strategy)
    monkeypatch.setattr(core, "supports_stages", lambda sheet, options: False)
    result = core.optimize_settings(project, project.options)
    assert result.warnings
    assert result.selected.options == project.options
    assert result.selected.solution.parts_placed == 2


@pytest.mark.parametrize(
    "effort,expected_direction,choice_directions",
    [
        ([(3, 3), (2, 4), (4, 2)], "horizontal", ["horizontal", "vertical", "any"]),
        ([(3, 3), (4, 4), (4, 5)], "any", ["any"]),
    ],
)
def test_settings_comparison_exposes_only_non_dominated_tradeoffs(
    monkeypatch, effort, expected_direction, choice_directions
):
    from types import SimpleNamespace

    project = core.project_from_raw(tomllib.loads(_MM_PROJECT))

    class Solver:
        name = "test"

        def available(self):
            return True

        def solve(self, plan, options):
            index = ("any", "horizontal", "vertical").index(options.first_cut)
            placements = tuple(
                Placement(part, offset * 603, 0, 600, 300, False)
                for offset, part in enumerate(plan.instances)
            )
            return Solution(self.name, (Sheet("ply", index, 2440, 1220, placements),), ())

    def metrics(sheets, **kwargs):
        settings, cuts = effort[sheets[0].index]
        return SimpleNamespace(job_settings=settings, cuts=cuts)

    monkeypatch.setattr(core, "pool_for", lambda method: (Solver(),))
    monkeypatch.setattr(core, "prepare_strategy", lambda strategy, *args, **kwargs: strategy)
    monkeypatch.setattr(core, "estimate_manual_cut_metrics", metrics)
    result = core.optimize_settings(project, project.options)
    assert result.selected.options.first_cut == expected_direction
    assert result.selected.options.cut_stages == 2
    assert len(result.trials) == 48
    assert [choice.trial.options.first_cut for choice in result.choices] == choice_directions


@pytest.mark.parametrize(
    "baseline_stages,two_effort,three_effort,expected",
    [
        (3, (5, 9), (3, 6), 3),
        (2, (5, 9), (3, 6), 3),
        (3, (3, 6), (3, 6), 2),
        (3, (2, 7), (3, 6), 2),
    ],
)
def test_settings_comparison_ranks_effort_before_stages(
    monkeypatch, baseline_stages, two_effort, three_effort, expected
):
    from types import SimpleNamespace

    raw = tomllib.loads(_MM_PROJECT)
    raw["options"] = {"cut_stages": baseline_stages}
    project = core.project_from_raw(raw)

    class Solver:
        name = "test"

        def available(self):
            return True

        def solve(self, plan, options):
            placements = tuple(
                Placement(part, offset * 603, 0, 600, 300, False)
                for offset, part in enumerate(plan.instances)
            )
            return Solution(
                self.name, (Sheet("ply", options.cut_stages, 2440, 1220, placements),), ()
            )

    def supports(sheet, options):
        return options.cut_stages >= sheet.index

    def metrics(sheets, **kwargs):
        settings, cuts = two_effort if sheets[0].index == 2 else three_effort
        return SimpleNamespace(job_settings=settings, cuts=cuts)

    monkeypatch.setattr(core, "pool_for", lambda method: (Solver(),))
    monkeypatch.setattr(core, "prepare_strategy", lambda strategy, *args, **kwargs: strategy)
    monkeypatch.setattr(core, "supports_stages", supports)
    monkeypatch.setattr(core, "estimate_manual_cut_metrics", metrics)
    result = core.optimize_settings(project, project.options)
    assert result.selected.options.cut_stages == expected


@pytest.mark.parametrize("unverified_samples", [0, 1, 8])
def test_settings_comparison_uses_best_verified_current_sample(monkeypatch, unverified_samples):
    from types import SimpleNamespace

    project = core.project_from_raw(tomllib.loads(_MM_PROJECT))

    class Solver:
        name = "test"
        calls = 0

        def available(self):
            return True

        def solve(self, plan, options):
            index = self.calls
            self.calls += 1
            placements = tuple(
                Placement(part, offset * 603, 0, 600, 300, False)
                for offset, part in enumerate(plan.instances)
            )
            return Solution(self.name, (Sheet("ply", index, 2440, 1220, placements),), ())

    def metrics(sheets, **kwargs):
        index = sheets[0].index
        settings, cuts = (
            [(5, 6), (3, 5), (4, 5), (6, 6), *[(6, 6)] * 4][index] if index < 8 else (2, 6)
        )
        return SimpleNamespace(job_settings=settings, cuts=cuts)

    solver = Solver()
    monkeypatch.setattr(core, "pool_for", lambda method: (solver,))
    monkeypatch.setattr(core, "prepare_strategy", lambda strategy, *args, **kwargs: strategy)
    monkeypatch.setattr(
        core, "supports_stages", lambda sheet, options: sheet.index >= unverified_samples
    )
    monkeypatch.setattr(core, "estimate_manual_cut_metrics", metrics)
    result = core.optimize_settings(project, project.options)
    if unverified_samples == 8:
        assert result.warnings
        assert result.baseline is None
        assert result.selected.options == project.options
        assert result.selected.solution.sheets[0].index == 0
    else:
        assert not result.warnings
        assert result.baseline is not None
        assert result.baseline.solution.sheets[0].index == 1
        assert result.selected.solution.sheets[0].index == 8
        assert len(result.choices) == 2


def test_compared_cutlist_selection_updates_plan_and_applies_only_chosen_settings(
    tmp_path, monkeypatch
):
    import csv
    import sys

    from cutnest.export.csv import write_csv

    target = tmp_path / "project.toml"
    target.write_text(_MM_PROJECT + "\n[options]\ncut_stages = 3\nfirst_cut = 'horizontal'\n")
    monkeypatch.setattr(sys, "argv", ["app.py", str(target)])

    def comparison(project, options, **kwargs):
        instances = expand(project).instances
        horizontal = tuple(
            Placement(part, index * 603, 0, 600, 300, False) for index, part in enumerate(instances)
        )
        vertical = tuple(
            Placement(part, 0, index * 303, 600, 300, False) for index, part in enumerate(instances)
        )
        a = core.SettingsTrial(
            options, Solution("fewest-settings", (Sheet("ply", 0, 2440, 1220, horizontal),), ()), 3
        )
        b = core.SettingsTrial(
            options.model_copy(update={"cut_stages": 2, "first_cut": "vertical"}),
            Solution("fewest-cuts", (Sheet("ply", 0, 2440, 1220, vertical),), ()),
            2,
        )
        return core.SettingsResult(
            a,
            (a, b),
            baseline=b,
            choices=(
                core.SettingsChoice("Fewest estimated settings", a),
                core.SettingsChoice("Fewest cuts / Current-setting baseline", b),
            ),
        )

    monkeypatch.setattr(core, "optimize_settings", comparison)
    at = AppTest.from_file(APP, default_timeout=120).run()
    next(button for button in at.button if button.label == "Find simplest settings").click().run()
    assert at.session_state["result"][0].strategy == "fewest-settings"
    before_solution, before_project = at.session_state["result"]
    before_csv = write_csv(before_solution, before_project, tmp_path / "before.csv")
    with before_csv.open(newline="") as handle:
        before_rows = list(csv.DictReader(handle))
    assert [(row["x_mm"], row["y_mm"]) for row in before_rows] == [("0", "0"), ("603", "0")]
    next(radio for radio in at.radio if radio.label == "Compared cutlist").set_value(1).run()
    assert not at.exception
    solution, project = at.session_state["result"]
    assert solution.strategy == "fewest-cuts"
    assert project.options.cut_stages == 2
    assert project.options.first_cut == "vertical"
    selected_csv = write_csv(solution, project, tmp_path / "selected.csv")
    with selected_csv.open(newline="") as handle:
        selected_rows = list(csv.DictReader(handle))
    assert [(row["x_mm"], row["y_mm"]) for row in selected_rows] == [("0", "0"), ("0", "303")]
    assert tomllib.loads(target.read_text())["options"]["cut_stages"] == 3
    next(button for button in at.button if button.label == "Apply these settings").click().run()
    assert tomllib.loads(target.read_text())["options"]["cut_stages"] == 2
    assert tomllib.loads(target.read_text())["options"]["first_cut"] == "vertical"
    next(radio for radio in at.radio if radio.label == "Compared cutlist").set_value(0).run()
    assert at.session_state["result"][0].strategy == "fewest-settings"
    assert not at.session_state["settings_applied"]
    assert tomllib.loads(target.read_text())["options"]["cut_stages"] == 2


@pytest.mark.parametrize("units,expected", [("mm", "600.04"), ("inch", "23.623622")])
def test_setting_reference_preserves_dimensions_and_copy_references(units, expected):
    raw = tomllib.loads(_MM_PROJECT)
    raw["assembly"]["a"]["quantity"] = 2
    raw["assembly"]["a"]["parts"][0].update(length=600.04, quantity=1)
    project = core.project_from_raw(raw)
    placements = tuple(
        Placement(part, index * 603.04, 0, 600.04, 300, False)
        for index, part in enumerate(expand(project).instances)
    )
    solution = Solution("test", (Sheet("ply", 0, 2440, 1220, placements),), ())
    project = project.model_copy(
        update={"project": project.project.model_copy(update={"units": units})}
    )
    rows = _setting_reference_rows(solution, project)
    suffix = "in" if units == "inch" else "mm"
    row = next(row for row in rows if row[f"Inferred span ({suffix})"] == expected)
    assert row["Cut lines"] == "Vertical / length-axis"
    assert "sheet 1 (ply)" in row["Sheet / part references"]
    assert "(1/2)" in row["Sheet / part references"]
    assert "(2/2)" in row["Sheet / part references"]
    if units == "mm":
        assert "[600.04 x 300 mm]" in row["Sheet / part references"]


def test_setting_reference_distinguishes_a_kerf_inclusive_span_from_part_size():
    raw = tomllib.loads(_MM_PROJECT)
    raw["assembly"]["a"]["parts"] = [
        {"id": 1, "name": "panel", "length": 800, "width": 560, "quantity": 1, "stock": "p"},
        {"id": 2, "name": "stretcher", "length": 764, "width": 80, "quantity": 1, "stock": "p"},
    ]
    project = core.project_from_raw(raw)
    panels = expand(project).instances
    placements = (
        Placement(panels[0], 0, 0, 800, 560, False),
        Placement(panels[1], 0, 563, 764, 80, False),
    )
    solution = Solution("test", (Sheet("ply", 0, 2440, 1220, placements),), ())
    rows = _setting_reference_rows(solution, project)
    row = next(row for row in rows if row["Inferred span (mm)"] == "83")
    assert "[764 x 80 mm]" in row["Sheet / part references"]
    assert "[764 x 83 mm]" not in row["Sheet / part references"]


def test_solver_settings_survive_switch_to_results():
    at = AppTest.from_file(APP, default_timeout=120).run()
    at.number_input(key="opt_kerf").set_value(5.0).run()
    for b in at.button:
        if "Optimize" in b.label:
            b.click()
    at.run()
    _solution, project = at.session_state["result"]
    assert project.options.kerf == 5.0
