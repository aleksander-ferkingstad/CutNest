"""Run a GUI request using the same project and solver pipeline as the CLI."""

from __future__ import annotations

import copy
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from cutnest.gui.core import project_from_raw, solve
from cutnest.model import Project
from cutnest.pack.base import Solution
from cutnest.params import OptimizeResult, optimize_params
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
