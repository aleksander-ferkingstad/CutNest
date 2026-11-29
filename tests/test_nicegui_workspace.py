"""State behavior shared by the NiceGUI widgets."""

import pytest

pytest.importorskip("tomlkit")

from cutnest.loader import ProjectError
from cutnest.nicegui.document import ProjectDocument
from cutnest.nicegui.solve import RunOptions, RunResult
from cutnest.nicegui.workspace import SavedResult, Workspace
from cutnest.params import OptimizeResult, Trial
from cutnest.units import to_mm

from .conftest import REPO_ROOT, SAMPLE_CUTLIST, NaiveStrategy


def test_valid_edit_is_saved_without_discarding_other_fields(tmp_path):
    path = tmp_path / "project.toml"
    path.write_text(SAMPLE_CUTLIST.read_text())
    workspace = Workspace(ProjectDocument.open(path))
    before = workspace.document.raw()
    workspace.edit_cell(("assembly", "60cm-cabinet", "parts", 0, "length"), "110")
    saved = ProjectDocument.open(path).raw()
    assert saved["assembly"]["60cm-cabinet"]["parts"][0]["length"] == 110
    assert saved["assembly"]["60cm-cabinet"]["parts"][0]["id"] == 1
    assert saved["stock"] == before["stock"]
    assert workspace.status.startswith("Saved")


def test_apply_parameter_values_converts_units_and_rejects_stale_results(tmp_path):
    from cutnest.expand import expand

    path = tmp_path / "project.toml"
    path.write_text((REPO_ROOT / "tests" / "fixtures" / "param_sample.toml").read_text())
    workspace = Workspace(ProjectDocument.open(path))
    workspace.change_units("inch")
    project = workspace.validate()
    solution = NaiveStrategy().solve(expand(project), project.options)
    nominal = Trial({"len": 605}, project, solution, 4, 0, 0, "sheets")
    best = Trial({"len": 590}, project, solution, 2, 0, 0, "sheets")
    outcome = OptimizeResult(best, nominal, 4, 4)
    settings = RunOptions(optimize_dimensions=True)
    workspace.result = SavedResult(
        RunResult(project, solution, outcome), workspace.document.text, settings
    )

    workspace.apply_parameter_values(settings)
    saved = ProjectDocument.open(path)
    assert saved.raw()["param"]["len"]["value"] == pytest.approx(590 / 25.4)
    assert saved.raw()["assembly"]["panel"]["parts"][0]["length"] == "param.len"
    assert saved.validate().param["len"].value == pytest.approx(590)
    with pytest.raises(ValueError, match="current project"):
        workspace.apply_parameter_values(settings)


def test_rename_parameter_and_banding_updates_references(tmp_path):
    path = tmp_path / "project.toml"
    source = (REPO_ROOT / "tests" / "fixtures" / "param_sample.toml").read_text()
    path.write_text(source + "\n[banding.edge]\nthickness = 1\n")
    workspace = Workspace(ProjectDocument.open(path))
    workspace.edit_part_banding("panel", 0, {"left": "edge", "top": "edge"})

    workspace.rename_entry("param", "len", "depth")
    workspace.rename_entry("banding", "edge", "oak")
    saved = ProjectDocument.open(path)
    part = saved.raw()["assembly"]["panel"]["parts"][0]
    assert part["length"] == "param.depth"
    assert part["banding"] == {"left": "oak", "top": "oak"}
    assert saved.validate().param["depth"].value == 605
    assert "# nominal:" in path.read_text()


def test_rename_inventory_does_not_change_material_and_rejects_collisions(tmp_path):
    path = tmp_path / "project.toml"
    path.write_text(
        (REPO_ROOT / "tests" / "fixtures" / "param_sample.toml").read_text()
        + '\n[offcut.scrap]\nmaterial = "ply"\nlength = 800\nwidth = 400\nthickness = 18\n'
    )
    workspace = Workspace(ProjectDocument.open(path))
    original = workspace.document.text
    with pytest.raises(ValueError, match="already exists"):
        workspace.rename_entry("stock", "ply", "scrap")
    assert workspace.document.text == original
    workspace.rename_entry("stock", "ply", "sheet")
    workspace.rename_entry("offcut", "scrap", "piece")
    saved = ProjectDocument.open(path)
    assert saved.raw()["stock"]["sheet"]["material"] == "ply"
    assert saved.raw()["assembly"]["panel"]["stock"] == "ply"
    assert "piece" in saved.raw()["offcut"]
    saved.validate()


