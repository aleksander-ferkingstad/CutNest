"""Tests for the column-generation engine and its building blocks.

Covers the type bucketing (:mod:`cutnest.pack.types`), the nested knapsack
pricer (:mod:`cutnest.pack.pricer`), and the end-to-end
:class:`~cutnest.pack.colgen.ColgenStrategy` -- including the invariants the
architecture relies on: never worse than ``cuts``, all parts placed, valid
guillotine geometry, and a sound lower-bound certificate.
"""

from __future__ import annotations

from itertools import combinations
from pathlib import Path

from cutnest.expand import PartInstance, expand
from cutnest.loader import load_project
from cutnest.pack.colgen import ColgenStrategy
from cutnest.pack.cut_tree import build_cut_tree
from cutnest.pack.cuts import CutsStrategy
from cutnest.pack.pricer import price
from cutnest.pack.types import PartType, bucket_types

FIXTURES = Path(__file__).resolve().parent / "fixtures"
TINY = FIXTURES / "tiny_orsat.toml"
FULL_SAMPLE = FIXTURES / "full_sample.toml"


def _budget(options, seconds: float):
    return options.model_copy(update={"deep_budget": seconds})


def _overlaps(a, b) -> bool:
    if a.x + a.length <= b.x + 1e-6 or b.x + b.length <= a.x + 1e-6:
        return False
    return not (a.y + a.width <= b.y + 1e-6 or b.y + b.width <= a.y + 1e-6)


def _assert_valid(solution) -> None:
    for sheet in solution.sheets:
        for p in sheet.placements:
            assert p.x >= -1e-6 and p.y >= -1e-6
            assert p.x + p.length <= sheet.length + 1e-6
            assert p.y + p.width <= sheet.width + 1e-6
        for a, b in combinations(sheet.placements, 2):
            assert not _overlaps(a, b), f"overlap on {sheet.stock_id}#{sheet.index}"
        build_cut_tree(sheet)  # raises NonGuillotinableError if not guillotine


# ---------------------------------------------------------------------------
# types.bucket_types
# ---------------------------------------------------------------------------


def _inst(name: str, length: float, width: float, grain=None) -> PartInstance:
    return PartInstance(
        assembly_id="a",
        assembly_index=0,
        target_index=0,
        part_id=None,
        part_name=name,
        material="s",
        length=length,
        width=width,
        grain=grain,
    )


def test_bucket_types_groups_by_shape_with_demand() -> None:
    instances = [
        _inst("a", 600, 400),
        _inst("b", 600, 400),  # same shape as a
        _inst("c", 600, 400, grain="length"),  # different grain -> distinct
        _inst("d", 300, 200),
    ]
    types, by_index = bucket_types(instances)
    assert len(types) == 3
    demand = {(t.length, t.width, t.grain): t.demand for t in types}
    assert demand[(600, 400, None)] == 2
    assert demand[(600, 400, "length")] == 1
    assert demand[(300, 200, None)] == 1
    # Back-map covers every instance exactly once.
    assert sum(len(v) for v in by_index.values()) == len(instances)


# ---------------------------------------------------------------------------
# pricer.price
# ---------------------------------------------------------------------------


def test_pricer_packs_parts_with_unit_duals() -> None:
    types = [PartType(0, 600, 400, None, 10), PartType(1, 600, 300, None, 10)]
    value, pattern = price(
        types,
        [1.0, 1.0],
        usable_l=2440,
        usable_w=1220,
        kerf=4,
        allow_rotation=True,
        respect_grain=False,
        stock_grain=None,
    )
    # Value == number of parts packed; pattern must agree.
    assert value == sum(pattern.counts().values())
    assert value >= 8  # a 2440x1220 sheet holds many 600x300/600x400 parts


def test_pricer_empty_on_zero_duals() -> None:
    types = [PartType(0, 600, 400, None, 10)]
    value, pattern = price(
        types,
        [0.0],
        usable_l=2440,
        usable_w=1220,
        kerf=4,
        allow_rotation=True,
        respect_grain=False,
        stock_grain=None,
    )
    assert value == 0.0
    assert pattern.strips == ()


