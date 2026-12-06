"""Tests for parametric dimension optimization."""

from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner
from pydantic import ValidationError

from cutnest.cli import main
from cutnest.loader import ProjectError, load_project, load_raw
from cutnest.model import Param, Project
from cutnest.pack import packsolver
from cutnest.pack.base import Placement, Sheet, Solution
from cutnest.params import (
    ParamError,
    Trial,
    grid_combinations,
    grid_size,
    optimize_params,
    resolve_project,
    substitute_params,
)
from tests.conftest import NaiveStrategy

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURES = REPO_ROOT / "tests" / "fixtures"
PARAM_SAMPLE = FIXTURES / "param_sample.toml"
SAMPLE_CUTLIST = FIXTURES / "sample_cutlist.toml"

# Tests that actually run the sweep/solve path need the PackingSolver binary.
requires_binary = pytest.mark.skipif(
    not packsolver.available(),
    reason="PackingSolver binary not available ($CUTNEST_PACKINGSOLVER_BIN)",
)


# --- Param model ------------------------------------------------------------


def test_param_grid_includes_endpoints_and_nominal() -> None:
    p = Param(id="d", value=605, min=580, max=610, step=10)
    grid = p.grid()
    assert grid == [580.0, 590.0, 600.0, 605.0, 610.0]
    assert 605.0 in grid, "nominal value must always be swept"
    assert grid[0] == 580.0 and grid[-1] == 610.0


def test_param_grid_sorted_and_deduped() -> None:
    # Nominal equal to a grid point must not appear twice.
    p = Param(id="d", value=600, min=580, max=620, step=10)
    grid = p.grid()
    assert grid == sorted(grid)
    assert len(grid) == len(set(grid))


def test_param_rejects_value_out_of_range() -> None:
    with pytest.raises(ValidationError):
        Param(id="d", value=700, min=580, max=620, step=10)


def test_param_rejects_min_above_max() -> None:
    with pytest.raises(ValidationError):
        Param(id="d", value=600, min=620, max=580, step=10)


# --- substitution -----------------------------------------------------------


def test_substitute_uses_nominal_by_default() -> None:
    raw = {
        "param": {"len": {"value": 605, "min": 580, "max": 610}},
        "assembly": {"a": {"parts": [{"length": "param.len", "width": 600}]}},
    }
    out = substitute_params(raw)
    assert out["assembly"]["a"]["parts"][0]["length"] == 605
    # Original dict is untouched (deep copy).
    assert raw["assembly"]["a"]["parts"][0]["length"] == "param.len"


def test_substitute_override_values() -> None:
    raw = {
        "param": {"len": {"value": 605, "min": 580, "max": 610}},
        "assembly": {"a": {"parts": [{"length": "param.len"}]}},
    }
    out = substitute_params(raw, {"len": 590})
    assert out["assembly"]["a"]["parts"][0]["length"] == 590


def test_substitute_unknown_ref_raises() -> None:
    raw = {"assembly": {"a": {"parts": [{"length": "param.missing"}]}}}
    with pytest.raises(ParamError, match="unknown param reference"):
        substitute_params(raw)


def test_param_block_with_ref_as_value_gives_clear_error() -> None:
    # Common mistake: pasting the "param.<id>" ref into the block's own
    # value/max instead of a number. Must be a clear ParamError, not a raw
    # ValueError from float("param.x").
    raw = {
        "param": {"depth": {"value": "param.depth", "min": 560, "max": 620}},
        "assembly": {"a": {"parts": [{"length": "param.depth"}]}},
    }
    with pytest.raises(ParamError, match="'value' must be a number"):
        substitute_params(raw)


# --- loader integration -----------------------------------------------------


def test_load_project_resolves_nominal_and_keeps_params() -> None:
    project = load_project(PARAM_SAMPLE)
    # String ref resolved to the nominal value.
    assert project.assembly["panel"].parts[0].length == 605.0
    # Param definitions retained for the optimizer.
    assert "len" in project.param
    assert project.param["len"].min == 580.0


