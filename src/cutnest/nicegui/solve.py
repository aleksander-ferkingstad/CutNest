"""Run a GUI request using the same project and solver pipeline as the CLI."""

from __future__ import annotations

import copy
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from cutnest.gui.core import project_from_raw, solve
from cutnest.model import Param, Project
from cutnest.pack.base import Solution
from cutnest.pack.cut_tree import NonGuillotinableError, recoverable_offcuts_per_sheet
from cutnest.pack.metrics import (
    BandTotal,
    banding_bom,
    largest_reusable_offcut_area,
    part_fit_count,
    reusable_cost_savings,
    total_cuts_count,
    total_reusable_offcut_area,
)
from cutnest.params import OptimizeResult, ParamError, optimize_params
from cutnest.units import to_mm


@dataclass(frozen=True)
class RunOptions:
    test_fit: bool = False
    prototype_first: bool = False
    optimize_dimensions: bool = False
    max_trials: int = 2000


@dataclass(frozen=True)
class RunResult:
    project: Project
    solution: Solution
    parameter_result: OptimizeResult | None


@dataclass(frozen=True)
class ResultMetrics:
    banding: list[BandTotal]
    cuts: int | None
    reusable_area: float | None
    largest_offcut: float | None
    reusable_count: int | None
    part_fit_count: int | None
    savings: float | None


def checked_grid_size(params: dict[str, Param], cap: int) -> int:
    """Count a search grid without allocating an obviously over-cap axis."""
    if not params:
        raise ParamError("no [param.*] blocks defined to optimize")
    size = 1
    for param in params.values():
        try:
            axis_minimum = int((param.max - param.min) / param.step + 1e-9) + 1
        except (OverflowError, ValueError) as error:
            raise ParamError("parameter grid is too large to calculate") from error
        if axis_minimum > cap // size:
            raise ParamError(
                f"param grid exceeds the {cap} cap; widen a 'step', drop a param, or raise the cap"
            )
        size *= len(param.grid())
        if size > cap:
            raise ParamError(
                f"param grid exceeds the {cap} cap; widen a 'step', drop a param, or raise the cap"
            )
    return size


def result_metrics(result: RunResult) -> ResultMetrics:
    """Calculate potentially expensive cut-tree metrics away from the UI thread."""
    project, solution = result.project, result.solution
    options = project.options
    try:
        reusable_area = total_reusable_offcut_area(solution, options)
        largest_offcut = largest_reusable_offcut_area(solution, options)
        reusable_count = sum(
            len(regions)
            for _, regions in recoverable_offcuts_per_sheet(
                solution.sheets,
                min_side=options.min_reusable_side,
                max_side=options.max_reusable_side,
            )
        )
        fits = part_fit_count(solution, project, options)
        cuts = total_cuts_count(solution, options) if options.cut_method == "guillotine" else None
        savings = reusable_cost_savings(solution, project.stock, options)
    except NonGuillotinableError:
        reusable_area = largest_offcut = reusable_count = fits = cuts = savings = None
    return ResultMetrics(
        banding_bom(solution, project.banding),
        cuts,
        reusable_area,
        largest_offcut,
        reusable_count,
        fits,
        savings,
    )


def run_project(
    raw: dict[str, Any],
    settings: RunOptions,
    *,
    on_trial: Callable[[int, int], None] | None = None,
) -> RunResult:
    """Solve an independent snapshot without changing the editable project."""
    snapshot = copy.deepcopy(raw)
    project = project_from_raw(snapshot)
    parameter_result = None
    if settings.optimize_dimensions:
        checked_grid_size(project.param, settings.max_trials)
        normalized = to_mm(copy.deepcopy(snapshot))
        parameter_result = optimize_params(
            normalized,
            project.param,
            project.options,
            max_trials=settings.max_trials,
            on_trial=on_trial,
            test_fit=settings.test_fit,
            prototype_first=settings.prototype_first,
        )
        project = parameter_result.best.project
    solution = solve(
        project,
        project.options,
        test_fit=settings.test_fit,
        prototype_first=settings.prototype_first,
    )
    return RunResult(project=project, solution=solution, parameter_result=parameter_result)
