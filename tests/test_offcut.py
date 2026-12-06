"""Offcut inventory: reclaimed scrap fed back as free stock the solver prefers."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from cutnest.expand import expand
from cutnest.model import Project
from cutnest.pack import packsolver
from cutnest.pack.packsolver import PackSolverStrategy
from cutnest.pack.validate import validate_solution

needs_binary = pytest.mark.skipif(
    not packsolver.available(),
    reason="PackingSolver binary not available ($CUTNEST_PACKINGSOLVER_BIN)",
)

_OFFCUT = {
    "scrap": {"material": "plywood", "length": 1000, "width": 1000, "thickness": 18, "quantity": 2}
}


def _proj(offcuts: dict, parts: list) -> Project:
    return Project.model_validate(
        {
            "project": {"name": "o", "units": "mm"},
            "stock": {
                "ply": {
                    "material": "plywood",
                    "length": 2440,
                    "width": 1220,
                    "thickness": 18,
                    "quantity": 5,
                }
            },
            "offcut": offcuts,
            "assembly": {"a": {"quantity": 1, "parts": [{"stock": "plywood", **p} for p in parts]}},
        }
    )


# --- model (binary-free) ---


def test_offcut_merged_into_stock_as_free_bin() -> None:
    p = _proj(_OFFCUT, [{"name": "x", "length": 400, "width": 400, "quantity": 1}])
    assert "scrap" in p.stock
    assert p.stock["scrap"].is_offcut and p.stock["scrap"].cost == 0.0
    assert not p.stock["ply"].is_offcut
    assert p.offcut_ids == frozenset({"scrap"})


def test_offcut_id_collision_rejected() -> None:
    with pytest.raises(ValidationError, match="collides with a stock id"):
        Project.model_validate(
            {
                "project": {"name": "o", "units": "mm"},
                "stock": {
                    "dup": {
                        "material": "m",
                        "length": 1000,
                        "width": 1000,
                        "thickness": 18,
                        "quantity": 1,
                    }
                },
                "offcut": {"dup": {"material": "m", "length": 500, "width": 500, "thickness": 18}},
                "assembly": {
                    "a": {
                        "quantity": 1,
                        "parts": [
                            {"stock": "m", "name": "p", "length": 100, "width": 100, "quantity": 1}
                        ],
                    }
                },
            }
        )


# --- solve (binary-gated) ---


@needs_binary
def test_offcuts_consumed_before_fresh() -> None:
    # Each 900x900 part fits a 1000x1000 offcut; the two free offcuts are used
    # before any fresh sheet, and the rest spill to fresh stock.
    p = _proj(_OFFCUT, [{"name": "panel", "length": 900, "width": 900, "quantity": 4}])
    plan = expand(p)
    sol = PackSolverStrategy().solve(plan, p.options)

    assert not validate_solution(sol, plan, p.options)
    assert sol.parts_placed == 4
    used = sum(1 for s in sol.sheets if s.stock_id in p.offcut_ids)
    fresh = sum(1 for s in sol.sheets if s.stock_id not in p.offcut_ids)
    assert used == 2  # both offcuts consumed
    assert fresh >= 1  # remainder on fresh stock


@needs_binary
def test_undersized_offcut_ignored() -> None:
    # A 300x300 offcut can't hold the 900x900 parts, so it stays unused.
    small = {
        "scrap": {
            "material": "plywood",
            "length": 300,
            "width": 300,
            "thickness": 18,
            "quantity": 3,
        }
    }
    p = _proj(small, [{"name": "panel", "length": 900, "width": 900, "quantity": 2}])
    plan = expand(p)
    sol = PackSolverStrategy().solve(plan, p.options)

    assert not validate_solution(sol, plan, p.options)
    assert sol.parts_placed == 2
    assert all(s.stock_id not in p.offcut_ids for s in sol.sheets)