def test_pricer_grain_lock_forces_orientation() -> None:
    # Stock grain defaults to "length"; a part with grain="width" must be
    # rotated. A 2000x300 part on a 2400x1300 sheet: upright it's 2000 along
    # x; rotated it's 300 along x, 2000 along y. With respect_grain it must
    # rotate, so the strip height is 2000 (only one fits the 1300 width? no
    # -- rotated along_y = 2000 > 1300, so it can't fit rotated). Use a
    # sheet tall enough for the rotated orientation only.
    types = [PartType(0, 1000, 300, "width", 5)]
    # Sheet 1200 (l) x 1100 (w): upright needs 1000 along x (fits) and 300
    # along y; rotated needs 300 along x and 1000 along y (fits). respect_grain
    # forces rotated -> along_y = 1000.
    _, pattern = price(
        types,
        [1.0],
        usable_l=1200,
        usable_w=1100,
        kerf=2,
        allow_rotation=True,
        respect_grain=True,
        stock_grain="length",
    )
    assert pattern.strips, "grain-locked part should still place rotated"
    for strip in pattern.strips:
        for slot in strip.slots:
            assert slot.rotated is True
            assert slot.along_y == 1000  # forced rotation


# ---------------------------------------------------------------------------
# ColgenStrategy end to end
# ---------------------------------------------------------------------------


def test_colgen_budget_zero_returns_warm_start() -> None:
    project = load_project(FULL_SAMPLE)
    plan = expand(project)
    cuts = CutsStrategy().solve(plan, project.options)
    cg = ColgenStrategy().solve(plan, project.options)  # budget 0
    assert cg.strategy == "colgen"
    assert cg.sheets_used == cuts.sheets_used
    assert cg.parts_placed == cuts.parts_placed


def test_colgen_places_all_parts_with_valid_geometry() -> None:
    project = load_project(TINY)
    plan = expand(project)
    cg = ColgenStrategy().solve(plan, _budget(project.options, 5.0))
    assert cg.parts_placed == len(plan)
    assert cg.unplaced == ()
    _assert_valid(cg)


def test_colgen_not_worse_than_cuts_and_bound_is_sound() -> None:
    project = load_project(TINY)
    plan = expand(project)
    cuts = CutsStrategy().solve(plan, project.options)
    cg = ColgenStrategy().solve(plan, _budget(project.options, 5.0))
    # Warm-started from cuts, so it can only tie or beat it on sheets.
    assert cg.sheets_used <= cuts.sheets_used
    # The lower bound is a valid bound: never above the achieved sheet count.
    assert cg.lower_bound is not None
    assert cg.lower_bound <= cg.sheets_used


def test_colgen_proves_optimal_on_tiny() -> None:
    # The tiny project packs onto a single sheet; the LP bound is 1, so the
    # result is provably optimal (sheets_used == lower_bound).
    project = load_project(TINY)
    plan = expand(project)
    cg = ColgenStrategy().solve(plan, _budget(project.options, 5.0))
    assert cg.sheets_used == cg.lower_bound


def test_colgen_never_places_fewer_than_cuts_when_inventory_binds() -> None:
    # 12 parts of 300x300 on a single 1000x1000 stock (9 fit per sheet) with
    # quantity=1: colgen's min-sheet recovery wants 2 balanced sheets, but only
    # one is available. After capping it must still place as many parts as the
    # greedy cuts warm-start (9), never the thinner balanced sheet (6).
    # (Regression guard for the quantity-cap-below-warm-start defect.)
    from cutnest.expand import Plan
    from cutnest.model import Options, Stock

    stock = Stock(id="s", material="m", length=1000.0, width=1000.0, thickness=18.0, quantity=1)
    parts = tuple(_inst(f"p{i}", 300.0, 300.0) for i in range(12))
    plan = Plan(
        instances=parts,
        stocks={"s": stock},
        by_material={"m": parts},
        stocks_by_material={"m": [stock]},
    )
    options = Options(cut_method="guillotine")

    cuts = CutsStrategy().solve(plan, options)
    cg = ColgenStrategy().solve(plan, options.model_copy(update={"deep_budget": 3.0}))
    assert cg.sheets_used <= stock.quantity  # inventory respected
    assert cg.parts_placed >= cuts.parts_placed  # never worse than the warm-start


def test_colgen_solution_is_guillotine() -> None:
    project = load_project(TINY)
    plan = expand(project)
    cg = ColgenStrategy().solve(plan, _budget(project.options, 5.0))
    # build_cut_tree raises NonGuillotinableError on a non-guillotine layout;
    # reaching the end means every sheet decomposed cleanly.
    for sheet in cg.sheets:
        build_cut_tree(sheet)
