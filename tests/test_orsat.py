"""Tests for the CP-SAT (`orsat`) packer."""

from __future__ import annotations

from itertools import combinations
from pathlib import Path

from cutnest.expand import expand
from cutnest.loader import load_project
from cutnest.model import Options
from cutnest.pack.cuts import CutsStrategy
from cutnest.pack.orsat import OrsatStrategy
from cutnest.pack.registry import get_strategy, implemented_strategies

FIXTURES = Path(__file__).resolve().parent / "fixtures"
FULL_SAMPLE = FIXTURES / "full_sample.toml"
# Small project used for budget>0 tests so the CP-SAT model build/solve
# stays inside a few seconds. The cuts warm-start packs it on 1 sheet,
# which CP-SAT can match trivially.
TINY_SAMPLE = FIXTURES / "tiny_orsat.toml"


# ---------------------------------------------------------------------------
# Registry wiring
# ---------------------------------------------------------------------------


def test_registry_returns_orsat_strategy() -> None:
    s = get_strategy("orsat")
    assert isinstance(s, OrsatStrategy)
    assert "orsat" in implemented_strategies()


def test_default_options_disable_orsat() -> None:
    """orsat_budget default = 0 means orsat is off unless explicitly enabled."""
    assert Options().orsat_budget == 0.0


# ---------------------------------------------------------------------------
# Budget = 0 fast paths
# ---------------------------------------------------------------------------


def test_budget_zero_returns_warm_start_solution() -> None:
    """With budget=0 and warm_start=True, orsat returns the cuts layout (relabeled)."""
    project = load_project(FULL_SAMPLE)
    plan = expand(project)
    cuts = CutsStrategy().solve(plan, project.options)
    orsat = OrsatStrategy().solve(plan, project.options)

    assert orsat.strategy == "orsat"
    assert orsat.sheets == cuts.sheets
    assert orsat.unplaced == cuts.unplaced


def test_budget_zero_cold_start_returns_empty_solution() -> None:
    """With budget=0 and warm_start=False, orsat returns no sheets, everything unplaced."""
    project = load_project(FULL_SAMPLE)
    plan = expand(project)
    orsat = OrsatStrategy(warm_start=False).solve(plan, project.options)

    assert orsat.strategy == "orsat"
    assert orsat.sheets == ()
    assert set(orsat.unplaced) == set(plan.instances)


# ---------------------------------------------------------------------------
# Budget > 0: feasibility + non-regression
# ---------------------------------------------------------------------------


def _options_with_budget(project_options: Options, budget: float) -> Options:
    return project_options.model_copy(update={"orsat_budget": budget})


def test_orsat_solution_is_valid() -> None:
    """Every placement is inside the sheet and parts don't overlap."""
    project = load_project(TINY_SAMPLE)
    plan = expand(project)
    options = _options_with_budget(project.options, 5.0)
    solution = OrsatStrategy().solve(plan, options)

    assert solution.unplaced == ()
    for sheet in solution.sheets:
        for p in sheet.placements:
            assert p.x >= -1e-6
            assert p.y >= -1e-6
            assert p.x + p.length <= sheet.length + 1e-6
            assert p.y + p.width <= sheet.width + 1e-6
        for a, b in combinations(sheet.placements, 2):
            assert not _overlaps(a, b), f"overlap on {sheet.stock_id}#{sheet.index}: {a} vs {b}"


def test_orsat_ties_or_beats_cuts_on_sheet_count() -> None:
    """The warm-start invariant: orsat result cannot use *more* sheets than cuts.

    CP-SAT is seeded with the cuts incumbent; even if the time budget
    runs out, the strategy falls back to the warm-start. So orsat's
    sheet count is always ≤ cuts'.
    """
    project = load_project(TINY_SAMPLE)
    plan = expand(project)
    options = _options_with_budget(project.options, 5.0)

    cuts = CutsStrategy().solve(plan, project.options)
    orsat = OrsatStrategy().solve(plan, options)

    assert orsat.sheets_used <= cuts.sheets_used


def test_orsat_places_all_parts_when_feasible() -> None:
    project = load_project(TINY_SAMPLE)
    plan = expand(project)
    options = _options_with_budget(project.options, 5.0)
    solution = OrsatStrategy().solve(plan, options)

    assert solution.parts_placed == len(plan)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _overlaps(a: object, b: object) -> bool:
    """True if two placements overlap (excluding kerf)."""
    # Type narrowing avoided to keep helper concise; both inputs are Placement.
    a_l, a_w = a.length, a.width  # pyright: ignore[reportAttributeAccessIssue]
    b_l, b_w = b.length, b.width  # pyright: ignore[reportAttributeAccessIssue]
    a_x, a_y = a.x, a.y  # pyright: ignore[reportAttributeAccessIssue]
    b_x, b_y = b.x, b.y  # pyright: ignore[reportAttributeAccessIssue]
    if a_x + a_l <= b_x + 1e-6 or b_x + b_l <= a_x + 1e-6:
        return False
    return not (a_y + a_w <= b_y + 1e-6 or b_y + b_w <= a_y + 1e-6)
