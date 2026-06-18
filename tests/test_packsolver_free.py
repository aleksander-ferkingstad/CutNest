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
    opts = project.options.model_copy(update={"cut_method": "free", "respect_grain": True})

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


@needs_free
def test_free_honours_no_rotation() -> None:
    # allow_rotation=False forwards --no-item-rotation; every placement keeps
    # the part's declared orientation.
    project = load_project(PROJECTS / "multi-stock.toml")
    plan = expand(project)
    opts = project.options.model_copy(update={"cut_method": "free", "allow_rotation": False})

    sol = PackSolverFreeStrategy().solve(plan, opts)

    assert not validate_solution(sol, plan, opts)
    assert all(not p.rotated for s in sol.sheets for p in s.placements)
