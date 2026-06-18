"""Tests for the PackingSolver-backed strategy.

These run only when the PackingSolver binary is resolvable (env
``CUTNEST_PACKINGSOLVER_BIN`` or a bundled binary); otherwise they skip, so the
default test run on a machine without the extra stays green. When the binary is
present they assert the round-trip produces a feasible solution (the oracle
self-check) that places every part and drops nothing.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from cutnest.expand import expand
from cutnest.loader import load_project
from cutnest.pack import packsolver
from cutnest.pack.base import lock_rotation
from cutnest.pack.packsolver import PackSolverStrategy
from cutnest.pack.validate import validate_solution

pytestmark = pytest.mark.skipif(
    not packsolver.available(),
    reason="PackingSolver binary not available (set CUTNEST_PACKINGSOLVER_BIN)",
)

REPO = Path(__file__).resolve().parents[1]
PROJECTS = REPO / "benchmarks" / "projects"

_STEMS = ["multi-stock", "with-oversize", "bookshelf-simple", "cutlistevo-comparison"]


@pytest.mark.parametrize("stem", _STEMS)
def test_packsolver_is_feasible_and_places_everything(stem: str) -> None:
    project = load_project(PROJECTS / f"{stem}.toml")
    plan = expand(project)
    options = project.options.model_copy(update={"deep_budget": 10.0})

    sol = PackSolverStrategy().solve(plan, options)

    # The strategy self-validates; assert the oracle agrees and nothing dropped.
    assert not validate_solution(sol, plan, options)
    assert sol.parts_placed == len(plan)
    assert sol.unplaced == ()


def test_packsolver_respects_grain_lock() -> None:
    # grain-locked.toml is guillotine + respect_grain=true. Every grained part
    # must sit in the orientation its grain requires relative to the stock grain
    # (via PackingSolver's per-item ORIENTED column), and nothing may drop.
    project = load_project(PROJECTS / "grain-locked.toml")
    plan = expand(project)
    options = project.options
    assert options.respect_grain

    sol = PackSolverStrategy().solve(plan, options)

    assert not validate_solution(sol, plan, options)
    assert sol.parts_placed == len(plan)
    assert sol.unplaced == ()
    for sheet in sol.sheets:
        stock_grain = plan.stocks[sheet.stock_id].grain
        for p in sheet.placements:
            required = lock_rotation(p.instance, stock_grain)
            if required is None or p.instance.length == p.instance.width:
                continue
            assert p.rotated == required


@pytest.mark.parametrize("stages", [2, 3])
def test_packsolver_honours_cut_stages(stages: int) -> None:
    # Both 2-stage (head-saw) and 3-stage (panel saw) must produce a feasible
    # layout that places everything. An unaccepted --number-of-stages value
    # would make the solver error and the strategy degrade to all-unplaced.
    project = load_project(PROJECTS / "multi-stock.toml")
    plan = expand(project)
    opts = project.options.model_copy(update={"cut_stages": stages, "deep_budget": 5.0})
    sol = PackSolverStrategy().solve(plan, opts)
    assert not validate_solution(sol, plan, opts)
    assert sol.parts_placed == len(plan)


def test_packsolver_degrades_when_inapplicable() -> None:
    # cut_method=free is out of scope for the guillotine binary -> degrade to
    # all-unplaced so the ranker discards it rather than shipping a bad plan.
    project = load_project(PROJECTS / "multi-stock.toml")
    plan = expand(project)
    free_opts = project.options.model_copy(update={"cut_method": "free", "deep_budget": 5.0})
    sol = PackSolverStrategy().solve(plan, free_opts)
    assert sol.sheets == ()
    assert len(sol.unplaced) == len(plan)
