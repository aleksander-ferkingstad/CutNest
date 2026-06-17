"""Tests for the guillotine cut tree recovery algorithm."""

from __future__ import annotations

from itertools import combinations

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from cutnest.expand import PartInstance, Plan
from cutnest.model import Options, Stock
from cutnest.pack.base import Placement, Sheet
from cutnest.pack.cut_tree import (
    CutBranch,
    EmptyLeaf,
    PartLeaf,
    Region,
    build_cut_tree,
    count_cuts,
    count_operations,
    iter_leaves,
    largest_offcut,
    recoverable_offcuts,
    recoverable_offcuts_per_sheet,
    total_cut_length,
)
from cutnest.pack.cuts import CutsStrategy
from cutnest.pack.waste import WasteStrategy

_STOCK = Stock(
    id="t",
    material="plywood",
    length=1000.0,
    width=600.0,
    thickness=10.0,
    quantity=4,
)


def _inst(idx: int, length: float, width: float) -> PartInstance:
    return PartInstance(
        assembly_id="t",
        assembly_index=0,
        target_index=idx,
        part_id=idx,
        part_name=f"p{idx}",
        material=_STOCK.material,
        length=length,
        width=width,
    )


def _placement(idx: int, x: float, y: float, length: float, width: float) -> Placement:
    return Placement(
        instance=_inst(idx, length, width),
        x=x,
        y=y,
        length=length,
        width=width,
        rotated=False,
    )


def _make_sheet(placements: list[Placement], length: float = 1000.0, width: float = 600.0) -> Sheet:
    return Sheet(
        stock_id=_STOCK.id,
        index=0,
        length=length,
        width=width,
        placements=tuple(placements),
    )


# ---------------------------------------------------------------------------
# Trivial structural cases
# ---------------------------------------------------------------------------


def test_empty_sheet_is_single_empty_leaf() -> None:
    sheet = _make_sheet([])
    tree = build_cut_tree(sheet)
    assert isinstance(tree, EmptyLeaf)
    assert tree.region == Region(0.0, 0.0, 1000.0, 600.0)


def test_single_part_exactly_filling_sheet_is_a_leaf() -> None:
    p = _placement(0, x=0.0, y=0.0, length=1000.0, width=600.0)
    tree = build_cut_tree(_make_sheet([p]))
    assert isinstance(tree, PartLeaf)
    assert tree.placement is p


def test_single_part_in_corner_peels_two_empty_margins() -> None:
    # Part at (0,0) of size 400x300 on a 1000x600 sheet → two cuts:
    # one vertical at x=400 (right empty), one horizontal at y=300
    # inside the left strip (bottom empty), leaving the part as a leaf.
    p = _placement(0, x=0.0, y=0.0, length=400.0, width=300.0)
    tree = build_cut_tree(_make_sheet([p]))

    # Outer cut: vertical at x=400.
    assert isinstance(tree, CutBranch)
    assert tree.axis == "x"
    assert tree.position == 400.0
    assert isinstance(tree.second, EmptyLeaf)
    assert tree.second.region == Region(400.0, 0.0, 600.0, 600.0)

    # Inner cut: horizontal at y=300 within the left strip.
    inner = tree.first
    assert isinstance(inner, CutBranch)
    assert inner.axis == "y"
    assert inner.position == 300.0
    assert isinstance(inner.first, PartLeaf)
    assert isinstance(inner.second, EmptyLeaf)
    assert inner.second.region == Region(0.0, 300.0, 400.0, 300.0)


# ---------------------------------------------------------------------------
# Separating cuts between multiple parts
# ---------------------------------------------------------------------------


def test_two_parts_side_by_side_split_vertically() -> None:
    # Two 300x600 parts touching, no kerf → cut at x=300.
    parts = [
        _placement(0, x=0.0, y=0.0, length=300.0, width=600.0),
        _placement(1, x=300.0, y=0.0, length=700.0, width=600.0),
    ]
    tree = build_cut_tree(_make_sheet(parts))
    assert isinstance(tree, CutBranch)
    assert tree.axis == "x"
    assert tree.position == 300.0
    assert isinstance(tree.first, PartLeaf)
    assert isinstance(tree.second, PartLeaf)


