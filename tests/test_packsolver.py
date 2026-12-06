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
from cutnest.model import Project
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
    # grain-locked.toml is guillotine with grained parts. Every grained part
    # must sit in the orientation its grain requires relative to the stock grain
    # (via PackingSolver's per-item ORIENTED column), and nothing may drop.
    project = load_project(PROJECTS / "grain-locked.toml")
    plan = expand(project)
    options = project.options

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


def _priced_project(cost_a: float, cost_b: float) -> Project:
    # Two same-size stocks of one material; only price differs. The cost
    # objective must spend on the cheaper one, whichever it is.
    return Project.model_validate(
        {
            "project": {"name": "c", "units": "mm"},
            "stock": {
                "a": {
                    "material": "ply",
                    "length": 1000,
                    "width": 1000,
                    "thickness": 18,
                    "quantity": 10,
                    "cost": cost_a,
                },
                "b": {
                    "material": "ply",
                    "length": 1000,
                    "width": 1000,
                    "thickness": 18,
                    "quantity": 10,
                    "cost": cost_b,
                },
            },
            "assembly": {
                "x": {
                    "quantity": 1,
                    "parts": [
                        {"stock": "ply", "name": "p", "length": 1000, "width": 1000, "quantity": 4}
                    ],
                }
            },
            "options": {"objective": "cost"},
        }
    )


def test_cost_objective_picks_cheapest_stock() -> None:
    # 4 parts -> 4 sheets; the cost objective must use the cheaper-priced stock,
    # and the choice flips when the prices flip.
    proj_a = _priced_project(100, 200)
    plan_a = expand(proj_a)
    sol_a = PackSolverStrategy().solve(plan_a, proj_a.options)
    assert not validate_solution(sol_a, plan_a, proj_a.options)
    assert sol_a.parts_placed == 4
    assert {s.stock_id for s in sol_a.sheets} == {"a"}

    proj_b = _priced_project(200, 100)
    plan_b = expand(proj_b)
    sol_b = PackSolverStrategy().solve(plan_b, proj_b.options)
    assert {s.stock_id for s in sol_b.sheets} == {"b"}


@pytest.mark.parametrize(
    ("objective", "stock_id", "count", "cost"),
    [("sheets", "large", 1, 50.0), ("cost", "small", 2, 20.0)],
)
def test_mixed_stock_sizes_respect_the_selected_objective(
    objective: str, stock_id: str, count: int, cost: float
) -> None:
    project = load_project(PROJECTS / "cost-objective.toml")
    plan = expand(project)
    options = project.options.model_copy(update={"objective": objective})

    solution = PackSolverStrategy().solve(plan, options)

    assert not validate_solution(solution, plan, options)
    assert not solution.unplaced
    assert solution.sheets_per_stock() == {stock_id: count}
    assert solution.total_cost(project.stock) == cost


@pytest.mark.parametrize("first_cut", ["any", "horizontal", "vertical"])
def test_packsolver_honours_first_cut(first_cut: str) -> None:
    # Forcing the first guillotine cut direction must still place everything; an
    # unaccepted value would make the solver error and the strategy degrade.
    project = load_project(PROJECTS / "multi-stock.toml")
    plan = expand(project)
    opts = project.options.model_copy(update={"first_cut": first_cut, "deep_budget": 5.0})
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