def test_invalid_edit_stays_in_draft_without_changing_file(tmp_path):
    path = tmp_path / "project.toml"
    original = SAMPLE_CUTLIST.read_text()
    path.write_text(original)
    workspace = Workspace(ProjectDocument.open(path))
    workspace.edit_cell(("stock", "plywood-18mm", "length"), "-1")
    assert workspace.status.startswith("Unsaved:")
    assert workspace.document.dirty
    assert path.read_text() == original


def test_conflicting_edit_keeps_external_file(tmp_path):
    path = tmp_path / "project.toml"
    path.write_text(SAMPLE_CUTLIST.read_text())
    workspace = Workspace(ProjectDocument.open(path))
    path.write_text("external edit")
    workspace.edit_cell(("stock", "plywood-18mm", "length"), "2400")
    assert workspace.status.startswith("Unsaved:")
    assert path.read_text() == "external edit"


def test_add_part_is_unsaved_until_completed_and_retains_original(tmp_path):
    path = tmp_path / "project.toml"
    path.write_text(SAMPLE_CUTLIST.read_text())
    workspace = Workspace(ProjectDocument.open(path))
    before = workspace.document.raw()["assembly"]["60cm-cabinet"]["parts"]
    workspace.add_part("60cm-cabinet")
    assert workspace.status.startswith("Unsaved:")
    assert ProjectDocument.open(path).raw()["assembly"]["60cm-cabinet"]["parts"] == before
    index = len(before)
    workspace.edit_cell(("assembly", "60cm-cabinet", "parts", index, "name"), "New part")
    workspace.edit_cell(("assembly", "60cm-cabinet", "parts", index, "length"), "100")
    workspace.edit_cell(("assembly", "60cm-cabinet", "parts", index, "width"), "200")
    saved = ProjectDocument.open(path).raw()["assembly"]["60cm-cabinet"]["parts"]
    assert saved[:-1] == before
    assert saved[-1]["name"] == "New part"
    assert "id" not in saved[-1]


def test_deleting_referenced_stock_does_not_save_invalid_project(tmp_path):
    path = tmp_path / "project.toml"
    original = SAMPLE_CUTLIST.read_text()
    path.write_text(original)
    workspace = Workspace(ProjectDocument.open(path))
    workspace.delete_stock("hardboard-6mm")
    assert workspace.status.startswith("Unsaved:")
    assert path.read_text() == original


def test_optional_fields_can_be_changed_and_removed(tmp_path):
    path = tmp_path / "project.toml"
    path.write_text(SAMPLE_CUTLIST.read_text())
    workspace = Workspace(ProjectDocument.open(path))
    stock = ("stock", "plywood-18mm")
    workspace.edit_cell((*stock, "cost"), "42.5")
    workspace.edit_cell((*stock, "grain"), "length")
    workspace.edit_cell(("assembly", "60cm-cabinet", "parts", 0, "id"), "")
    saved = ProjectDocument.open(path).raw()
    assert saved["stock"]["plywood-18mm"]["cost"] == 42.5
    assert saved["stock"]["plywood-18mm"]["grain"] == "length"
    assert "id" not in saved["assembly"]["60cm-cabinet"]["parts"][0]
    workspace.edit_cell((*stock, "cost"), "")
    assert "cost" not in ProjectDocument.open(path).raw()["stock"]["plywood-18mm"]
    workspace.edit_cell((*stock, "cost"), 0)
    assert ProjectDocument.open(path).raw()["stock"]["plywood-18mm"]["cost"] == 0


def test_source_edits_validate_before_replacing_document(tmp_path):
    path = tmp_path / "project.toml"
    original = SAMPLE_CUTLIST.read_text()
    path.write_text(original)
    workspace = Workspace(ProjectDocument.open(path))
    with pytest.raises(ProjectError):
        workspace.replace_text('[project]\nname = "incomplete"\n')
    with pytest.raises(ProjectError):
        workspace.replace_text("project = []\n")
    assert path.read_text() == original
    workspace.replace_text(original.replace('name = "kitchen-cabinets"', 'name = "changed"'))
    assert ProjectDocument.open(path).raw()["project"]["name"] == "changed"