def test_two_parts_with_kerf_gap_still_separable() -> None:
    # Same two parts but a 10mm kerf gap → cut at x=300 leaves a 10mm
    # empty sliver attached to the right region.
    parts = [
        _placement(0, x=0.0, y=0.0, length=300.0, width=600.0),
        _placement(1, x=310.0, y=0.0, length=690.0, width=600.0),
    ]
    tree = build_cut_tree(_make_sheet(parts))
    assert isinstance(tree, CutBranch)
    assert tree.axis == "x"
    assert tree.position == 300.0
    assert isinstance(tree.first, PartLeaf)
    # Right side: empty 10mm sliver then a leaf for the second part.
    right = tree.second
    assert isinstance(right, CutBranch)
    assert right.axis == "x"
    assert right.position == 10.0
    assert isinstance(right.first, EmptyLeaf)
    assert isinstance(right.second, PartLeaf)


def test_two_parts_stacked_split_horizontally() -> None:
    parts = [
        _placement(0, x=0.0, y=0.0, length=1000.0, width=200.0),
        _placement(1, x=0.0, y=200.0, length=1000.0, width=400.0),
    ]
    tree = build_cut_tree(_make_sheet(parts))
    assert isinstance(tree, CutBranch)
    assert tree.axis == "y"
    assert tree.position == 200.0


def test_four_parts_in_2x2_grid_produce_three_cuts() -> None:
    # Four 500x300 parts tile a 1000x600 sheet exactly. Recovery picks
    # the first vertical cut at x=500, then a horizontal cut on each
    # side. Three cut nodes, four part leaves.
    parts = [
        _placement(0, x=0.0, y=0.0, length=500.0, width=300.0),
        _placement(1, x=500.0, y=0.0, length=500.0, width=300.0),
        _placement(2, x=0.0, y=300.0, length=500.0, width=300.0),
        _placement(3, x=500.0, y=300.0, length=500.0, width=300.0),
    ]
    tree = build_cut_tree(_make_sheet(parts))
    leaves = list(iter_leaves(tree))
    assert sum(1 for leaf in leaves if isinstance(leaf, PartLeaf)) == 4
    assert sum(1 for leaf in leaves if isinstance(leaf, EmptyLeaf)) == 0


def test_shelf_under_three_columns_stays_one_offcut_when_fourth_column_extends_lower() -> None:
    # Canonical "L-shaped row" layout: three short parts in cols 1-3
    # sharing a flush bottom edge, and a taller part in col 4. The
    # full-region bottom margin is small (only the strip under col 4's
    # part) so the margin-peeling pass can't surface the shared band
    # by itself. The "first valid separating cut" recovery used to
    # split at x=300 (peel col 1 alone), producing per-column bottom
    # offcuts of 300 x 400 each; the smarter recovery cuts at x=900
    # first, isolating the L's tail and leaving cols 1-3 with one
    # whole 900 x 400 mm shared bottom strip.
    parts = [
        _placement(0, x=0.0, y=0.0, length=300.0, width=200.0),
        _placement(1, x=300.0, y=0.0, length=300.0, width=200.0),
        _placement(2, x=600.0, y=0.0, length=300.0, width=200.0),
        _placement(3, x=900.0, y=0.0, length=100.0, width=600.0),
    ]
    sheet = _make_sheet(parts, length=1000.0, width=600.0)
    tree = build_cut_tree(sheet)
    biggest = largest_offcut(tree)
    assert biggest is not None
    assert (biggest.length, biggest.width) == (900.0, 400.0)


# ---------------------------------------------------------------------------
# Invariants on realistic packer output
# ---------------------------------------------------------------------------


def _stock_for(quantity: int = 10, kerf_friendly: bool = True) -> Stock:
    return Stock(
        id="t",
        material="plywood",
        length=2440.0 if kerf_friendly else 1000.0,
        width=1220.0 if kerf_friendly else 600.0,
        thickness=18.0,
        quantity=quantity,
    )


def _all_placements_appear_once(sheet: Sheet, tree: object) -> None:
    placements_in_tree = [
        leaf.placement
        for leaf in iter_leaves(tree)  # type: ignore[arg-type]
        if isinstance(leaf, PartLeaf)
    ]
    # Compare by id so we don't lean on Placement equality.
    assert {id(p) for p in placements_in_tree} == {id(p) for p in sheet.placements}
    assert len(placements_in_tree) == len(sheet.placements)


