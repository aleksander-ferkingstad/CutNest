"""Feasibility-oracle tests: every strategy must produce a buildable plan.

Two layers:

* a **sweep** that runs the full constraint-appropriate strategy pool over every
  real benchmark project plus the good fixtures and asserts each solution passes
  :func:`cutnest.pack.validate.validate_solution`;
* a **fuzzer** (hypothesis) that throws random part/stock geometries -- including
  fractional millimetres and tight stock quantities -- at the guillotine engines
  and asserts the same.

This is the regression net for the silent part-loss / overflow / over-inventory
bugs the deep engines used to ship: anything that drops a part, overlaps two
parts, runs off a sheet, or exceeds stock fails here instead of ranking first.
"""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("ortools")  # colgen is part of the swept pool

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from cutnest.expand import PartInstance, Plan, expand
from cutnest.loader import load_project
from cutnest.model import Options, Stock
from cutnest.pack.colgen import ColgenStrategy
from cutnest.pack.cuts import CutsStrategy
from cutnest.pack.registry import pool_for
from cutnest.pack.validate import assert_valid_solution, validate_solution
from cutnest.pack.waste import WasteStrategy

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = REPO_ROOT / "tests" / "fixtures"

# Real, fully-resolved projects (no param refs, all parts fit) that load cleanly.
_GOOD_FIXTURES = [
    FIXTURES / "sample_cutlist.toml",
    FIXTURES / "full_sample.toml",
    FIXTURES / "tiny_orsat.toml",
]
SWEEP_PROJECTS = sorted((REPO_ROOT / "benchmarks" / "projects").glob("*.toml")) + _GOOD_FIXTURES


# ---------------------------------------------------------------------------
# Sweep: the shipped pool over every real project
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("project_file", SWEEP_PROJECTS, ids=lambda p: p.stem)
def test_pool_solutions_are_feasible(project_file: Path) -> None:
    project = load_project(project_file)
    plan = expand(project)
    options = project.options
    pool = list(pool_for(options.cut_method, options.objective))
    # colgen at budget 0 is a fast no-op (cuts warm-start); the budgeted path is
    # exercised by the fuzzer and the targeted colgen tests.
    if options.cut_method == "guillotine":
        pool.append(ColgenStrategy())
    assert pool, f"no strategies for cut_method {options.cut_method!r}"
    for strat in pool:
        sol = strat.solve(plan, options)
        assert_valid_solution(sol, plan, options)


def test_colgen_budgeted_is_feasible_on_benches() -> None:
    """The budgeted column-generation path (decode + integer recovery) must
    stay feasible on the small/medium benches -- this is where quantity,
    discretization, and deadline-fallback bugs surface."""
    small = ["kitchen", "multi-stock", "with-oversize", "grain-locked", "tight-kerf-fit"]
    for stem in small:
        pf = REPO_ROOT / "benchmarks" / "projects" / f"{stem}.toml"
        if not pf.exists():
            continue
        project = load_project(pf)
        plan = expand(project)
        options = project.options.model_copy(update={"deep_budget": 3.0})
        sol = ColgenStrategy().solve(plan, options)
        assert_valid_solution(sol, plan, options)


# ---------------------------------------------------------------------------
# Fuzzer: random geometry against the guillotine engines
# ---------------------------------------------------------------------------


@st.composite
def _plan_and_options(draw: st.DrawFn) -> tuple[Plan, Options]:
    stock_l = draw(st.integers(min_value=800, max_value=2440))
    stock_w = draw(st.integers(min_value=600, max_value=1220))
    quantity = draw(st.integers(min_value=1, max_value=30))
    kerf = float(draw(st.sampled_from([0, 3, 4])))
    allow_rotation = draw(st.booleans())

    n_types = draw(st.integers(min_value=1, max_value=6))
    parts: list[PartInstance] = []
    for i in range(n_types):
        # Dimensions can carry a fractional millimetre to stress discretization.
        length = float(draw(st.integers(min_value=50, max_value=stock_l)))
        width = float(draw(st.integers(min_value=50, max_value=stock_w)))
        if draw(st.booleans()):
            length += 0.4
        if draw(st.booleans()):
            width += 0.4
        # Clamp so the part still fits the bare sheet in some orientation.
        length = min(length, float(stock_l))
        width = min(width, float(stock_w))
        demand = draw(st.integers(min_value=1, max_value=4))
        for _ in range(demand):
            parts.append(
                PartInstance(
                    assembly_id="a",
                    assembly_index=0,
                    target_index=i,
                    part_id=i,
                    part_name=f"p{i}",
                    material="m",
                    length=length,
                    width=width,
                )
            )

    stock = Stock(
        id="s",
        material="m",
        length=float(stock_l),
        width=float(stock_w),
        thickness=18.0,
        quantity=quantity,
    )
    plan = Plan(
        instances=tuple(parts),
        stocks={"s": stock},
        by_material={"m": tuple(parts)},
        stocks_by_material={"m": [stock]},
    )
    options = Options(kerf=kerf, allow_rotation=allow_rotation, cut_method="guillotine")
    return plan, options


@settings(max_examples=120, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(_plan_and_options())
def test_fuzz_heuristics_feasible(plan_opts: tuple[Plan, Options]) -> None:
    plan, options = plan_opts
    for strat in (CutsStrategy(), WasteStrategy()):
        sol = strat.solve(plan, options)
        assert not validate_solution(sol, plan, options), strat.name


@settings(max_examples=25, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(_plan_and_options())
def test_fuzz_colgen_feasible(plan_opts: tuple[Plan, Options]) -> None:
    plan, options = plan_opts
    # A short budget deliberately forces some runs onto the deadline-fallback
    # path; that path must still be feasible (no dropped parts, no over-inventory).
    sol = ColgenStrategy().solve(plan, options.model_copy(update={"deep_budget": 0.5}))
    assert not validate_solution(sol, plan, options)