def test_option_changes_preserve_other_fields_and_invalid_drafts(tmp_path):
    path = tmp_path / "project.toml"
    path.write_text(SAMPLE_CUTLIST.read_text())
    workspace = Workspace(ProjectDocument.open(path))
    before = workspace.document.raw()
    workspace.edit_options({"kerf": 5.0, "max_reusable_side": 500.0})
    saved = ProjectDocument.open(path).raw()
    assert saved["options"]["kerf"] == 5.0
    assert saved["options"]["max_reusable_side"] == 500.0
    assert saved["assembly"] == before["assembly"]
    workspace.edit_options({"kerf": -1.0, "max_reusable_side": ""})
    assert workspace.status.startswith("Unsaved:")
    assert ProjectDocument.open(path).raw() == saved
    workspace.edit_options({"kerf": 3.0})
    assert "max_reusable_side" not in ProjectDocument.open(path).raw()["options"]


def test_editing_legacy_minimum_replaces_alias(tmp_path):
    path = tmp_path / "project.toml"
    path.write_text(SAMPLE_CUTLIST.read_text() + "\nmin_offcut_to_track = 120\n")
    workspace = Workspace(ProjectDocument.open(path))
    workspace.edit_options({"min_reusable_side": 150.0})
    options = ProjectDocument.open(path).raw()["options"]
    assert options["min_reusable_side"] == 150.0
    assert "min_offcut_to_track" not in options


def test_parameter_edits_preserve_references_and_invalid_drafts(tmp_path):
    path = tmp_path / "project.toml"
    path.write_text((REPO_ROOT / "tests" / "fixtures" / "param_sample.toml").read_text())
    workspace = Workspace(ProjectDocument.open(path))
    workspace.edit_cell(("param", "len", "value"), "600")
    saved = ProjectDocument.open(path).raw()
    assert saved["param"]["len"]["value"] == 600
    assert saved["assembly"]["panel"]["parts"][0]["length"] == "param.len"
    assert "# nominal:" in path.read_text()
    workspace.edit_cell(("param", "len", "min"), "700")
    assert workspace.status.startswith("Unsaved:")
    assert ProjectDocument.open(path).raw() == saved
    workspace.edit_cell(("param", "len", "min"), "580")
    workspace.edit_cell(("param", "len", "step"), "")
    assert "step" not in ProjectDocument.open(path).raw()["param"]["len"]


def test_add_parameter_prevents_overwrites_and_preserves_incomplete_draft(tmp_path):
    path = tmp_path / "project.toml"
    original = SAMPLE_CUTLIST.read_text()
    path.write_text(original)
    workspace = Workspace(ProjectDocument.open(path))
    with pytest.raises(ValueError, match="Enter"):
        workspace.add_param(" ")
    workspace.add_param("depth")
    with pytest.raises(ValueError, match="already exists"):
        workspace.add_param("depth")
    assert path.read_text() == original
    assert workspace.status.startswith("Unsaved:")
    for field, value in (("value", "600"), ("min", "580"), ("max", "620")):
        workspace.edit_cell(("param", "depth", field), value)
    assert ProjectDocument.open(path).raw()["param"]["depth"] == {
        "value": 600,
        "min": 580,
        "max": 620,
    }


def test_deleting_referenced_parameter_does_not_save_invalid_project(tmp_path):
    path = tmp_path / "project.toml"
    original = (REPO_ROOT / "tests" / "fixtures" / "param_sample.toml").read_text()
    path.write_text(original)
    workspace = Workspace(ProjectDocument.open(path))
    workspace.delete_param("len")
    assert workspace.status.startswith("Unsaved:")
    assert path.read_text() == original


def test_parameter_fields_accept_fractional_inches(tmp_path):
    source = (REPO_ROOT / "tests" / "fixtures" / "param_sample.toml").read_text()
    path = tmp_path / "project.toml"
    path.write_text(source.replace('units = "mm"', 'units = "inch"'))
    workspace = Workspace(ProjectDocument.open(path))
    workspace.edit_cell(("param", "len", "step"), "1/2")
    saved = ProjectDocument.open(path)
    assert saved.raw()["param"]["len"]["step"] == "1/2"
    assert saved.validate().param["len"].step == pytest.approx(12.7)