def _leaves_partition_the_sheet(sheet: Sheet, tree: object) -> None:
    leaves = list(iter_leaves(tree))  # type: ignore[arg-type]
    total = sum(leaf.region.area for leaf in leaves)  # type: ignore[union-attr]
    assert abs(total - sheet.length * sheet.width) < 1e-3
    # No two leaf regions overlap (allowing tiny floating-point fuzz).
    regions = [leaf.region for leaf in leaves]  # type: ignore[union-attr]
    for a, b in combinations(regions, 2):
        if a.x + a.length <= b.x + 1e-6 or b.x + b.length <= a.x + 1e-6:
            continue
        if a.y + a.width <= b.y + 1e-6 or b.y + b.width <= a.y + 1e-6:
            continue
        raise AssertionError(f"overlapping leaf regions: {a} vs {b}")


def _build_plan_with(instances: tuple[PartInstance, ...], stock: Stock) -> Plan:
    return Plan(
        instances=instances,
        stocks={stock.id: stock},
        by_material={stock.material: instances},
        stocks_by_material={stock.material: [stock]},
    )


@given(
    parts=st.lists(
        st.tuples(
            st.floats(min_value=50.0, max_value=400.0, allow_nan=False, allow_infinity=False),
            st.floats(min_value=50.0, max_value=400.0, allow_nan=False, allow_infinity=False),
        ),
        min_size=1,
        max_size=8,
    ),
    kerf=st.sampled_from([0.0, 3.0]),
)
@settings(max_examples=30, suppress_health_check=[HealthCheck.too_slow])
def test_cut_tree_recovers_from_cuts_strategy(
    parts: list[tuple[float, float]], kerf: float
) -> None:
    stock = _stock_for(quantity=4)
    instances = tuple(_inst(i, length, width) for i, (length, width) in enumerate(parts))
    plan = _build_plan_with(instances, stock)
    options = Options(allow_rotation=True, kerf=kerf)
    solution = CutsStrategy().solve(plan, options)
    for sheet in solution.sheets:
        tree = build_cut_tree(sheet)
        _all_placements_appear_once(sheet, tree)
        _leaves_partition_the_sheet(sheet, tree)


@given(
    parts=st.lists(
        st.tuples(
            st.floats(min_value=50.0, max_value=400.0, allow_nan=False, allow_infinity=False),
            st.floats(min_value=50.0, max_value=400.0, allow_nan=False, allow_infinity=False),
        ),
        min_size=1,
        max_size=8,
    ),
    kerf=st.sampled_from([0.0, 3.0]),
)
@settings(max_examples=30, suppress_health_check=[HealthCheck.too_slow])
def test_cut_tree_recovers_from_waste_strategy(
    parts: list[tuple[float, float]], kerf: float
) -> None:
    stock = _stock_for(quantity=4)
    instances = tuple(_inst(i, length, width) for i, (length, width) in enumerate(parts))
    plan = _build_plan_with(instances, stock)
    options = Options(allow_rotation=True, kerf=kerf)
    solution = WasteStrategy().solve(plan, options)
    for sheet in solution.sheets:
        tree = build_cut_tree(sheet)
        _all_placements_appear_once(sheet, tree)
        _leaves_partition_the_sheet(sheet, tree)


# ---------------------------------------------------------------------------
# largest_offcut
# ---------------------------------------------------------------------------


def test_largest_offcut_is_none_for_perfectly_packed_sheet() -> None:
    # Single part exactly fills the sheet; no empty leaves anywhere.
    sheet = _make_sheet([_placement(0, 0.0, 0.0, 1000.0, 600.0)])
    assert largest_offcut(build_cut_tree(sheet)) is None


def test_largest_offcut_is_none_for_empty_sheet_is_the_sheet_itself() -> None:
    # An empty sheet's whole usable area is one big offcut.
    sheet = _make_sheet([])
    region = largest_offcut(build_cut_tree(sheet))
    assert region == Region(0.0, 0.0, 1000.0, 600.0)


def test_largest_offcut_picks_the_biggest_empty_region() -> None:
    # One small part top-left leaves an L-shaped waste. The cut tree
    # splits that L into two rectangles; the larger one should win.
    sheet = _make_sheet(
        [_placement(0, 0.0, 0.0, 200.0, 100.0)],
        length=1000.0,
        width=600.0,
    )
    region = largest_offcut(build_cut_tree(sheet))
    assert region is not None
    # Algorithm peels the bigger margin first: bottom strip is
    # 1000 x 500 = 500_000 mm², beats the eventual right strip
    # 800 x 100 = 80_000 mm². Picking the larger margin first keeps
    # the largest offcut as one whole rectangle.
    assert region.area == 1000.0 * 500.0
    assert (region.length, region.width) == (1000.0, 500.0)