def test_load_project_unknown_ref_is_project_error(tmp_path: Path) -> None:
    bad = tmp_path / "bad.toml"
    bad.write_text(
        '[project]\nname="x"\n'
        "[stock.ply]\nmaterial='ply'\nlength=1200\nwidth=600\nthickness=18\nquantity=2\n"
        "[assembly.a]\n"
        'parts=[{name="p", length="param.nope", width=100, quantity=1, stock="ply"}]\n'
    )
    with pytest.raises(ProjectError, match="unknown param reference"):
        load_project(bad)


# --- grid helpers -----------------------------------------------------------


def test_grid_size_is_product_of_per_param_grids() -> None:
    project = load_project(PARAM_SAMPLE)
    assert grid_size(project.param) == 5


def test_grid_combinations_enumerates_full_product() -> None:
    project = load_project(PARAM_SAMPLE)
    combos = list(grid_combinations(project.param))
    assert len(combos) == 5
    assert {c["len"] for c in combos} == {580.0, 590.0, 600.0, 605.0, 610.0}


# --- optimizer --------------------------------------------------------------


@requires_binary
def test_optimize_finds_fewer_sheets() -> None:
    project = load_project(PARAM_SAMPLE)
    raw = load_raw(PARAM_SAMPLE)
    result = optimize_params(raw, project.param, project.options, max_trials=2000)

    assert result.nominal.sheets == 4
    assert result.nominal.unplaced == 0
    assert result.best.sheets == 2
    assert result.best.unplaced == 0
    assert result.improved
    assert result.best.values["len"] <= 598  # below the 2-per-sheet threshold


@requires_binary
def test_optimize_records_full_grid_coverage() -> None:
    project = load_project(PARAM_SAMPLE)
    raw = load_raw(PARAM_SAMPLE)
    result = optimize_params(raw, project.param, project.options, max_trials=2000)
    assert result.trials_run == result.grid_total == 5


def test_optimize_grid_over_cap_raises() -> None:
    project = load_project(PARAM_SAMPLE)
    raw = load_raw(PARAM_SAMPLE)
    with pytest.raises(ParamError, match="over the 3 cap"):
        optimize_params(raw, project.param, project.options, max_trials=3)


def test_optimize_no_params_raises() -> None:
    project = load_project(SAMPLE_CUTLIST)
    raw = load_raw(SAMPLE_CUTLIST)
    with pytest.raises(ParamError, match="no \\[param"):
        optimize_params(raw, project.param, project.options, max_trials=2000)


def test_optimize_missing_binary_raises_clear_error(monkeypatch) -> None:
    # When the engine's PackingSolver binary is missing, the sweep must say so
    # explicitly, not mislabel the baseline as infeasible.
    from cutnest.pack import packsolver

    monkeypatch.setattr(packsolver, "available_free", lambda: False)
    project = load_project(PARAM_SAMPLE)
    raw = load_raw(PARAM_SAMPLE)
    options = project.options.model_copy(update={"cut_method": "free"})
    with pytest.raises(ParamError, match="PackingSolver binary for cut_method"):
        optimize_params(raw, project.param, options, max_trials=2000)


@pytest.mark.parametrize("objective", ["sheets", "cost"])
def test_trial_prefers_available_inventory_over_extra_sheets(objective):
    project = Project.model_validate(
        {
            "project": {"name": "inventory preference"},
            "stock": {
                "on_hand": {
                    "material": "m",
                    "length": 1000,
                    "width": 1000,
                    "thickness": 18,
                    "quantity": 2,
                    "cost": 100,
                },
                "buy": {
                    "material": "m",
                    "length": 1000,
                    "width": 1000,
                    "thickness": 18,
                    "quantity": 0,
                    "cost": 1,
                },
            },
            "assembly": {
                "a": {
                    "parts": [
                        {"stock": "m", "name": "p", "length": 100, "width": 100, "quantity": 1}
                    ]
                }
            },
        }
    )
    existing = Solution(
        "test",
        (Sheet("on_hand", 0, 1000, 1000, ()), Sheet("on_hand", 1, 1000, 1000, ())),
        (),
    )
    purchased = Solution("test", (Sheet("buy", 0, 1000, 1000, ()),), (), extra_stock={"buy": 1})
    available_trial = Trial({}, project, existing, 2, 0, 0, objective)
    purchase_trial = Trial({}, project, purchased, 1, 0, 0, objective)
    assert available_trial.sort_key < purchase_trial.sort_key