def test_banding_catalog_and_part_edges_preserve_other_data(tmp_path):
    path = tmp_path / "project.toml"
    original = SAMPLE_CUTLIST.read_text()
    path.write_text(original)
    workspace = Workspace(ProjectDocument.open(path))
    with pytest.raises(ValueError, match="Enter"):
        workspace.add_banding("")
    workspace.add_banding("oak")
    with pytest.raises(ValueError, match="already exists"):
        workspace.add_banding("oak")
    assert path.read_text() == original
    workspace.edit_cell(("banding", "oak", "thickness"), "2")
    workspace.edit_cell(("banding", "oak", "cost"), 0)
    workspace.edit_cell(("banding", "oak", "name"), "Oak")
    workspace.edit_part_banding("60cm-cabinet", 0, {"left": "oak", "top": "oak"})
    saved = ProjectDocument.open(path).raw()
    assert saved["banding"]["oak"] == {"thickness": 2, "cost": 0, "name": "Oak"}
    assert saved["assembly"]["60cm-cabinet"]["parts"][0]["banding"] == {
        "left": "oak",
        "top": "oak",
    }
    workspace.edit_part_banding("60cm-cabinet", 0, {"left": None})
    assert ProjectDocument.open(path).raw()["assembly"]["60cm-cabinet"]["parts"][0]["banding"] == {
        "top": "oak"
    }
    workspace.edit_cell(("banding", "oak", "name"), "")
    assert "name" not in ProjectDocument.open(path).raw()["banding"]["oak"]
    before_delete = path.read_text()
    workspace.delete_banding("oak")
    assert workspace.status.startswith("Unsaved:")
    assert path.read_text() == before_delete


def test_offcut_edits_preserve_inventory_and_default_quantity(tmp_path):
    path = tmp_path / "project.toml"
    path.write_text((REPO_ROOT / "benchmarks" / "projects" / "offcut-reuse.toml").read_text())
    workspace = Workspace(ProjectDocument.open(path))
    before = workspace.document.raw()
    workspace.edit_cell(("offcut", "scrap-a", "length"), "800")
    workspace.edit_cell(("offcut", "scrap-a", "quantity"), "")
    saved = ProjectDocument.open(path)
    assert saved.raw()["offcut"]["scrap-a"]["length"] == 800
    assert "quantity" not in saved.raw()["offcut"]["scrap-a"]
    assert saved.validate().stock["scrap-a"].quantity == 1
    assert saved.raw()["stock"] == before["stock"]
    workspace.duplicate_offcut("scrap-a")
    assert "offcut1" in ProjectDocument.open(path).raw()["offcut"]


def test_new_stock_and_offcuts_cannot_collide_and_save_only_when_valid(tmp_path):
    path = tmp_path / "project.toml"
    original = SAMPLE_CUTLIST.read_text()
    path.write_text(original)
    workspace = Workspace(ProjectDocument.open(path))
    with pytest.raises(ValueError, match="already exists"):
        workspace.create_inventory("offcut", "plywood-18mm")
    workspace.create_inventory("offcut", "scrap")
    assert workspace.status.startswith("Unsaved:")
    assert path.read_text() == original
    with pytest.raises(ValueError, match="already exists"):
        workspace.create_inventory("stock", "scrap")
    for field, value in (
        ("material", "plywood"),
        ("length", "500"),
        ("width", "400"),
        ("thickness", "18"),
    ):
        workspace.edit_cell(("offcut", "scrap", field), value)
    assert ProjectDocument.open(path).validate().stock["scrap"].is_offcut
    workspace.delete_offcut("scrap")
    assert "scrap" not in ProjectDocument.open(path).raw().get("offcut", {})


def test_assembly_management_preserves_parts_and_rejects_duplicate_ids(tmp_path):
    path = tmp_path / "project.toml"
    path.write_text(SAMPLE_CUTLIST.read_text())
    workspace = Workspace(ProjectDocument.open(path))
    original = workspace.document.raw()["assembly"]["60cm-cabinet"]
    with pytest.raises(ValueError, match="already exists"):
        workspace.rename_assembly("60cm-cabinet", "80cm-cabinet")
    workspace.rename_assembly("60cm-cabinet", "custom")
    saved = ProjectDocument.open(path).raw()["assembly"]
    assert "60cm-cabinet" not in saved
    assert saved["custom"] == original
    workspace.duplicate_assembly("custom", "copy")
    assert ProjectDocument.open(path).raw()["assembly"]["copy"] == original
    workspace.duplicate_part("copy", 0)
    parts = ProjectDocument.open(path).raw()["assembly"]["copy"]["parts"]
    assert parts[-1] == {key: value for key, value in parts[0].items() if key != "id"}
    workspace.delete_assembly("copy")
    assert "copy" not in ProjectDocument.open(path).raw()["assembly"]
    before_new = path.read_text()
    workspace.add_assembly("new")
    assert workspace.status.startswith("Unsaved:")
    assert path.read_text() == before_new