def test_largest_offcut_ignores_part_leaves() -> None:
    # Two parts side-by-side with a kerf-sized gap. The largest offcut
    # must be the right-hand empty region, not any part region.
    sheet = _make_sheet(
        [
            _placement(0, 0.0, 0.0, 300.0, 600.0),
            _placement(1, 303.0, 0.0, 300.0, 600.0),
        ],
        length=1000.0,
        width=600.0,
    )
    region = largest_offcut(build_cut_tree(sheet))
    assert region is not None
    # Right empty strip = 1000 - 603 = 397 mm wide, 600 tall.
    assert region.length == 397.0
    assert region.width == 600.0


# ---------------------------------------------------------------------------
# count_cuts
# ---------------------------------------------------------------------------


def test_count_cuts_zero_for_perfectly_packed_sheet() -> None:
    # A single part exactly filling the sheet is a single PartLeaf; no
    # CutBranch nodes, no saw passes.
    sheet = _make_sheet([_placement(0, 0.0, 0.0, 1000.0, 600.0)])
    assert count_cuts(build_cut_tree(sheet)) == 0


def test_count_cuts_zero_for_empty_sheet() -> None:
    # Empty sheet collapses to a single EmptyLeaf; nothing to cut.
    sheet = _make_sheet([])
    assert count_cuts(build_cut_tree(sheet)) == 0


def test_count_cuts_counts_margin_peels_on_single_part() -> None:
    # One small part in the top-left corner needs two margin peels
    # (right strip, bottom strip) to isolate it from the offcut.
    sheet = _make_sheet([_placement(0, 0.0, 0.0, 200.0, 100.0)])
    assert count_cuts(build_cut_tree(sheet)) == 2


def test_count_cuts_three_for_2x2_grid() -> None:
    # 2x2 perfect tiling: one separating cut + one inside each half = 3.
    parts = [
        _placement(0, x=0.0, y=0.0, length=500.0, width=300.0),
        _placement(1, x=500.0, y=0.0, length=500.0, width=300.0),
        _placement(2, x=0.0, y=300.0, length=500.0, width=300.0),
        _placement(3, x=500.0, y=300.0, length=500.0, width=300.0),
    ]
    assert count_cuts(build_cut_tree(_make_sheet(parts))) == 3


def test_shared_bottom_margin_is_one_cut_not_per_column() -> None:
    # Three parts in a top row with a shared empty band underneath.
    # The naive "split between parts first" approach would chop that
    # bottom band into three per-column strips (3 extra cuts and 3
    # smaller offcuts); we want one full-region bottom peel that keeps
    # the band whole.
    parts = [
        _placement(0, x=0.0, y=0.0, length=300.0, width=200.0),
        _placement(1, x=300.0, y=0.0, length=300.0, width=200.0),
        _placement(2, x=600.0, y=0.0, length=300.0, width=200.0),
    ]
    sheet = _make_sheet(parts, length=900.0, width=600.0)
    tree = build_cut_tree(sheet)

    # Bottom band is 900 x 400 = 360_000 mm², which beats any
    # per-column slice (300 x 400 = 120_000 each).
    biggest = largest_offcut(tree)
    assert biggest is not None
    assert (biggest.length, biggest.width) == (900.0, 400.0)

    # 1 bottom-margin peel + 2 separating cuts on the top strip = 3.
    # (No kerf gaps here, parts are flush.)
    assert count_cuts(tree) == 3


def test_largest_margin_peeled_first_when_multiple_margins_compete() -> None:
    # Three parts in a top-left corner: bottom margin is 800 mm and
    # right margin is 100 mm. Bottom is larger so it must be peeled
    # first; if we peeled right first the bottom strip would only span
    # 800 mm (not the full 900 mm sheet length).
    parts = [
        _placement(0, x=0.0, y=0.0, length=400.0, width=200.0),
        _placement(1, x=400.0, y=0.0, length=400.0, width=200.0),
    ]
    sheet = _make_sheet(parts, length=900.0, width=1000.0)
    biggest = largest_offcut(build_cut_tree(sheet))
    assert biggest is not None
    # Full-width bottom strip: 900 x 800 = 720_000 mm². Picking right
    # first would have given 100 x 1000 = 100_000 as the largest right
    # leaf, then 800 x 800 = 640_000 as the bottom — strictly worse.
    assert (biggest.length, biggest.width) == (900.0, 800.0)


