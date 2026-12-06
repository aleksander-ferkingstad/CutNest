"""Tests for the TOML loader and pydantic models."""

from __future__ import annotations

from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from cutnest.loader import ProjectError, load_project
from cutnest.model import Options, Oversize, Part

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURES = Path(__file__).resolve().parent / "fixtures"
FULL_SAMPLE = FIXTURES / "full_sample.toml"


def test_loads_repo_cutlist() -> None:
    project = load_project(REPO_ROOT / "cutlist.toml")

    # The live cutlist.toml is user-editable; just assert it parses and that
    # the basic top-level structure is sane.
    assert project.project.name
    assert project.project.units == "mm"
    assert project.stock
    assert project.assembly
    assert project.targets


def test_loads_full_sample_fixture() -> None:
    project = load_project(FULL_SAMPLE)

    assert project.project.name == "kitchen-cabinets"
    assert set(project.stock) == {"plywood-18mm", "hardboard-6mm"}
    assert set(project.assembly) == {"60cm-cabinet", "80cm-cabinet"}
    assert project.stock["plywood-18mm"].quantity == 10
    assert project.options.kerf == pytest.approx(2.2)
    assert [t.assembly for t in project.targets] == ["60cm-cabinet", "80cm-cabinet"]


def test_oversize_int_normalizes_to_pair() -> None:
    project = load_project(FULL_SAMPLE)
    door = next(p for p in project.assembly["80cm-cabinet"].parts if p.name == "door")
    assert door.oversize == Oversize(length=2.0, width=2.0)


def test_part_stock_resolves_to_its_material() -> None:
    project = load_project(FULL_SAMPLE)
    back = next(p for p in project.assembly["60cm-cabinet"].parts if p.name == "back")
    assert back.stock == "hardboard"
    resolved = project.resolved_stock_for("60cm-cabinet", back)
    assert resolved.id == "hardboard-6mm"


def test_legacy_assembly_stock_moves_to_parts_without_stock(tmp_path: Path) -> None:
    legacy = tmp_path / "legacy.toml"
    legacy.write_text(
        '[project]\nname = "legacy"\n'
        '[stock.ply]\nmaterial = "plywood"\nlength = 2440\nwidth = 1220\nthickness = 18\n'
        "quantity = 2\n"
        '[stock.hb]\nmaterial = "hardboard"\nlength = 2440\nwidth = 1220\nthickness = 6\n'
        "quantity = 1\n"
        '[assembly.cab]\nstock = "plywood"\nparts = [\n'
        '  { name = "side", length = 600, width = 300, quantity = 2 },\n'
        '  { name = "back", length = 600, width = 600, quantity = 1, stock = "hardboard" },\n'
        "]\n"
    )
    with pytest.warns(UserWarning, match=r"\[assembly\.cab\]\.stock is obsolete"):
        project = load_project(legacy)
    side, back = project.assembly["cab"].parts
    assert side.stock == "plywood"
    assert back.stock == "hardboard"


@pytest.mark.parametrize(
    ("fixture", "needle"),
    [
        ("missing_stock.toml", "unknown material"),
        ("part_too_big.toml", "does not fit"),
        ("no_resolvable_stock.toml", "has no material"),
        ("zero_quantity.toml", "greater than 0"),
    ],
)
def test_validation_failures(fixture: str, needle: str) -> None:
    with pytest.raises(ProjectError) as excinfo:
        load_project(FIXTURES / fixture)
    assert needle in str(excinfo.value)


def test_missing_file() -> None:
    with pytest.raises(ProjectError, match="not found"):
        load_project(FIXTURES / "does-not-exist.toml")


@given(
    name=st.text(min_size=1, max_size=20).filter(lambda s: s.strip()),
    length=st.floats(min_value=1.0, max_value=1000.0, allow_nan=False),
    width=st.floats(min_value=1.0, max_value=1000.0, allow_nan=False),
    quantity=st.integers(min_value=1, max_value=100),
)
def test_part_round_trip(name: str, length: float, width: float, quantity: int) -> None:
    part = Part(name=name, length=length, width=width, quantity=quantity, stock="m")
    assert part.length == length
    assert part.width == width
    assert part.quantity == quantity
    again = Part.model_validate(part.model_dump())
    assert again == part