@pytest.mark.parametrize(
    ("objective", "incomplete", "expected"),
    [("cost", False, 100), ("sheets", False, 200), ("cost", True, 200)],
)
def test_sweep_ranks_selected_objective(
    monkeypatch, objective: str, incomplete: bool, expected: int
) -> None:
    raw = {
        "project": {"name": "objective"},
        "param": {"size": {"value": 200, "min": 100, "max": 200, "step": 100}},
        "stock": {
            "cheap": {
                "material": "m",
                "length": 1000,
                "width": 1000,
                "thickness": 18,
                "quantity": 2,
                "cost": 10,
            },
            "expensive": {
                "material": "m",
                "length": 1000,
                "width": 1000,
                "thickness": 18,
                "quantity": 1,
                "cost": 100,
            },
        },
        "assembly": {
            "a": {
                "parts": [
                    {"stock": "m", "name": "p", "length": "param.size", "width": 100, "quantity": 2}
                ],
            }
        },
        "options": {"objective": objective},
    }

    class Solver:
        name = "test"

        def available(self):
            return True

        def solve(self, plan, options):
            a, b = plan.instances
            pa = Placement(a, 0, 0, a.length, a.width, False)
            if a.length == 100 and incomplete:
                return Solution(self.name, (Sheet("cheap", 0, 1000, 1000, (pa,)),), (b,))
            elif a.length == 100:
                pb = Placement(b, 0, 0, b.length, b.width, False)
                sheets = (
                    Sheet("cheap", 0, 1000, 1000, (pa,)),
                    Sheet("cheap", 1, 1000, 1000, (pb,)),
                )
            else:
                pb = Placement(b, a.length, 0, b.length, b.width, False)
                sheets = (Sheet("expensive", 0, 1000, 1000, (pa, pb)),)
            return Solution(self.name, sheets, ())

    monkeypatch.setattr("cutnest.params.pool_for", lambda method: (Solver(),))
    project = Project.model_validate(substitute_params(raw))
    result = optimize_params(raw, project.param, project.options, max_trials=10)
    assert result.best.values["size"] == expected
    assert result.improved == (objective == "cost" and not incomplete)


@requires_binary
def test_cost_sweep_prefers_cheaper_stock_over_fewer_sheets() -> None:
    raw = {
        "project": {"name": "cost sweep"},
        "param": {"size": {"value": 200, "min": 100, "max": 200, "step": 100}},
        "stock": {
            "small": {
                "material": "m",
                "length": 100,
                "width": 100,
                "thickness": 18,
                "quantity": 2,
                "cost": 10,
            },
            "large": {
                "material": "m",
                "length": 400,
                "width": 100,
                "thickness": 18,
                "quantity": 1,
                "cost": 50,
            },
        },
        "assembly": {
            "a": {
                "parts": [
                    {"stock": "m", "name": "p", "length": "param.size", "width": 100, "quantity": 2}
                ],
            }
        },
        "options": {"objective": "cost"},
    }
    project = Project.model_validate(substitute_params(raw))
    result = optimize_params(raw, project.param, project.options, max_trials=2)
    assert result.best.values["size"] == 100
    assert result.best.solution.total_cost(result.best.project.stock) == 20
    assert result.best.sheets == 2
    assert result.nominal.solution.total_cost(result.nominal.project.stock) == 50
    assert result.nominal.sheets == 1