def test_count_cuts_kerf_discounts_inter_part_sliver_peels() -> None:
    # Three parts in a row with a 2.2 mm kerf gap between them. The
    # tree separates them with two cuts at the part boundaries and
    # peels a 2.2-mm-wide empty sliver in front of each trailing part.
    # Without kerf-discount the count is inflated; passing the kerf
    # collapses those phantom peels.
    parts = [
        _placement(0, x=0.0, y=0.0, length=200.0, width=600.0),
        _placement(1, x=202.2, y=0.0, length=200.0, width=600.0),
        _placement(2, x=404.4, y=0.0, length=200.0, width=600.0),
    ]
    sheet = _make_sheet(parts, length=604.4, width=600.0)
    tree = build_cut_tree(sheet)

    # Raw tree count: 2 separating cuts + 2 kerf-peel sliver branches.
    assert count_cuts(tree) == 4
    # Kerf-discounted count: just the 2 real separating cuts.
    assert count_cuts(tree, kerf=2.2) == 2


def test_count_cuts_kerf_discount_keeps_genuine_offcut_peels() -> None:
    # A single part with a generous right margin: that peel produces a
    # wide empty leaf and must NOT be discounted as a kerf sliver no
    # matter how the kerf is set.
    sheet = _make_sheet([_placement(0, 0.0, 0.0, 200.0, 600.0)], length=1000.0, width=600.0)
    tree = build_cut_tree(sheet)
    # One real peel (the 800 x 600 right strip).
    assert count_cuts(tree) == 1
    assert count_cuts(tree, kerf=2.2) == 1


def test_count_cuts_kerf_default_matches_raw_node_count() -> None:
    # Backward-compatibility: callers that don't pass kerf still get
    # the raw `CutBranch` count.
    parts = [
        _placement(0, x=0.0, y=0.0, length=400.0, width=200.0),
        _placement(1, x=402.2, y=0.0, length=400.0, width=200.0),
    ]
    sheet = _make_sheet(parts, length=802.2, width=200.0)
    tree = build_cut_tree(sheet)
    # 1 separating cut + 1 kerf-peel = 2 raw branches.
    assert count_cuts(tree) == 2
    assert count_cuts(tree, kerf=2.2) == 1


def test_count_cuts_keeps_thin_edge_offcut_against_sheet_boundary() -> None:
    # A 97x50 part on a 100x50 sheet leaves a 3 mm waste strip at the RIGHT
    # *sheet edge*. Even when kerf >= 3 that strip must still be ripped off --
    # there is no neighbour whose separating cut already removed it -- so it
    # counts as a real cut. (Regression: the kerf discount used to swallow any
    # <= kerf empty peel, including genuine boundary offcuts, reporting 0.)
    sheet = _make_sheet([_placement(0, 0.0, 0.0, 97.0, 50.0)], length=100.0, width=50.0)
    tree = build_cut_tree(sheet)
    assert count_cuts(tree) == 1
    assert count_cuts(tree, kerf=3.0) == 1


# ---------------------------------------------------------------------------
# total_cut_length
# ---------------------------------------------------------------------------


def test_total_cut_length_zero_for_perfectly_packed_sheet() -> None:
    # Single part exactly fills the sheet -> single PartLeaf, no
    # CutBranch, no saw travel.
    sheet = _make_sheet([_placement(0, 0.0, 0.0, 1000.0, 600.0)])
    assert total_cut_length(build_cut_tree(sheet)) == 0.0


def test_total_cut_length_zero_for_empty_sheet() -> None:
    # Empty sheet collapses to a single EmptyLeaf; nothing to cut.
    assert total_cut_length(build_cut_tree(_make_sheet([]))) == 0.0


def test_total_cut_length_single_part_in_corner_sums_both_margin_peels() -> None:
    # 200x100 part top-left of a 1000x600 sheet. The recovery peels
    # the LARGEST margin first: bottom strip (1000x500 = 500_000) beats
    # the right strip (800x600 = 480_000), so:
    # Outer cut: horizontal at y=100 -> length = parent.length = 1000.
    # Inner cut (within the top 1000x100 strip): vertical at x=200
    # -> length = parent.width = 100.
    # Total: 1000 + 100 = 1100.
    sheet = _make_sheet([_placement(0, 0.0, 0.0, 200.0, 100.0)])
    assert total_cut_length(build_cut_tree(sheet)) == 1100.0