def test_part_oversize_keeps_shape_until_explicitly_changed(tmp_path):
    path = tmp_path / "project.toml"
    path.write_text(SAMPLE_CUTLIST.read_text())
    workspace = Workspace(ProjectDocument.open(path))
    workspace.edit_part_oversize("60cm-cabinet", 0, 2.0)
    part = ProjectDocument.open(path).raw()["assembly"]["60cm-cabinet"]["parts"][0]
    assert part["oversize"] == 2.0
    workspace.edit_part_oversize("60cm-cabinet", 0, {"length": 1.0, "width": 2.0})
    part = ProjectDocument.open(path).raw()["assembly"]["60cm-cabinet"]["parts"][0]
    assert part["oversize"] == {"length": 1.0, "width": 2.0}
    workspace.edit_part_oversize("60cm-cabinet", 0, None)
    assert (
        "oversize" not in ProjectDocument.open(path).raw()["assembly"]["60cm-cabinet"]["parts"][0]
    )


def test_unit_conversion_preserves_physical_values_and_references(tmp_path):
    source = """\
[project]
name = "units"
units = "mm"
[stock.s]
material = "plywood"
length = 2440 # original stock length
width = 1220
thickness = 18
quantity = 10
[offcut.o]
material = "plywood"
length = 800
width = 400
thickness = 18
[param.d]
value = 600
min = 550
max = 650
step = 5
[banding.b]
thickness = 2
cost = 3
[assembly.a]
stock = "plywood"
[[assembly.a.parts]]
name = "panel"
length = "param.d"
width = 300
quantity = 1
oversize = {length = 1, width = 2}
banding = {left = "b"}
[options]
kerf = 3
part_spacing = 2
trim_edge = 5
min_reusable_side = 100
max_reusable_side = 300
"""
    path = tmp_path / "project.toml"
    path.write_text(source)
    workspace = Workspace(ProjectDocument.open(path))
    expected = workspace.document.raw()

    def compare(actual, original):
        if isinstance(original, dict):
            assert actual.keys() == original.keys()
            for key, value in original.items():
                compare(actual[key], value)
        elif isinstance(original, list):
            assert len(actual) == len(original)
            for value, expected_value in zip(actual, original, strict=True):
                compare(value, expected_value)
        elif isinstance(original, int | float):
            assert actual == pytest.approx(original, abs=1e-8)
        else:
            assert actual == original

    for _ in range(10):
        workspace.change_units("inch")
        raw = workspace.document.raw()
        assert raw["assembly"]["a"]["parts"][0]["length"] == "param.d"
        normalised = to_mm(raw)
        normalised["project"]["units"] = "mm"
        compare(normalised, expected)
        workspace.change_units("mm")
    compare(workspace.document.raw(), expected)
    assert "# original stock length" in path.read_text()


def test_unit_conversion_refuses_an_invalid_draft(tmp_path):
    path = tmp_path / "project.toml"
    original = SAMPLE_CUTLIST.read_text()
    path.write_text(original)
    workspace = Workspace(ProjectDocument.open(path))
    workspace.edit_cell(("stock", "plywood-18mm", "length"), "-1")
    draft = workspace.document.text
    with pytest.raises(ProjectError):
        workspace.change_units("inch")
    assert workspace.document.text == draft
    assert path.read_text() == original


def test_unit_conversion_handles_fractional_inches(tmp_path):
    source = (REPO_ROOT / "tests" / "fixtures" / "param_sample.toml").read_text()
    source = source.replace('units = "mm"', 'units = "inch"').replace("step  = 10", 'step = "1/2"')
    path = tmp_path / "project.toml"
    path.write_text(source)
    workspace = Workspace(ProjectDocument.open(path))
    workspace.change_units("mm")
    saved = ProjectDocument.open(path)
    assert saved.raw()["param"]["len"]["step"] == pytest.approx(12.7)
    assert saved.raw()["assembly"]["panel"]["parts"][0]["length"] == "param.len"