@requires_binary
def test_sweep_prototype_all_marks_every_assembly() -> None:
    raw = {
        "project": {"name": "prototype all"},
        "param": {"size": {"value": 600, "min": 500, "max": 600, "step": 100}},
        "stock": {
            "s": {"material": "m", "length": 1000, "width": 1000, "thickness": 18, "quantity": 2}
        },
        "assembly": {
            "a": {
                "quantity": 2,
                "parts": [
                    {
                        "name": "p",
                        "length": "param.size",
                        "width": 1000,
                        "quantity": 1,
                        "stock": "m",
                    }
                ],
            }
        },
        "options": {},
    }
    project = Project.model_validate(substitute_params(raw))
    result = optimize_params(
        raw,
        project.param,
        project.options,
        max_trials=2,
        prototype_first=True,
        prototype_all=True,
        prototype_fill=False,
    )
    assert result.best.project.assembly["a"].prototype
    assert result.best.solution.parts_placed == 2


def test_sweep_uses_prototype_first_strategy(monkeypatch) -> None:
    raw = load_raw(PARAM_SAMPLE)
    raw["assembly"]["panel"]["quantity"] = 3
    raw["assembly"]["panel"]["prototype"] = True
    raw["assembly"]["panel"]["parts"][0]["quantity"] = 1
    project = Project.model_validate(substitute_params(raw))
    seen: list[set[int]] = []

    class Solver(NaiveStrategy):
        def solve(self, plan, options):
            seen.append({inst.assembly_index for inst in plan.instances})
            return super().solve(plan, options)

    monkeypatch.setattr("cutnest.params.pool_for", lambda method: (Solver(),))
    optimize_params(raw, project.param, project.options, max_trials=10, prototype_first=True)
    assert {0} in seen
    assert {1, 2} in seen
    assert {0, 1, 2} not in seen


@requires_binary
def test_optimize_progress_callback_fires_per_trial() -> None:
    project = load_project(PARAM_SAMPLE)
    raw = load_raw(PARAM_SAMPLE)
    seen: list[tuple[int, int]] = []
    optimize_params(
        raw,
        project.param,
        project.options,
        max_trials=2000,
        on_trial=lambda run, total: seen.append((run, total)),
    )
    assert len(seen) == 5
    assert seen[-1] == (5, 5)


def test_resolve_project_applies_override() -> None:
    raw = load_raw(PARAM_SAMPLE)
    project = resolve_project(raw, {"len": 580})
    assert project.assembly["panel"].parts[0].length == 580.0


# --- CLI --------------------------------------------------------------------


@requires_binary
def test_cli_optimize_params_reduces_sheets(tmp_path: Path) -> None:
    runner = CliRunner()
    result = runner.invoke(
        main,
        ["-p", str(PARAM_SAMPLE), "-o", str(tmp_path / "x.pdf"), "--optimize-params"],
    )
    assert result.exit_code == 0, result.output
    assert "param optimization" in result.output
    assert "saved 2 sheets" in result.output
    assert "sheets used:    2" in result.output


def test_cli_optimize_params_without_params_errors(tmp_path: Path) -> None:
    runner = CliRunner()
    result = runner.invoke(
        main,
        ["-p", str(SAMPLE_CUTLIST), "-o", str(tmp_path / "x.pdf"), "--optimize-params"],
    )
    assert result.exit_code == 2
    assert "needs at least one [param" in result.output


def test_cli_param_trials_cap_rejects_large_grid(tmp_path: Path) -> None:
    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "-p",
            str(PARAM_SAMPLE),
            "-o",
            str(tmp_path / "x.pdf"),
            "--optimize-params",
            "--param-trials",
            "3",
        ],
    )
    assert result.exit_code == 2
    assert "over the 3 cap" in result.output


@requires_binary
def test_cli_nominal_run_ignores_params(tmp_path: Path) -> None:
    # Without --optimize-params the nominal dimensions are used as-is.
    runner = CliRunner()
    result = runner.invoke(main, ["-p", str(PARAM_SAMPLE), "-o", str(tmp_path / "x.pdf")])
    assert result.exit_code == 0, result.output
    assert "param optimization" not in result.output
    assert "sheets used:    4" in result.output