def test_total_cut_length_kerf_discounts_inter_part_sliver_peels() -> None:
    # Three parts with 2.2 mm kerf gaps -> 2 separating cuts plus
    # 2 kerf-peel sliver branches. Without discount, all four count;
    # with discount, only the two real separating cuts.
    parts = [
        _placement(0, x=0.0, y=0.0, length=200.0, width=600.0),
        _placement(1, x=202.2, y=0.0, length=200.0, width=600.0),
        _placement(2, x=404.4, y=0.0, length=200.0, width=600.0),
    ]
    sheet = _make_sheet(parts, length=604.4, width=600.0)
    tree = build_cut_tree(sheet)

    # All four branches share axis "x" so each contributes the parent
    # region's width (600). Raw total: 4 * 600 = 2400.
    assert total_cut_length(tree) == 2400.0
    # Kerf-discounted total: only the two real separating cuts count.
    assert total_cut_length(tree, kerf=2.2) == 1200.0


def test_total_cut_length_genuine_offcut_peel_kept_under_kerf_discount() -> None:
    # A wide right-margin peel must NOT be discounted -- it's a real
    # saw pass regardless of kerf setting.
    sheet = _make_sheet([_placement(0, 0.0, 0.0, 200.0, 600.0)], length=1000.0, width=600.0)
    tree = build_cut_tree(sheet)
    # One vertical cut at x=200, length = parent.width = 600.
    assert total_cut_length(tree) == 600.0
    assert total_cut_length(tree, kerf=2.2) == 600.0


# ---------------------------------------------------------------------------
# count_operations
# ---------------------------------------------------------------------------


def test_count_operations_zero_for_perfectly_packed_sheet() -> None:
    # Single part exactly fills the sheet -> no CutBranch -> no setups.
    sheet = _make_sheet([_placement(0, 0.0, 0.0, 1000.0, 600.0)])
    assert count_operations(build_cut_tree(sheet)) == 0


def test_count_operations_zero_for_empty_sheet() -> None:
    # Empty sheet collapses to a single EmptyLeaf; nothing to set up.
    assert count_operations(build_cut_tree(_make_sheet([]))) == 0


def test_count_operations_one_for_single_axis_chain() -> None:
    # Three parts in a row, all separated by vertical (x-axis) cuts.
    # Whole tree shares one axis -> one fence setup, one operation.
    parts = [
        _placement(0, x=0.0, y=0.0, length=200.0, width=600.0),
        _placement(1, x=200.0, y=0.0, length=200.0, width=600.0),
        _placement(2, x=400.0, y=0.0, length=200.0, width=600.0),
    ]
    sheet = _make_sheet(parts, length=600.0, width=600.0)
    tree = build_cut_tree(sheet)
    assert count_operations(tree) == 1


def test_count_operations_shelf_layout_is_one_plus_strips_with_multiple_parts() -> None:
    # Strict two-stage shelf layout: one y-cut splits the sheet into two
    # strips. The top strip has two parts (one within-strip x-cut); the
    # bottom strip has one part (no within-strip cuts).
    #
    # Operations:
    #   - root y-cut (1 op)
    #   - top strip's first x-cut flips axis (1 op)
    #   - bottom strip has no further cuts
    # Total: 2.
    parts = [
        _placement(0, x=0.0, y=0.0, length=300.0, width=200.0),  # top-left
        _placement(1, x=300.0, y=0.0, length=300.0, width=200.0),  # top-right
        _placement(2, x=0.0, y=200.0, length=600.0, width=400.0),  # bottom full-width
    ]
    sheet = _make_sheet(parts, length=600.0, width=600.0)
    tree = build_cut_tree(sheet)
    assert count_operations(tree) == 2


