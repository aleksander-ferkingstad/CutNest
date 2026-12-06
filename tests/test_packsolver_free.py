"""Tests for the free (CNC / water / laser) PackingSolver strategy.

These exercise PackingSolver's ``rectangle`` solver, wrapped as
:class:`PackSolverFreeStrategy`. They run only when the ``packingsolver_rectangle``
binary is resolvable (env ``CUTNEST_PACKINGSOLVER_BIN`` pointing at a sibling
directory, or a user/bundled install); otherwise they skip so the default test
run on a bare machine stays green. The degrade-path tests need no binary.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from cutnest.expand import expand
from cutnest.loader import load_project
from cutnest.model import Project
from cutnest.pack import packsolver
from cutnest.pack.base import Placement, Sheet
from cutnest.pack.packsolver import PackSolverFreeStrategy
from cutnest.pack.registry import pool_for
from cutnest.pack.validate import validate_solution

REPO = Path(__file__).resolve().parents[1]
PROJECTS = REPO / "benchmarks" / "projects"

needs_free = pytest.mark.skipif(
    not packsolver.available_free(),
    reason="packingsolver_rectangle binary not available (set CUTNEST_PACKINGSOLVER_BIN)",
)

_STEMS = ["multi-stock", "with-oversize", "bookshelf-simple"]


# ---------------------------------------------------------------------------
# Routing (binary-free)
# ---------------------------------------------------------------------------


def test_registry_routes_free_to_free_strategy() -> None:
    pool = pool_for("free")
    assert len(pool) == 1
    assert pool[0].name == "packsolver-free"


# ---------------------------------------------------------------------------
# Degrade paths (binary-free: the guards trip before any subprocess call)
# ---------------------------------------------------------------------------


def test_free_degrades_on_guillotine_request() -> None:
    # The free engine refuses guillotine work (the guillotine engine owns it).
    project = load_project(PROJECTS / "multi-stock.toml")
    plan = expand(project)
    opts = project.options.model_copy(update={"cut_method": "guillotine"})
    sol = PackSolverFreeStrategy().solve(plan, opts)
    assert sol.sheets == ()
    assert len(sol.unplaced) == len(plan)


@needs_free
def test_free_respects_grain_lock() -> None:
    # Grain lock pins each grained part's orientation via PackingSolver's
    # per-item ORIENTED column; the free solver places everything and the oracle
    # (which now checks grain) agrees.
    project = load_project(PROJECTS / "grain-locked.toml")
    plan = expand(project)
    opts = project.options.model_copy(update={"cut_method": "free"})

    sol = PackSolverFreeStrategy().solve(plan, opts)

    assert not validate_solution(sol, plan, opts)
    assert sol.parts_placed == len(plan)
    assert sol.unplaced == ()


# ---------------------------------------------------------------------------
# Real solves (binary-gated)
# ---------------------------------------------------------------------------


@needs_free
@pytest.mark.parametrize("stem", _STEMS)
def test_free_is_feasible_and_places_everything(stem: str) -> None:
    project = load_project(PROJECTS / f"{stem}.toml")
    plan = expand(project)
    opts = project.options.model_copy(update={"cut_method": "free", "deep_budget": 10.0})

    sol = PackSolverFreeStrategy().solve(plan, opts)

    # Self-validating strategy: the oracle must agree and nothing may drop.
    assert not validate_solution(sol, plan, opts)
    assert sol.parts_placed == len(plan)
    assert sol.unplaced == ()


@needs_free
@pytest.mark.parametrize(
    ("objective", "stock_id", "count", "cost"),
    [("sheets", "large", 1, 50.0), ("cost", "small", 2, 20.0)],
)
def test_free_mixed_stock_sizes_respect_the_selected_objective(
    objective: str, stock_id: str, count: int, cost: float
) -> None:
    project = load_project(PROJECTS / "cost-objective.toml")
    plan = expand(project)
    options = project.options.model_copy(update={"cut_method": "free", "objective": objective})

    solution = PackSolverFreeStrategy().solve(plan, options)

    assert not validate_solution(solution, plan, options)
    assert not solution.unplaced
    assert solution.sheets_per_stock() == {stock_id: count}
    assert solution.total_cost(project.stock) == cost


@pytest.mark.parametrize(
    ("budget", "initial_partial", "retry_succeeds", "expected_budgets", "placed"),
    [
        (0.0, False, True, [1.0, 10.0], 2),
        (0.0, False, False, [1.0, 10.0], 0),
        (3.0, False, True, [3.0], 0),
        (0.0, True, True, [1.0], 1),
    ],
)
def test_free_automatic_budget_retries_only_an_empty_solve(
    monkeypatch, budget, initial_partial, retry_succeeds, expected_budgets, placed
) -> None:
    project = load_project(PROJECTS / "cost-objective.toml")
    plan = expand(project)
    options = project.options.model_copy(
        update={"cut_method": "free", "objective": "sheets", "deep_budget": budget}
    )
    budgets = []
    monkeypatch.setattr(packsolver, "_binary", lambda *args: "test-binary")

    def fake_solve(self, binary, instances, stocks, options, time_limit, **kwargs):
        budgets.append(time_limit)
        stock = next(stock for stock in stocks if stock.id == "small")
        selected = (
            instances
            if time_limit == 10.0 and retry_succeeds
            else instances[: 1 if initial_partial else 0]
        )
        return [
            Sheet(
                stock.id,
                index,
                stock.length,
                stock.width,
                (Placement(instance, 0, 0, instance.length, instance.width, False),),
            )
            for index, instance in enumerate(selected)
        ]

    monkeypatch.setattr(PackSolverFreeStrategy, "_solve_material", fake_solve)
    solution = PackSolverFreeStrategy().solve(plan, options)

    assert budgets == expected_budgets
    assert solution.parts_placed == placed
    assert len(solution.unplaced) == len(plan.instances) - placed
    assert not validate_solution(solution, plan, options)


@pytest.mark.parametrize(("retry_fails", "placed"), [(False, 3), (True, 1)])
def test_free_retries_an_empty_material_without_discarding_other_materials(
    monkeypatch, caplog, retry_fails, placed
) -> None:
    project = load_project(PROJECTS / "cost-objective.toml")
    plan = expand(project)
    other_part = replace(plan.instances[0], material="other")
    other_stock = plan.stocks["small"].model_copy(update={"id": "other-small", "material": "other"})
    plan = replace(
        plan,
        instances=(*plan.instances, other_part),
        stocks={**plan.stocks, other_stock.id: other_stock},
        by_material={**plan.by_material, "other": (other_part,)},
        stocks_by_material={**plan.stocks_by_material, "other": [other_stock]},
    )
    options = project.options.model_copy(update={"cut_method": "free", "objective": "sheets"})
    calls = []
    monkeypatch.setattr(packsolver, "_binary", lambda *args: "test-binary")

    def fake_solve(self, binary, instances, stocks, options, time_limit, **kwargs):
        material = instances[0].material
        calls.append((material, time_limit))
        if material == "plywood" and time_limit == 1.0:
            return []
        if material == "plywood" and retry_fails:
            raise OSError("test retry failure")
        stock = stocks[0]
        return [
            Sheet(
                stock.id,
                index,
                stock.length,
                stock.width,
                (Placement(instance, 0, 0, instance.length, instance.width, False),),
            )
            for index, instance in enumerate(instances)
        ]

    monkeypatch.setattr(PackSolverFreeStrategy, "_solve_material", fake_solve)
    solution = PackSolverFreeStrategy().solve(plan, options)

    assert calls == [("plywood", 1.0), ("plywood", 10.0), ("other", 1.0)]
    assert solution.parts_placed == placed
    assert len(solution.unplaced) == len(plan.instances) - placed
    assert not validate_solution(solution, plan, options)
    if retry_fails:
        assert "test retry failure" in caplog.text


@needs_free
def test_free_kerf_zero_allows_touching_parts() -> None:
    # kerf=0 (e.g. a laser) means no saw gap is reserved; parts may abut.
    project = load_project(PROJECTS / "multi-stock.toml")
    plan = expand(project)
    opts = project.options.model_copy(update={"cut_method": "free", "kerf": 0.0})

    sol = PackSolverFreeStrategy().solve(plan, opts)

    assert not validate_solution(sol, plan, opts)
    assert sol.parts_placed == len(plan)


def _spacing_project(part_spacing: float) -> Project:
    # Four 480x480 parts tile a 1000x1000 sheet flush (2x2). A 60 mm clearance
    # inflates them to 540x540, so only one fits per sheet -> more sheets.
    return Project.model_validate(
        {
            "project": {"name": "s", "units": "mm"},
            "stock": {
                "sh": {
                    "material": "m",
                    "length": 1000,
                    "width": 1000,
                    "thickness": 18,
                    "quantity": 10,
                }
            },
            "assembly": {
                "a": {
                    "quantity": 1,
                    "parts": [
                        {"stock": "m", "name": "p", "length": 480, "width": 480, "quantity": 4}
                    ],
                }
            },
            "options": {"cut_method": "free", "kerf": 0.0, "part_spacing": part_spacing},
        }
    )


@needs_free
def test_part_spacing_reserves_clearance() -> None:
    tight = _spacing_project(0.0)
    plan_t = expand(tight)
    sol_t = PackSolverFreeStrategy().solve(plan_t, tight.options)
    assert not validate_solution(sol_t, plan_t, tight.options)
    assert sol_t.sheets_used == 1  # 4 fit flush on one sheet

    spaced = _spacing_project(60.0)
    plan_s = expand(spaced)
    sol_s = PackSolverFreeStrategy().solve(plan_s, spaced.options)
    assert not validate_solution(sol_s, plan_s, spaced.options)
    assert sol_s.parts_placed == 4
    assert sol_s.sheets_used > sol_t.sheets_used  # clearance forces more sheets


@needs_free
def test_free_rotates_ungrained_part_when_needed() -> None:
    project = Project.model_validate(
        {
            "project": {"name": "rotation"},
            "stock": {
                "s": {"material": "m", "length": 100, "width": 200, "thickness": 18, "quantity": 1}
            },
            "assembly": {
                "a": {
                    "parts": [
                        {"stock": "m", "name": "p", "length": 150, "width": 90, "quantity": 1}
                    ]
                }
            },
            "options": {"cut_method": "free"},
        }
    )
    plan = expand(project)
    sol = PackSolverFreeStrategy().solve(plan, project.options)
    assert not validate_solution(sol, plan, project.options)
    assert sol.parts_placed == 1
    assert sol.sheets[0].placements[0].rotated
