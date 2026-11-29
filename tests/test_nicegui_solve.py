"""Tests for independent NiceGUI solve snapshots."""

from __future__ import annotations

import copy
import tomllib
from types import SimpleNamespace

import pytest

from cutnest.nicegui import solve
from cutnest.params import ParamError, grid_size, optimize_params

from .conftest import REPO_ROOT, SAMPLE_CUTLIST, NaiveStrategy


def test_solve_keeps_input_and_forwards_run_settings(monkeypatch):
    with SAMPLE_CUTLIST.open("rb") as file:
        raw = tomllib.load(file)
    before = copy.deepcopy(raw)
    calls = {}

    def fake_solve(project, options, *, test_fit, prototype_first):
        calls.update(test_fit=test_fit, prototype_first=prototype_first)
        from cutnest.expand import expand

        return NaiveStrategy().solve(expand(project, test_fit=test_fit), options)

    monkeypatch.setattr(solve, "solve", fake_solve)
    result = solve.run_project(raw, solve.RunOptions(test_fit=True, prototype_first=True))
    assert calls == {"test_fit": True, "prototype_first": True}
    assert raw == before
    assert result.solution.parts_placed > 0
    assert result.parameter_result is None


def test_parameter_search_requires_parameters():
    with SAMPLE_CUTLIST.open("rb") as file:
        raw = tomllib.load(file)
    with pytest.raises(ParamError, match=r"no .* blocks defined"):
        solve.run_project(raw, solve.RunOptions(optimize_dimensions=True))


def test_grid_preflight_matches_optimizer_and_avoids_over_cap_allocation(monkeypatch):
    with (REPO_ROOT / "tests" / "fixtures" / "param_sample.toml").open("rb") as file:
        raw = tomllib.load(file)
    project = solve.project_from_raw(raw)
    assert solve.checked_grid_size(project.param, 100) == grid_size(project.param)
    huge = project.param["len"].model_copy(update={"step": 1e-12})
    monkeypatch.setattr(type(huge), "grid", lambda _self: pytest.fail("allocated huge grid"))
    with pytest.raises(ParamError, match="exceeds"):
        solve.checked_grid_size({"len": huge}, 2000)


def test_parameter_search_uses_normalized_input_and_run_options(monkeypatch):
    with (REPO_ROOT / "tests" / "fixtures" / "param_sample.toml").open("rb") as file:
        raw = tomllib.load(file)
    raw["project"]["units"] = "inch"
    original = copy.deepcopy(raw)
    calls = {}

    def fake_optimize(normalized, params, options, **kwargs):
        calls.update(normalized=normalized, params=params, options=options, **kwargs)
        project = solve.project_from_raw(original)
        return SimpleNamespace(best=SimpleNamespace(project=project))

    def fake_solve(project, options, *, test_fit, prototype_first):
        from cutnest.expand import expand

        return NaiveStrategy().solve(expand(project, test_fit=test_fit), options)

    monkeypatch.setattr(solve, "optimize_params", fake_optimize)
    monkeypatch.setattr(solve, "solve", fake_solve)
    progress = []
    result = solve.run_project(
        raw,
        solve.RunOptions(
            optimize_dimensions=True, max_trials=17, test_fit=True, prototype_first=True
        ),
        on_trial=lambda index, total: progress.append((index, total)),
    )
    assert calls["normalized"]["param"]["len"]["value"] == pytest.approx(605 * 25.4)
    assert calls["normalized"]["assembly"]["panel"]["parts"][0]["length"] == "param.len"
    assert calls["max_trials"] == 17
    assert calls["test_fit"] and calls["prototype_first"]
    calls["on_trial"](1, 4)
    assert progress == [(1, 4)]
    assert result.parameter_result is not None
    assert raw == original


def test_parameter_search_evaluates_test_fit_and_prototype_first(monkeypatch):
    with (REPO_ROOT / "tests" / "fixtures" / "param_sample.toml").open("rb") as file:
        raw = tomllib.load(file)
    assembly = raw["assembly"]["panel"]
    assembly["quantity"] = 3
    assembly["prototype"] = True
    assembly["parts"][0]["quantity"] = 1
    project = solve.project_from_raw(raw)
    seen = []

    class Solver(NaiveStrategy):
        def solve(self, plan, options):
            seen.append({instance.assembly_index for instance in plan.instances})
            return super().solve(plan, options)

    monkeypatch.setattr("cutnest.params.pool_for", lambda method: (Solver(),))
    optimize_params(raw, project.param, project.options, max_trials=10, prototype_first=True)
    assert {0} in seen and {1, 2} in seen and {0, 1, 2} not in seen
    seen.clear()
    result = optimize_params(raw, project.param, project.options, max_trials=10, test_fit=True)
    assert seen and all(indexes == {0} for indexes in seen)
    assert result.best.solution.parts_placed == 1


def test_result_metrics_reports_non_guillotinable_layout(monkeypatch):
    from cutnest.expand import expand
    from cutnest.pack.cut_tree import NonGuillotinableError
    from cutnest.pack.metrics import total_reusable_offcut_area

    with SAMPLE_CUTLIST.open("rb") as file:
        raw = tomllib.load(file)
    project = solve.project_from_raw(raw)
    solution = NaiveStrategy().solve(expand(project), project.options)
    result = solve.RunResult(project, solution, None)

    metrics = solve.result_metrics(result)
    assert metrics.reusable_area == total_reusable_offcut_area(solution, project.options)
    assert metrics.cuts is not None

    def no_cut_tree(*_args):
        raise NonGuillotinableError("no guillotine tree")

    monkeypatch.setattr(solve, "total_reusable_offcut_area", no_cut_tree)
    unavailable = solve.result_metrics(result)
    assert unavailable.reusable_area is None
    assert unavailable.cuts is None
    assert unavailable.part_fit_count is None