def test_count_operations_deep_layout_counts_every_axis_flip() -> None:
    # Two parts stacked top + one full-width to the right.
    # Layout:
    #   +----------+----------+
    #   |  p0      |          |
    #   +----------+   p2     |
    #   |  p1      |          |
    #   +----------+----------+
    # Recovery: first cut splits left/right (vertical, x-axis).
    # Left subregion has a horizontal split (y-axis) between p0 and p1.
    # Right subregion is a single part leaf.
    # Operations:
    #   - root x-cut: 1 op
    #   - inside left, y-cut flips axis: 1 op
    # Total: 2.
    parts = [
        _placement(0, x=0.0, y=0.0, length=300.0, width=300.0),
        _placement(1, x=0.0, y=300.0, length=300.0, width=300.0),
        _placement(2, x=300.0, y=0.0, length=300.0, width=600.0),
    ]
    sheet = _make_sheet(parts, length=600.0, width=600.0)
    tree = build_cut_tree(sheet)
    assert count_operations(tree) == 2


def test_count_operations_kerf_discounts_sliver_peel_branches() -> None:
    # Same fixture as the count_cuts kerf-discount test: three parts in
    # a row with kerf gaps. The kerf-peel branches share the same axis
    # as their parent separating cut so they don't introduce flips in
    # the first place -- but the discount still has to skip them so we
    # don't return a different parent_axis to their surviving children.
    parts = [
        _placement(0, x=0.0, y=0.0, length=200.0, width=600.0),
        _placement(1, x=202.2, y=0.0, length=200.0, width=600.0),
        _placement(2, x=404.4, y=0.0, length=200.0, width=600.0),
    ]
    sheet = _make_sheet(parts, length=604.4, width=600.0)
    tree = build_cut_tree(sheet)
    # All x-axis cuts: one operation regardless of kerf discount.
    assert count_operations(tree) == 1
    assert count_operations(tree, kerf=2.2) == 1


# ---------------------------------------------------------------------------
# Region.aspect_ratio and largest_offcut min_side filter
# ---------------------------------------------------------------------------


def test_aspect_ratio_is_one_for_a_square() -> None:
    assert Region(0.0, 0.0, 500.0, 500.0).aspect_ratio == 1.0


def test_aspect_ratio_is_long_over_short_regardless_of_orientation() -> None:
    # Both a wide and a tall rectangle of the same shape should report
    # the same aspect ratio.
    assert Region(0.0, 0.0, 1000.0, 100.0).aspect_ratio == 10.0
    assert Region(0.0, 0.0, 100.0, 1000.0).aspect_ratio == 10.0


def test_largest_offcut_min_side_filters_out_thin_slivers() -> None:
    # Two parts side-by-side leave a 397x600 right strip and (if any) a
    # kerf-sized empty leaf between them. With min_side=5 the kerf
    # sliver vanishes; the 397x600 strip survives. With min_side=400
    # the 397-wide strip also vanishes and the result is None.
    sheet = _make_sheet(
        [
            _placement(0, 0.0, 0.0, 300.0, 600.0),
            _placement(1, 303.0, 0.0, 300.0, 600.0),
        ],
        length=1000.0,
        width=600.0,
    )
    tree = build_cut_tree(sheet)
    assert largest_offcut(tree, min_side=5.0) == Region(603.0, 0.0, 397.0, 600.0)
    assert largest_offcut(tree, min_side=400.0) is None


def test_largest_offcut_min_side_default_keeps_old_behaviour() -> None:
    # Same sheet as the kerf-gap test, no min_side argument: still
    # picks the 397x600 right strip (slivers are never the largest).
    sheet = _make_sheet(
        [
            _placement(0, 0.0, 0.0, 300.0, 600.0),
            _placement(1, 303.0, 0.0, 300.0, 600.0),
        ],
        length=1000.0,
        width=600.0,
    )
    assert largest_offcut(build_cut_tree(sheet)) == Region(603.0, 0.0, 397.0, 600.0)


# ---------------------------------------------------------------------------
# recoverable_offcuts / recoverable_offcuts_per_sheet
# ---------------------------------------------------------------------------


def test_recoverable_offcuts_returns_every_empty_leaf_at_zero_threshold() -> None:
    # Two parts with a 3 mm kerf gap leave a 3x600 sliver and a
    # 397x600 right strip. At min_side=0 both come back.
    sheet = _make_sheet(
        [
            _placement(0, 0.0, 0.0, 300.0, 600.0),
            _placement(1, 303.0, 0.0, 300.0, 600.0),
        ],
        length=1000.0,
        width=600.0,
    )
    regions = recoverable_offcuts(build_cut_tree(sheet))
    assert len(regions) == 2
    areas = sorted(r.area for r in regions)
    assert areas == [3.0 * 600.0, 397.0 * 600.0]