@given(
    oversize=st.floats(min_value=0.0, max_value=50.0, allow_nan=False),
)
def test_oversize_scalar_normalized(oversize: float) -> None:
    part = Part(name="p", length=10, width=10, quantity=1, stock="m", oversize=oversize)  # type: ignore[arg-type]
    assert part.oversize == Oversize(length=oversize, width=oversize)


def test_trim_edge_too_large_for_stock_fails(tmp_path: Path) -> None:
    src = (FIXTURES / "full_sample.toml").read_text()
    src += "\ntrim_edge = 700\n"  # > half of any stock dimension
    proj = tmp_path / "trimmed.toml"
    proj.write_text(src)
    with pytest.raises(ProjectError, match="trim_edge"):
        load_project(proj)


def test_trim_edge_makes_part_overflow_fails(tmp_path: Path) -> None:
    """A part that fits the nominal sheet but not the trimmed area errors out."""
    src = (FIXTURES / "full_sample.toml").read_text()
    # Trim eats more than the door's clearance: 720x396 door on 2420x1200
    # plywood -> with trim_edge=350, usable width is 500 -> still fits at
    # 396 wide. Use 405 to push the door off the usable width.
    src += "\ntrim_edge = 405\n"
    proj = tmp_path / "trimmed.toml"
    proj.write_text(src)
    with pytest.raises(ProjectError, match="does not fit"):
        load_project(proj)


def test_options_legacy_min_offcut_to_track_alias_warns() -> None:
    # The old key still works for one release; pydantic's extra="forbid"
    # would normally reject it, so the before-validator must rename it
    # silently while emitting a DeprecationWarning.
    with pytest.warns(DeprecationWarning, match="min_offcut_to_track"):
        opts = Options.model_validate({"min_offcut_to_track": 50.0})
    assert opts.min_reusable_side == 50.0
    assert opts.max_reusable_side is None


def test_options_legacy_and_new_min_keys_together_raises() -> None:
    # Setting both is a config-drift smell: refuse rather than silently
    # picking one.
    with pytest.raises(ValidationError) as excinfo:
        Options.model_validate({"min_offcut_to_track": 50.0, "min_reusable_side": 100.0})
    assert "both" in str(excinfo.value).lower()


def test_options_max_reusable_side_below_min_raises() -> None:
    # The bounds are a closed interval; an empty interval makes no sense.
    with pytest.raises(ValidationError, match="max_reusable_side"):
        Options(min_reusable_side=200.0, max_reusable_side=100.0)


def test_options_max_reusable_side_equal_to_min_is_ok() -> None:
    # Equal bounds collapse to a single short-side value, which is a
    # degenerate but valid filter.
    opts = Options(min_reusable_side=100.0, max_reusable_side=100.0)
    assert opts.min_reusable_side == opts.max_reusable_side == 100.0


def test_options_optimizer_key_is_rejected() -> None:
    # The deprecated `optimizer` pin was removed in v2: the runner
    # always auto-ranks the strategy pool, so the key is now an unknown
    # option and `extra="forbid"` rejects it rather than silently
    # honouring a stale pin.
    with pytest.raises(ValidationError):
        Options.model_validate({"optimizer": "cuts"})


def test_respect_grain_option_is_obsolete_and_ignored() -> None:
    with pytest.warns(UserWarning, match=r"respect_grain is obsolete"):
        options = Options.model_validate({"respect_grain": False})
    assert not hasattr(options, "respect_grain")


def test_legacy_rotation_disabled_warns_and_is_ignored() -> None:
    with pytest.warns(UserWarning, match=r"allow_rotation is obsolete"):
        options = Options.model_validate({"allow_rotation": False})
    assert not hasattr(options, "allow_rotation")
