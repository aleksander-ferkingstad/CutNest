"""Tests for the free (CNC / water / laser) PackingSolver strategy.

These exercise PackingSolver's ``rectangle`` solver, wrapped as
:class:`PackSolverFreeStrategy`. They run only when the ``packingsolver_rectangle``
binary is resolvable (env ``CUTNEST_PACKINGSOLVER_BIN`` pointing at a sibling
directory, or a user/bundled install); otherwise they skip so the default test
run on a bare machine stays green. The degrade-path tests need no binary.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from cutnest.expand import expand
from cutnest.loader import load_project
from cutnest.model import Project
from cutnest.pack import packsolver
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