def test_recoverable_offcuts_threshold_drops_slivers_but_keeps_real_pieces() -> None:
    # Same sheet: a min_side high enough to filter the 3 mm sliver but
    # below the right-strip's short side keeps exactly one piece.
    sheet = _make_sheet(
        [
            _placement(0, 0.0, 0.0, 300.0, 600.0),
            _placement(1, 303.0, 0.0, 300.0, 600.0),
        ],
        length=1000.0,
        width=600.0,
    )
    regions = recoverable_offcuts(build_cut_tree(sheet), min_side=50.0)
    assert len(regions) == 1
    assert regions[0] == Region(603.0, 0.0, 397.0, 600.0)

    # Above the right-strip's short side: nothing recoverable.
    assert recoverable_offcuts(build_cut_tree(sheet), min_side=500.0) == []


def test_recoverable_offcuts_is_empty_for_perfectly_packed_sheet() -> None:
    sheet = _make_sheet([_placement(0, 0.0, 0.0, 1000.0, 600.0)])
    assert recoverable_offcuts(build_cut_tree(sheet)) == []


def test_recoverable_offcuts_per_sheet_preserves_order_and_sheet_handles() -> None:
    # Two sheets with different layouts; the helper must return one
    # (sheet, regions) pair per input sheet in the same order, so
    # callers can format per-sheet reports without zipping by index.
    sheet_a = _make_sheet([_placement(0, 0.0, 0.0, 300.0, 600.0)])
    sheet_b = _make_sheet([_placement(0, 0.0, 0.0, 1000.0, 600.0)])  # full

    out = recoverable_offcuts_per_sheet([sheet_a, sheet_b], min_side=50.0)
    assert [s for s, _ in out] == [sheet_a, sheet_b]
    # sheet_a has one big right strip; sheet_b is full.
    assert len(out[0][1]) == 1
    assert out[1][1] == []


def test_largest_offcut_max_side_drops_oversize_pieces() -> None:
    # 1000x600 sheet, two 300x600 parts with a 3 mm kerf gap. Leftovers:
    # a 3x600 sliver (short=3) and a 397x600 right strip (short=397).
    # max_side=200 caps out the right strip as "too big to count as
    # scrap", leaving the sliver as the only qualifying piece -- so it
    # becomes the trivial "largest" by virtue of being the only one.
    sheet = _make_sheet(
        [
            _placement(0, 0.0, 0.0, 300.0, 600.0),
            _placement(1, 303.0, 0.0, 300.0, 600.0),
        ],
        length=1000.0,
        width=600.0,
    )
    out = largest_offcut(build_cut_tree(sheet), max_side=200.0)
    assert out is not None
    assert min(out.length, out.width) == 3.0

    # max_side below the smallest short side: nothing qualifies at all.
    assert largest_offcut(build_cut_tree(sheet), max_side=1.0) is None


def test_recoverable_offcuts_range_filter_keeps_only_middle_band() -> None:
    # Same sheet; with min_side=50 the 3 mm sliver is filtered out and
    # with max_side=500 the 397-wide right strip survives. The range
    # [50, 500] therefore keeps exactly the right strip -- demonstrating
    # that both bounds are honoured simultaneously.
    sheet = _make_sheet(
        [
            _placement(0, 0.0, 0.0, 300.0, 600.0),
            _placement(1, 303.0, 0.0, 300.0, 600.0),
        ],
        length=1000.0,
        width=600.0,
    )
    regions = recoverable_offcuts(build_cut_tree(sheet), min_side=50.0, max_side=500.0)
    assert len(regions) == 1
    assert min(regions[0].length, regions[0].width) == 397.0

    # max_side below the right-strip's short side drops everything
    # above the sliver-filtering min_side.
    assert recoverable_offcuts(build_cut_tree(sheet), min_side=50.0, max_side=200.0) == []


def test_recoverable_offcuts_per_sheet_threads_max_side() -> None:
    # Sanity: the per-sheet wrapper must forward max_side, not silently
    # drop it. Use the same sheet; max_side=200 should leave the right
    # strip out of the per-sheet result.
    sheet = _make_sheet(
        [
            _placement(0, 0.0, 0.0, 300.0, 600.0),
            _placement(1, 303.0, 0.0, 300.0, 600.0),
        ],
        length=1000.0,
        width=600.0,
    )
    out = recoverable_offcuts_per_sheet([sheet], min_side=50.0, max_side=200.0)
    assert out[0][1] == []
