"""Feasibility-oracle tests: every solver must produce a buildable plan.

Two layers:

* a **sweep** that runs the binary-free :class:`NaiveStrategy` over every real
  benchmark project plus the good fixtures and asserts each solution passes
  :func:`cutnest.pack.validate.validate_solution` -- this keeps the oracle
  itself exercised over real geometry without needing the external binary;
* a **fuzzer** (hypothesis) that throws random part/stock geometries -- including
  fractional millimetres and tight stock quantities -- at the packers and asserts
  the same. The naive packer is always fuzzed; the real PackingSolver engine is
  fuzzed too whenever its binary is available (this is the important layer -- it
  validates the actual shipped solver's output).

This is the regression net for the silent part-loss / overflow / over-inventory
bugs: anything that drops a part, overlaps two parts, runs off a sheet, or
exceeds stock fails here.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from cutnest.expand import PartInstance, Plan, expand
from cutnest.loader import load_project
from cutnest.model import Options, Project, Stock
from cutnest.pack import packsolver
from cutnest.pack.base import Placement, Sheet, Solution
from cutnest.pack.packsolver import PackSolverFreeStrategy, PackSolverStrategy
from cutnest.pack.prototype import PrototypeFirstStrategy
from cutnest.pack.registry import pool_for
from cutnest.pack.validate import assert_valid_solution, validate_solution
from cutnest.pack.workshop import WorkshopStrategy
from tests.conftest import NaiveStrategy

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
# Sweep: a valid solution over every real project, binary-free
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("project_file", SWEEP_PROJECTS, ids=lambda p: p.stem)
def test_naive_solutions_are_feasible(project_file: Path) -> None:
    """Solve every real project with the binary-free naive packer and assert the
    feasibility oracle accepts it. Exercises the oracle over real geometry
    without depending on the external solver."""
    project = load_project(project_file)
    plan = expand(project)
    options = project.options
    sol = NaiveStrategy().solve(plan, options)
    assert_valid_solution(sol, plan, options)


def _grain_plan_and_sheet(rotated: bool) -> tuple[Plan, Solution, Options]:
    """One grained part (600x400, grain='width') on a length-grained stock, so
    its grain requires a 90 degree rotation. Build a Solution placing it with the
    given ``rotated`` flag (footprint kept consistent so only grain can differ)."""
    stock = Stock(
        id="s",
        material="m",
        length=2000.0,
        width=1000.0,
        thickness=18.0,
        quantity=5,
        grain="length",
    )
    inst = PartInstance(
        assembly_id="a",
        assembly_index=0,
        target_index=0,
        part_id=1,
        part_name="panel",
        material="m",
        length=600.0,
        width=400.0,
        grain="width",
    )
    plan = Plan(
        instances=(inst,),
        stocks={"s": stock},
        by_material={"m": (inst,)},
        stocks_by_material={"m": [stock]},
    )
    length, width = (400.0, 600.0) if rotated else (600.0, 400.0)
    placement = Placement(instance=inst, x=0.0, y=0.0, length=length, width=width, rotated=rotated)
    sheet = Sheet("s", 0, 2000.0, 1000.0, (placement,), 0.0)
    sol = Solution(strategy="t", sheets=(sheet,), unplaced=())
    # free so the kerf/guillotine checks stay out of the way; isolate grain.
    return plan, sol, Options(cut_method="free")


def test_grain_check_flags_misoriented_part() -> None:
    plan, sol, options = _grain_plan_and_sheet(rotated=False)  # grain demands rotated=True
    violations = validate_solution(sol, plan, options)
    assert [v.kind for v in violations] == ["grain"]


def test_grain_check_passes_correctly_oriented_part() -> None:
    plan, sol, options = _grain_plan_and_sheet(rotated=True)
    assert not validate_solution(sol, plan, options)


def _mixed_grain_project(method: str, quantity: int = 2) -> Project:
    return Project.model_validate(
        {
            "project": {"name": "mixed grain"},
            "stock": {
                "length": {
                    "material": "m",
                    "length": 200,
                    "width": 100,
                    "thickness": 18,
                    "quantity": 1,
                    "grain": "length",
                    "cost": 100,
                },
                "width": {
                    "material": "m",
                    "length": 100,
                    "width": 200,
                    "thickness": 18,
                    "quantity": 1,
                    "grain": "width",
                    "cost": 10,
                },
            },
            "assembly": {
                "a": {
                    "parts": [
                        {
                            "stock": "m",
                            "name": "panel",
                            "length": 200,
                            "width": 100,
                            "quantity": quantity,
                            "grain": "length",
                        }
                    ],
                }
            },
            "options": {
                "cut_method": method,
                "allow_rotation": False,
                "objective": "cost",
            },
        }
    )


def test_grain_required_rotation_is_valid_even_when_rotation_disabled() -> None:
    data = _mixed_grain_project("free", 1).model_dump()
    del data["stock"]["length"]
    project = Project.model_validate(data)
    assert not project.options.allow_rotation


@pytest.mark.parametrize("method", ["guillotine", "free"])
@pytest.mark.parametrize("quantity,expected_ids", [(2, {"length", "width"}), (1, {"width"})])
def test_mixed_grain_groups_preserve_orientation_and_objective(
    monkeypatch, method: str, quantity: int, expected_ids: set[str]
) -> None:
    project = _mixed_grain_project(method, quantity)
    plan = expand(project)
    strategy = PackSolverStrategy() if method == "guillotine" else PackSolverFreeStrategy()
    monkeypatch.setattr(packsolver, "_binary", lambda *args: "test-binary")

    def fake_solve(binary, instances, stocks, options, time_limit, *, partial=False):
        stock = stocks[0]
        inst = instances[0]
        rotated = stock.grain == "width"
        placement = Placement(
            inst,
            0,
            0,
            inst.width if rotated else inst.length,
            inst.length if rotated else inst.width,
            rotated,
        )
        return [Sheet(stock.id, 0, stock.length, stock.width, (placement,))]

    monkeypatch.setattr(strategy, "_solve_material", fake_solve)
    solution = strategy.solve(plan, project.options)
    assert not validate_solution(solution, plan, project.options)
    assert solution.parts_placed == quantity
    assert {sheet.stock_id for sheet in solution.sheets} == expected_ids


def test_mixed_grain_prioritizes_parts_with_only_one_compatible_group() -> None:
    stocks = [
        Stock(
            id="length",
            material="m",
            length=200,
            width=100,
            thickness=18,
            quantity=1,
            grain="length",
        ),
        Stock(
            id="width", material="m", length=100, width=200, thickness=18, quantity=1, grain="width"
        ),
    ]
    common = [PartInstance("a", i, 0, None, "common", "m", 200, 50, "length") for i in range(2)]
    only_length = PartInstance("a", 0, 0, None, "length only", "m", 180, 50)
    only_width = PartInstance("a", 0, 0, None, "width only", "m", 50, 180)
    instances = [*common, only_length, only_width]
    options = Options(allow_rotation=False)

    def fake_solve(binary, parts, group, options, time_limit, *, partial=False, profits=None):
        stock = group[0]
        chosen = sorted(parts, key=lambda p: -(profits[id(p)] if profits else 1))[:2]
        placements = []
        cursor = 0.0
        for inst in chosen:
            rotated = inst.grain is not None and inst.grain != stock.grain
            length, width = (inst.width, inst.length) if rotated else (inst.length, inst.width)
            x, y = (0, cursor) if stock.grain == "length" else (cursor, 0)
            placements.append(Placement(inst, x, y, length, width, rotated))
            cursor += width if stock.grain == "length" else length
        return [Sheet(stock.id, 0, stock.length, stock.width, tuple(placements))]

    sheets = packsolver._solve_mixed_grain(fake_solve, "binary", instances, stocks, options, 1)
    plan = Plan(tuple(instances), {s.id: s for s in stocks}, {"m": tuple(instances)}, {"m": stocks})
    solution = Solution("test", tuple(sheets), ())
    assert solution.parts_placed == 4
    assert not validate_solution(solution, plan, options)


@pytest.mark.parametrize(
    ("method", "available"),
    [("guillotine", packsolver.available()), ("free", packsolver.available_free())],
)
@pytest.mark.parametrize("extra_stock", [False, True])
@pytest.mark.parametrize("prototype", [False, True])
def test_mixed_grain_real_solver(
    method: str, available: bool, prototype: bool, extra_stock: bool
) -> None:
    if not available:
        pytest.skip("PackingSolver binary not available")
    raw = _mixed_grain_project(method, 1).model_dump()
    quantity = 3 if extra_stock else 2
    expected_stocks = {"length", "width"}
    if extra_stock:
        raw["stock"]["extra"] = {**raw["stock"]["length"], "id": "extra", "cost": 20}
        expected_stocks.add("extra")
    if prototype:
        raw["assembly"]["a"]["quantity"] = quantity
        raw["assembly"]["a"]["prototype"] = True
    else:
        raw["assembly"]["a"]["parts"][0]["quantity"] = quantity
    project = Project.model_validate(raw)
    plan = expand(project)
    strategy = PackSolverStrategy() if method == "guillotine" else PackSolverFreeStrategy()
    if prototype:
        solution = PrototypeFirstStrategy(strategy, frozenset({"a"})).solve(plan, project.options)
    else:
        solution = strategy.solve(plan, project.options)
    assert not validate_solution(solution, plan, project.options)
    assert solution.parts_placed == quantity
    assert {sheet.stock_id for sheet in solution.sheets} == expected_stocks


@pytest.mark.parametrize("method", ["guillotine", "free"])
def test_clearance_check_rejects_short_gaps(method: str) -> None:
    from cutnest.pack.validate import _check_sheets

    def _p(idx: int, name: str, y: float) -> Placement:
        inst = PartInstance("x", idx, 0, None, name, "m", 100.0, 100.0)
        return Placement(inst, 0.0, y, 100.0, 100.0, False)

    def _sheet(gap: float) -> Solution:
        parts = (_p(0, "a", 0.0), _p(1, "b", 100.0 + gap))
        return Solution("t", (Sheet("s", 0, 1000.0, 1000.0, parts, 0.0),), ())

    opts = Options.model_validate({"cut_method": method, "kerf": 3.175, "part_spacing": 0.1})
    assert not [v for v in _check_sheets(_sheet(3.275), opts) if v.kind == "kerf"]
    assert [v for v in _check_sheets(_sheet(3.25), opts) if v.kind == "kerf"]
    assert [v for v in _check_sheets(_sheet(0.0), opts) if v.kind == "kerf"]


@pytest.mark.parametrize("method", ["guillotine", "free"])
def test_clearance_check_rejects_diagonal_near_miss(method: str) -> None:
    from cutnest.pack.validate import _check_sheets

    a = PartInstance("a", 0, 0, None, "a", "m", 100, 100)
    b = PartInstance("a", 0, 0, None, "b", "m", 100, 100)
    placements = (
        Placement(a, 0, 0, 100, 100, False),
        Placement(b, 101, 101, 100, 100, False),
    )
    sol = Solution("t", (Sheet("s", 0, 1000, 1000, placements),), ())
    opts = Options.model_validate({"cut_method": method, "kerf": 2})
    assert [v for v in _check_sheets(sol, opts) if v.kind == "kerf"]


@pytest.mark.parametrize(
    ("method", "available"),
    [("guillotine", packsolver.available()), ("free", packsolver.available_free())],
)
def test_fractional_clearance_real_solver(method: str, available: bool) -> None:
    if not available:
        pytest.skip("PackingSolver binary not available")
    project = Project.model_validate(
        {
            "project": {"name": "fractional clearance"},
            "stock": {
                "s": {
                    "material": "m",
                    "length": 203.4,
                    "width": 80.1,
                    "thickness": 18,
                    "quantity": 1,
                }
            },
            "assembly": {
                "a": {
                    "parts": [
                        {"stock": "m", "name": "p", "length": 100.01, "width": 80.02, "quantity": 2}
                    ],
                }
            },
            "options": {
                "cut_method": method,
                "kerf": 3.14,
                "part_spacing": 0.03,
                "allow_rotation": False,
            },
        }
    )
    plan = expand(project)
    strategy = PackSolverStrategy() if method == "guillotine" else PackSolverFreeStrategy()
    solution = strategy.solve(plan, project.options)
    assert solution.parts_placed == 2
    assert not validate_solution(solution, plan, project.options)
    a, b = sorted(solution.sheets[0].placements, key=lambda p: p.x)
    assert b.x - (a.x + a.length) >= 3.17


def test_workshop_prefers_fewer_cuts_without_using_more_sheets() -> None:
    stock = Stock(id="s", material="m", length=500, width=500, thickness=18, quantity=2)
    a = PartInstance("a", 0, 0, None, "a", "m", 200, 200)
    b = PartInstance("a", 0, 0, None, "b", "m", 200, 200)
    plan = Plan((a, b), {"s": stock}, {"m": (a, b)}, {"m": [stock]})

    class Solver:
        name = "test"

        def available(self):
            return True

        def solve(self, plan, options):
            pa = Placement(a, 0, 0, 200, 200, False)
            if options.first_cut == "horizontal":
                pb = Placement(b, 200, 0, 200, 200, False)
                return Solution(self.name, (Sheet("s", 0, 500, 500, (pa, pb)),), ())
            if options.first_cut == "vertical":
                pb = Placement(b, 0, 0, 200, 200, False)
                return Solution(
                    self.name,
                    (Sheet("s", 0, 500, 500, (pa,)), Sheet("s", 1, 500, 500, (pb,))),
                    (),
                )
            pb = Placement(b, 250, 250, 200, 200, False)
            return Solution(self.name, (Sheet("s", 0, 500, 500, (pa, pb)),), ())

    options = Options(prefer_fewer_cuts=True)
    solution = WorkshopStrategy(Solver()).solve(plan, options)
    assert not validate_solution(solution, plan, options)
    assert solution.sheets_used == 1
    assert solution.sheets[0].placements[1].x == 200
    assert solution.sheets[0].placements[1].y == 0


def test_workshop_considers_two_stage_with_fixed_first_cut() -> None:
    stock = Stock(id="s", material="m", length=500, width=500, thickness=18, quantity=1)
    a = PartInstance("a", 0, 0, None, "a", "m", 200, 200)
    b = PartInstance("a", 0, 0, None, "b", "m", 200, 200)
    plan = Plan((a, b), {"s": stock}, {"m": (a, b)}, {"m": [stock]})
    tried = set()

    class Solver:
        name = "test"

        def available(self):
            return True

        def solve(self, plan, options):
            tried.add((options.cut_stages, options.first_cut))
            pa = Placement(a, 0, 0, 200, 200, False)
            if (options.cut_stages, options.first_cut) == (2, "horizontal"):
                pb = Placement(b, 200, 0, 200, 200, False)
            else:
                pb = Placement(b, 250, 250, 200, 200, False)
            return Solution(self.name, (Sheet("s", 0, 500, 500, (pa, pb)),), ())

    options = Options(prefer_fewer_cuts=True)
    solution = WorkshopStrategy(Solver()).solve(plan, options)
    assert not validate_solution(solution, plan, options)
    assert {(2, "horizontal"), (2, "vertical")} <= tried
    assert solution.sheets[0].placements[1].x == 200
    assert solution.sheets[0].placements[1].y == 0

    tried.clear()
    fixed_options = options.model_copy(update={"first_cut": "horizontal"})
    WorkshopStrategy(Solver()).solve(plan, fixed_options)
    assert tried == {(3, "horizontal"), (2, "horizontal")}


def test_part_spacing_accepts_nonnegative() -> None:
    assert Options(part_spacing=5.0).part_spacing == 5.0
    assert Options().part_spacing == 0.0
    with pytest.raises(ValidationError):
        Options(part_spacing=-1.0)


def test_first_cut_accepts_known_values_only() -> None:
    for v in ("any", "horizontal", "vertical"):
        assert Options(first_cut=v).first_cut == v
    assert Options().first_cut == "any"
    with pytest.raises(ValidationError):
        Options(first_cut="rip")  # type: ignore[arg-type]  # invalid by design


def test_cut_stages_accepts_2_and_3_only() -> None:
    assert Options(cut_stages=2).cut_stages == 2
    assert Options(cut_stages=3).cut_stages == 3
    assert Options().cut_stages == 3  # default
    for bad in (1, 4, 0):
        with pytest.raises(ValidationError):
            Options(cut_stages=bad)  # type: ignore[arg-type]  # invalid by design


def test_cost_objective_requires_priced_stock() -> None:
    base = {
        "project": {"name": "c", "units": "mm"},
        "stock": {
            "s": {
                "material": "ply",
                "length": 1000,
                "width": 1000,
                "thickness": 18,
                "quantity": 4,
            }  # no cost
        },
        "assembly": {
            "a": {
                "quantity": 1,
                "parts": [
                    {"stock": "ply", "name": "p", "length": 400, "width": 400, "quantity": 1}
                ],
            }
        },
        "options": {"objective": "cost"},
    }
    with pytest.raises(ValidationError, match="objective='cost' needs every stock priced"):
        Project.model_validate(base)
    # With a price it validates.
    base["stock"]["s"]["cost"] = 100  # type: ignore[index]
    assert Project.model_validate(base).options.objective == "cost"


def test_pool_per_cut_method_is_the_matching_packsolver() -> None:
    """Each cut method maps to its PackingSolver wrapper: rectangleguillotine
    for guillotine, rectangle for free."""
    assert [type(s) for s in pool_for("guillotine")] == [PackSolverStrategy]
    assert [type(s) for s in pool_for("free")] == [PackSolverFreeStrategy]


# ---------------------------------------------------------------------------
# Fuzzer: random geometry against the packers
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
def test_fuzz_naive_feasible(plan_opts: tuple[Plan, Options]) -> None:
    plan, options = plan_opts
    sol = NaiveStrategy().solve(plan, options)
    assert not validate_solution(sol, plan, options)


@pytest.mark.skipif(not packsolver.available(), reason="PackingSolver binary not available")
@settings(max_examples=25, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(_plan_and_options())
def test_fuzz_packsolver_feasible(plan_opts: tuple[Plan, Options]) -> None:
    plan, options = plan_opts
    # A short budget keeps each example fast; PackingSolver reaches its best in
    # well under a second. Whatever it returns must pass the feasibility oracle
    # (it self-validates and degrades to all-unplaced rather than ship a bad
    # layout, so this is the contract: a feasible solution, every time).
    sol = PackSolverStrategy().solve(plan, options.model_copy(update={"deep_budget": 0.5}))
    assert not validate_solution(sol, plan, options)
