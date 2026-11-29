"""Bulk part import validation and atomicity."""

import pytest

pytest.importorskip("tomlkit")

from cutnest.nicegui.bulk import parse_table, preview_parts
from cutnest.nicegui.document import ProjectDocument

from .conftest import REPO_ROOT


def test_preview_preserves_references_and_rejects_bad_rows():
    source = (REPO_ROOT / "tests" / "fixtures" / "param_sample.toml").read_text()
    header, rows = parse_table(
        'name\tlength\twidth\tquantity\tid\n"side panel"\tparam.len\t300\t2\t7\n'
        "bad\t-1\t200\t1\t8\n",
        "\t",
    )
    mapping = {name: index for index, name in enumerate(header)}
    preview = preview_parts(source, "panel", header, rows, mapping)
    assert preview.errors
    assert preview.rows[0]["error"] == ""
    assert preview.rows[1]["error"]
    assert len(ProjectDocument.from_text(source).raw()["assembly"]["panel"]["parts"]) == 1
    valid = preview_parts(source, "panel", header, rows[:1], mapping)
    assert not valid.errors
    part = ProjectDocument.from_text(valid.result).raw()["assembly"]["panel"]["parts"][-1]
    assert part["length"] == "param.len"
    assert part["quantity"] == 2 and part["id"] == 7


def test_duplicate_ids_and_column_mapping_are_rejected():
    source = (REPO_ROOT / "tests" / "fixtures" / "param_sample.toml").read_text()
    header, rows = parse_table("name,length,width,id\nA,100,100,1\n", ",")
    mapping = {name: index for index, name in enumerate(header)}
    assert (
        "already exists" in preview_parts(source, "panel", header, rows, mapping).rows[0]["error"]
    )
    with pytest.raises(ValueError, match="at most one"):
        preview_parts(source, "panel", header, rows, {**mapping, "width": 1})


def test_preview_rolls_back_invalid_array_of_tables_rows():
    source = """\
[project]
name = "Panels"
units = "mm"
[stock.ply]
material = "ply"
length = 1200
width = 600
thickness = 18
quantity = 10
[assembly.panel]
stock = "ply"
[[assembly.panel.parts]]
name = "original"
length = 100
width = 100
quantity = 1
"""
    header, rows = parse_table("name,length,width\nbad,-1,50\ngood,50,50\n", ",")
    preview = preview_parts(source, "panel", header, rows, {v: i for i, v in enumerate(header)})
    assert preview.rows[0]["error"]
    assert not preview.rows[1]["error"]
    parts = ProjectDocument.from_text(preview.result).raw()["assembly"]["panel"]["parts"]
    assert [part["name"] for part in parts] == ["original", "good"]


def test_malformed_csv_is_reported():
    with pytest.raises(ValueError, match="Could not parse table"):
        parse_table('name,length,width\n"unfinished,100,200\n', ",")
