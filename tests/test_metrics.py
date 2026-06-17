"""Tests for the rank metrics in :mod:`cutnest.pack.metrics`.

These cover the three things the ranking keys care about:

1. ``part_fit_count`` -- including rotation + grain interactions.
2. ``largest_reusable_offcut_area`` -- biggest single recoverable piece.
3. ``yield_rank_key`` / ``ease_rank_key`` -- the tuple forms the
   orchestrator's sort uses.
"""

from __future__ import annotations

from typing import Any

from cutnest.expand import PartInstance
from cutnest.model import Project
from cutnest.pack.base import Placement, Sheet, Solution
from cutnest.pack.metrics import (
    ease_rank_key,
    largest_reusable_offcut_area,
    part_fit_count,
    reusable_value,
    total_cut_length_mm,
    total_cuts_count,
    total_operations_count,
    total_reusable_offcut_area,
    yield_rank_key,
)


def _project(
    parts: list[dict[str, Any]],
    *,
    stock_grain: str | None = None,
    stock_length: float = 1000.0,
    stock_width: float = 600.0,
    options: dict[str, Any] | None = None,
) -> Project:
    """Minimal one-stock / one-assembly / one-target Project."""
    stock_spec: dict[str, Any] = {
        "material": "s",
        "length": stock_length,
        "width": stock_width,
        "thickness": 18.0,
        "quantity": 5,
    }
    if stock_grain is not None:
        stock_spec["grain"] = stock_grain
    return Project.model_validate(
        {
            "project": {"name": "t", "units": "mm"},
            "stock": {"s": stock_spec},
            "assembly": {"a": {"stock": "s", "parts": parts}},
            "options": options or {},
        }
    )


def _placement(x: float, y: float, length: float, width: float) -> Placement:
    inst = PartInstance(
        assembly_id="a",
        assembly_index=0,
        target_index=0,
        part_id=0,
        part_name="x",
        material="s",
        length=length,
        width=width,
    )
    return Placement(instance=inst, x=x, y=y, length=length, width=width, rotated=False)


def _sheet(placements: list[Placement], *, length: float = 1000.0, width: float = 600.0) -> Sheet:
    return Sheet(
        stock_id="s",
        index=0,
        length=length,
        width=width,
        placements=tuple(placements),
    )


def _solution(*sheets: Sheet) -> Solution:
    return Solution(strategy="t", sheets=tuple(sheets), unplaced=())


# ---------------------------------------------------------------------------
# part_fit_count
# ---------------------------------------------------------------------------


def test_part_fit_count_zero_for_perfectly_packed_sheet() -> None:
    # No offcuts at all -> nothing for any template to fit into.
    project = _project(
        [{"name": "p", "length": 100.0, "width": 50.0, "quantity": 1}],
        options={"min_reusable_side": 50.0},
    )
    sheet = _sheet([_placement(0.0, 0.0, 1000.0, 600.0)])
    assert part_fit_count(_solution(sheet), project, project.options) == 0


def test_part_fit_count_one_template_fits_one_offcut_upright() -> None:
    # 1000x600 sheet, 300x600 part at the origin leaves a 700x600 offcut.
    # A 200x100 template trivially fits upright -> count = 1.
    project = _project(
        [{"name": "p", "length": 200.0, "width": 100.0, "quantity": 1}],
        options={"min_reusable_side": 50.0},
    )
    sheet = _sheet([_placement(0.0, 0.0, 300.0, 600.0)])
    assert part_fit_count(_solution(sheet), project, project.options) == 1


def test_part_fit_count_rotation_disabled_blocks_perpendicular_fit() -> None:
    # Template 500x400 only fits a 400x500 offcut when rotated. With
    # allow_rotation=False the metric must refuse the fit even though
    # the rectangle would tile rotated.
    project = _project(
        [{"name": "p", "length": 500.0, "width": 400.0, "quantity": 1}],
        stock_length=1000.0,
        stock_width=500.0,
        options={"min_reusable_side": 50.0, "allow_rotation": False},
    )
    # 600x500 part at origin on 1000x500 sheet -> 400x500 offcut.
    sheet = _sheet([_placement(0.0, 0.0, 600.0, 500.0)], length=1000.0, width=500.0)
    assert part_fit_count(_solution(sheet), project, project.options) == 0


def test_part_fit_count_rotation_enabled_picks_up_perpendicular_fit() -> None:
    # Same project + sheet as above, but allow_rotation=True -> the
    # template fits rotated and the count flips to 1.
    project = _project(
        [{"name": "p", "length": 500.0, "width": 400.0, "quantity": 1}],
        stock_length=1000.0,
        stock_width=500.0,
        options={"min_reusable_side": 50.0, "allow_rotation": True},
    )
    sheet = _sheet([_placement(0.0, 0.0, 600.0, 500.0)], length=1000.0, width=500.0)
    assert part_fit_count(_solution(sheet), project, project.options) == 1


def test_part_fit_count_respect_grain_locks_orientation() -> None:
    # Stock has grain="length" (default convention). Template carries
    # grain="width" -> respect_grain forces a rotated placement so the
    # template's grain ends up along the stock's length. The template
    # geometry only allows the rotated orientation in this offcut
    # anyway, so the count is 1.
    #
    # Pin a second template (200x100, grain="length") that fits upright
    # only -- with respect_grain=True its grain matches the stock so
    # rotation is forbidden; upright fit succeeds -> +1.
    #
    # Total: 2.
    project = _project(
        [
            {
                "name": "wide",
                "length": 500.0,
                "width": 400.0,
                "quantity": 1,
                "grain": "width",
            },
            {
                "name": "narrow",
                "length": 200.0,
                "width": 100.0,
                "quantity": 1,
                "grain": "length",
            },
        ],
        stock_grain="length",
        stock_length=1000.0,
        stock_width=500.0,
        options={
            "min_reusable_side": 50.0,
            "allow_rotation": True,
            "respect_grain": True,
        },
    )
    sheet = _sheet([_placement(0.0, 0.0, 600.0, 500.0)], length=1000.0, width=500.0)
    assert part_fit_count(_solution(sheet), project, project.options) == 2


def test_part_fit_count_grain_lock_overrides_allow_rotation() -> None:
    # Same as above but allow_rotation=False. A grain lock rotates the part
    # regardless of allow_rotation (base.lock_rotation / cuts._orientations
    # rotate unconditionally to honour grain), so the fit check must too: the
    # width-grained "wide" template still fits rotated (+1) and the
    # length-grained "narrow" fits upright (+1) -> 2. (Regression: the metric
    # used to return False for the rotated case when allow_rotation was off,
    # undercounting offcuts the packer would actually use.)
    project = _project(
        [
            {"name": "wide", "length": 500.0, "width": 400.0, "quantity": 1, "grain": "width"},
            {"name": "narrow", "length": 200.0, "width": 100.0, "quantity": 1, "grain": "length"},
        ],
        stock_grain="length",
        stock_length=1000.0,
        stock_width=500.0,
        options={"min_reusable_side": 50.0, "allow_rotation": False, "respect_grain": True},
    )
    sheet = _sheet([_placement(0.0, 0.0, 600.0, 500.0)], length=1000.0, width=500.0)
    assert part_fit_count(_solution(sheet), project, project.options) == 2


def test_part_fit_count_oversize_inflates_template() -> None:
    # Template nominally 690x100 fits a 700x600 offcut upright with
    # 10 mm slack on the length axis. Add oversize=10 per side
    # (total +20 on each axis) -> effective template 710x120, which
    # no longer fits (710 > 700, and rotated 120>600 still fits but
    # 710>600 fails the width too).
    project = _project(
        [
            {
                "name": "p",
                "length": 690.0,
                "width": 100.0,
                "quantity": 1,
                "oversize": 10.0,
            }
        ],
        options={"min_reusable_side": 50.0},
    )
    sheet = _sheet([_placement(0.0, 0.0, 300.0, 600.0)])
    assert part_fit_count(_solution(sheet), project, project.options) == 0


def test_part_fit_count_sums_across_sheets_and_dedupes_templates() -> None:
    # Two sheets each with a 700x600 offcut. Three Part entries but
    # two of them share (length, width, grain) -> only 2 unique
    # templates -> max possible count = 2 templates * 2 offcuts = 4.
    project = _project(
        [
            {"name": "a", "length": 200.0, "width": 100.0, "quantity": 1},
            {"name": "b", "length": 200.0, "width": 100.0, "quantity": 1},  # dup of "a"
            {"name": "c", "length": 300.0, "width": 200.0, "quantity": 1},
        ],
        options={"min_reusable_side": 50.0},
    )
    s1 = _sheet([_placement(0.0, 0.0, 300.0, 600.0)])
    s2 = _sheet([_placement(0.0, 0.0, 300.0, 600.0)])
    assert part_fit_count(_solution(s1, s2), project, project.options) == 4


# ---------------------------------------------------------------------------
# largest_reusable_offcut_area
# ---------------------------------------------------------------------------


def test_largest_reusable_offcut_area_returns_biggest_across_sheets() -> None:
    # Sheet A: 700x600 offcut -> area 420_000.
    # Sheet B: 400x600 offcut -> area 240_000.
    # Result must be the bigger one.
    project = _project(
        [{"name": "p", "length": 100.0, "width": 50.0, "quantity": 1}],
        options={"min_reusable_side": 50.0},
    )
    s1 = _sheet([_placement(0.0, 0.0, 300.0, 600.0)])
    s2 = _sheet([_placement(0.0, 0.0, 600.0, 600.0)])
    area = largest_reusable_offcut_area(_solution(s1, s2), project.options)
    assert area == 700.0 * 600.0


def test_largest_reusable_offcut_area_zero_for_perfectly_packed() -> None:
    project = _project(
        [{"name": "p", "length": 100.0, "width": 50.0, "quantity": 1}],
        options={"min_reusable_side": 50.0},
    )
    sheet = _sheet([_placement(0.0, 0.0, 1000.0, 600.0)])
    assert largest_reusable_offcut_area(_solution(sheet), project.options) == 0.0


# ---------------------------------------------------------------------------
# total_reusable_offcut_area
# ---------------------------------------------------------------------------


def test_total_reusable_offcut_area_sums_all_recoverable_pieces() -> None:
    # Two sheets, each leaving a single 700x600 recoverable offcut. Unlike
    # `largest_reusable_offcut_area` (which reports one piece), the total
    # sums both -> 2 * 420_000.
    project = _project(
        [{"name": "p", "length": 100.0, "width": 50.0, "quantity": 1}],
        options={"min_reusable_side": 50.0},
    )
    s1 = _sheet([_placement(0.0, 0.0, 300.0, 600.0)])
    s2 = _sheet([_placement(0.0, 0.0, 300.0, 600.0)])
    assert total_reusable_offcut_area(_solution(s1, s2), project.options) == 2 * 700.0 * 600.0


# ---------------------------------------------------------------------------
# reusable_value (reusability-weighted offcut score)
# ---------------------------------------------------------------------------


def test_reusable_value_zeros_a_floor_thin_strip_and_credits_a_square() -> None:
    # min_reusable_side = 100. A 1000x100 leftover sits exactly at the floor
    # (short side 100) -> size factor 0 -> contributes nothing. A 600x600
    # square clears the floor and is un-penalised (aspect 1) -> full area.
    project = _project(
        [{"name": "p", "length": 100.0, "width": 50.0, "quantity": 1}],
        options={"min_reusable_side": 100.0},
    )
    thin = _solution(_sheet([_placement(0.0, 0.0, 1000.0, 500.0)]))  # leaves 1000x100
    square = _solution(_sheet([_placement(0.0, 0.0, 400.0, 600.0)]))  # leaves 600x600

    assert reusable_value(thin, project.options) == 0.0
    # 600x600: size factor saturates (500 mm above floor > RAMP), aspect 1.
    assert reusable_value(square, project.options) == 600.0 * 600.0
    assert reusable_value(square, project.options) > reusable_value(thin, project.options)


# ---------------------------------------------------------------------------
# crash-safety: a non-guillotinable layout must sort last, not raise
# ---------------------------------------------------------------------------


def _pinwheel_sheet() -> Sheet:
    # Four parts arranged pinwheel-style around an empty centre: every
    # candidate cut on either axis straddles a part, so build_cut_tree
    # raises NonGuillotinableError. (The shipped pool never produces
    # this; it's a stand-in for an experimental strategy that might.)
    return _sheet(
        [
            _placement(0.0, 0.0, 70.0, 30.0),
            _placement(70.0, 0.0, 30.0, 70.0),
            _placement(30.0, 70.0, 70.0, 30.0),
            _placement(0.0, 30.0, 30.0, 70.0),
        ],
        length=100.0,
        width=100.0,
    )


def test_rank_keys_sort_non_guillotinable_layout_last_without_raising() -> None:
    project = _project([{"name": "p", "length": 200.0, "width": 100.0, "quantity": 1}])
    clean = _solution(_sheet([_placement(0.0, 0.0, 300.0, 600.0)]))
    broken = _solution(_pinwheel_sheet())  # same 1-sheet count as `clean`

    for key in (ease_rank_key, yield_rank_key):
        # No exception, and the broken candidate sorts AFTER the clean
        # one despite tying on sheet count.
        k_clean = key(clean, project, project.options)
        k_broken = key(broken, project, project.options)
        assert k_clean < k_broken
        ranked = sorted(
            [("broken", broken), ("clean", clean)],
            key=lambda pair, k=key: k(pair[1], project, project.options),
        )
        assert [name for name, _ in ranked] == ["clean", "broken"]


# ---------------------------------------------------------------------------
# yield_rank_key
# ---------------------------------------------------------------------------


def test_yield_rank_key_orders_by_sheets_then_reuse_value() -> None:
    # Build three candidates whose ordering is known by construction.
    # The sort must put fewer sheets first; on tie, the higher reusability-
    # weighted offcut value (the lead consolidation key) wins.
    project = _project(
        [{"name": "p", "length": 200.0, "width": 100.0, "quantity": 1}],
        options={"min_reusable_side": 50.0},
    )
    # Candidate A: 1 sheet, 700x600 offcut -> bigger area + squarer -> higher
    # reuse_value than B.
    a = _solution(_sheet([_placement(0.0, 0.0, 300.0, 600.0)]))
    # Candidate B: 1 sheet, 400x600 offcut -> lower reuse_value than A.
    b = _solution(_sheet([_placement(0.0, 0.0, 600.0, 600.0)]))
    # Candidate C: 2 sheets -> (2, ...) loses on the first key.
    c = _solution(
        _sheet([_placement(0.0, 0.0, 300.0, 600.0)]),
        _sheet([_placement(0.0, 0.0, 300.0, 600.0)]),
    )
    ranked = sorted(
        [("a", a), ("b", b), ("c", c)],
        key=lambda pair: yield_rank_key(pair[1], project, project.options),
    )
    assert [name for name, _ in ranked] == ["a", "b", "c"]


# ---------------------------------------------------------------------------
# total_cuts_count / total_cut_length_mm / total_operations_count
# ---------------------------------------------------------------------------


def test_total_cuts_count_sums_kerf_discounted_passes_across_sheets() -> None:
    # Two sheets each with one corner-placed part: every sheet has 2
    # margin peels (right + bottom), so the total is 4.
    project = _project([{"name": "p", "length": 200.0, "width": 100.0, "quantity": 1}])
    s1 = _sheet([_placement(0.0, 0.0, 200.0, 100.0)])
    s2 = _sheet([_placement(0.0, 0.0, 200.0, 100.0)])
    assert total_cuts_count(_solution(s1, s2), project.options) == 4


def test_total_cut_length_mm_sums_per_sheet_travel() -> None:
    # Single sheet with a 200x100 corner part. Recovery peels the
    # bottom margin first (largest), giving:
    # Outer cut: horizontal, length = sheet.length = 1000.
    # Inner cut inside the top 1000x100 strip: vertical, length = 100.
    # Total: 1100 mm of saw travel.
    project = _project([{"name": "p", "length": 200.0, "width": 100.0, "quantity": 1}])
    sheet = _sheet([_placement(0.0, 0.0, 200.0, 100.0)])
    assert total_cut_length_mm(_solution(sheet), project.options) == 1100.0


def test_total_operations_count_sums_setups_across_sheets() -> None:
    # Two sheets each with one corner-placed part. Each sheet's tree
    # is a horizontal outer cut (y-axis) followed by a vertical inner
    # cut (x-axis) inside the resulting strip -- two distinct
    # operations per sheet, four total.
    project = _project([{"name": "p", "length": 200.0, "width": 100.0, "quantity": 1}])
    s1 = _sheet([_placement(0.0, 0.0, 200.0, 100.0)])
    s2 = _sheet([_placement(0.0, 0.0, 200.0, 100.0)])
    assert total_operations_count(_solution(s1, s2), project.options) == 4


def test_total_operations_count_collapses_same_axis_chain_to_one() -> None:
    # Three parts in a row separated only by x-axis cuts plus a
    # right-margin x-axis peel: every branch shares one axis so the
    # whole sheet is one setup.
    project = _project([{"name": "p", "length": 200.0, "width": 600.0, "quantity": 3}])
    sheet = _sheet(
        [
            _placement(0.0, 0.0, 200.0, 600.0),
            _placement(200.0, 0.0, 200.0, 600.0),
            _placement(400.0, 0.0, 200.0, 600.0),
        ]
    )
    assert total_operations_count(_solution(sheet), project.options) == 1


# ---------------------------------------------------------------------------
# ease_rank_key
# ---------------------------------------------------------------------------


def test_ease_rank_key_keeps_sheets_primary() -> None:
    # A second sheet costs more than any cut-ease win can buy back:
    # the one-sheet solution must rank ahead of the two-sheet one
    # even though the two-sheet solution makes zero cuts.
    project = _project([{"name": "p", "length": 200.0, "width": 100.0, "quantity": 1}])
    one_sheet = _solution(_sheet([_placement(0.0, 0.0, 200.0, 100.0)]))
    two_perfect_sheets = _solution(
        _sheet([_placement(0.0, 0.0, 1000.0, 600.0)]),
        _sheet([_placement(0.0, 0.0, 1000.0, 600.0)]),
    )
    assert ease_rank_key(one_sheet, project, project.options) < ease_rank_key(
        two_perfect_sheets, project, project.options
    )


def test_ease_rank_key_breaks_sheet_ties_by_fewer_operations() -> None:
    # Same one-sheet count for both. `min_reusable_side` is set above any
    # offcut these layouts leave, so both consolidation keys (reuse_value at
    # index 1, largest at index 2) tie at 0 and the operations tier (index
    # 3) decides. Perfectly packed has 0 operations; the corner-placed
    # version has 2 (a y-axis margin peel then an x-axis split).
    project = _project(
        [{"name": "p", "length": 200.0, "width": 100.0, "quantity": 1}],
        options={"min_reusable_side": 10_000.0},
    )
    perfect = _solution(_sheet([_placement(0.0, 0.0, 1000.0, 600.0)]))
    needs_peel = _solution(_sheet([_placement(0.0, 0.0, 200.0, 100.0)]))

    key_perfect = ease_rank_key(perfect, project, project.options)
    key_peel = ease_rank_key(needs_peel, project, project.options)
    assert key_perfect[0] == key_peel[0]  # sheets tie
    assert key_perfect[1] == key_peel[1]  # reuse_value ties at 0
    assert key_perfect[2] == key_peel[2]  # largest ties at 0
    assert key_perfect[3] < key_peel[3]  # operations differ (0 < 2)
    assert key_perfect < key_peel


def test_ease_rank_key_breaks_operation_ties_by_fewer_cuts() -> None:
    # Two single-sheet solutions that both pack parts in a single
    # x-axis chain (so each has exactly one operation), but with
    # different cut counts.
    # Sol A: 3 parts in a row -> 2 separating x-cuts + 1 right-margin
    #   x-peel = 3 cuts, axis-x only -> 1 operation.
    # Sol B: 2 parts in a row -> 1 separating x-cut + 1 right-margin
    #   x-peel = 2 cuts, axis-x only -> 1 operation.
    # `min_reusable_side` above any offcut here keeps both consolidation
    # keys (indices 1-2) tied at 0, so the test isolates the ops/cuts tiers.
    project = _project(
        [{"name": "p", "length": 50.0, "width": 50.0, "quantity": 1}],
        options={"min_reusable_side": 10_000.0},
    )
    sol_many_cuts = _solution(
        _sheet(
            [
                _placement(0.0, 0.0, 200.0, 600.0),
                _placement(200.0, 0.0, 200.0, 600.0),
                _placement(400.0, 0.0, 200.0, 600.0),
            ]
        )
    )
    sol_few_cuts = _solution(
        _sheet(
            [
                _placement(0.0, 0.0, 200.0, 600.0),
                _placement(200.0, 0.0, 200.0, 600.0),
            ]
        )
    )

    key_few = ease_rank_key(sol_few_cuts, project, project.options)
    key_many = ease_rank_key(sol_many_cuts, project, project.options)
    assert key_few[0] == key_many[0]  # sheets tie
    assert key_few[1] == key_many[1]  # reuse_value ties
    assert key_few[2] == key_many[2]  # largest ties
    assert key_few[3] == key_many[3]  # operations tie
    assert key_few[4] < key_many[4]  # cut counts differ
    assert key_few < key_many


def test_ease_rank_key_breaks_cut_ties_by_shorter_travel() -> None:
    # Two solutions of one sheet each, both with exactly one cut and
    # one operation.
    # Solution A: a 100x600 part flush left -> one vertical (x-axis)
    #   cut at x=100, length = sheet width = 600 mm of travel.
    # Solution B: a 1000x100 part flush top -> one horizontal (y-axis)
    #   cut at y=100, length = sheet length = 1000 mm of travel.
    # Same sheet count, same operation count, same cut count;
    # B has longer travel -> A wins.
    # `min_reusable_side` above any offcut here keeps both consolidation
    # keys (indices 1-2) tied at 0, so the test isolates the travel tier.
    project = _project(
        [{"name": "p", "length": 50.0, "width": 50.0, "quantity": 1}],
        options={"min_reusable_side": 10_000.0},
    )
    sol_short = _solution(_sheet([_placement(0.0, 0.0, 100.0, 600.0)]))
    sol_long = _solution(_sheet([_placement(0.0, 0.0, 1000.0, 100.0)]))

    key_short = ease_rank_key(sol_short, project, project.options)
    key_long = ease_rank_key(sol_long, project, project.options)
    assert key_short[0] == key_long[0]  # sheets tie
    assert key_short[1] == key_long[1]  # reuse_value ties
    assert key_short[2] == key_long[2]  # largest ties
    assert key_short[3] == key_long[3]  # operations tie
    assert key_short[4] == key_long[4]  # cut counts tie
    assert key_short[5] < key_long[5]  # travel differs
    assert key_short < key_long


def test_ease_rank_key_prefers_bigger_offcut_over_fewer_operations() -> None:
    # The headline v2 behaviour: consolidation sits ABOVE the cut-ease
    # terms. A layout that recovers a large offcut beats a perfectly
    # packed (0-operation, 0-offcut) one under the *default* ease
    # objective, because reclaiming a near-full piece is worth more than
    # saving saw setups. (At the 100 mm default the 900x600 leftover here
    # easily clears the reusable threshold.)
    project = _project([{"name": "p", "length": 200.0, "width": 100.0, "quantity": 1}])
    big_offcut = _solution(_sheet([_placement(0.0, 0.0, 100.0, 100.0)]))  # large leftover, 2 ops
    perfect = _solution(_sheet([_placement(0.0, 0.0, 1000.0, 600.0)]))  # no leftover, 0 ops

    key_big = ease_rank_key(big_offcut, project, project.options)
    key_perfect = ease_rank_key(perfect, project, project.options)
    assert key_big[0] == key_perfect[0]  # sheets tie
    assert key_big[1] < key_perfect[1]  # higher reuse_value wins at index 1
    assert key_big < key_perfect  # ...and overall, despite having more operations


# ---------------------------------------------------------------------------
# cost as the primary key when stock is priced
# ---------------------------------------------------------------------------


def _sheet_on(stock_id: str, index: int = 0) -> Sheet:
    inst = PartInstance(
        assembly_id="a",
        assembly_index=0,
        target_index=0,
        part_id=0,
        part_name="x",
        material="s",
        length=100.0,
        width=50.0,
    )
    p = Placement(instance=inst, x=0.0, y=0.0, length=100.0, width=50.0, rotated=False)
    return Sheet(stock_id=stock_id, index=index, length=1000.0, width=600.0, placements=(p,))


def test_cost_is_primary_when_every_stock_is_priced() -> None:
    # Two priced stocks: a 2-sheet plan on the cheap stock (cost 20) must beat a
    # 1-sheet plan on the pricey stock (cost 100), even though it uses MORE
    # sheets. Ranking on sheet count alone would pick the strictly costlier plan.
    project = Project.model_validate(
        {
            "project": {"name": "t", "units": "mm"},
            "stock": {
                "cheap": {
                    "material": "s", "length": 1000.0, "width": 600.0,
                    "thickness": 18.0, "quantity": 5, "cost": 10.0,
                },
                "pricey": {
                    "material": "s", "length": 1000.0, "width": 600.0,
                    "thickness": 18.0, "quantity": 5, "cost": 100.0,
                },
            },
            "assembly": {"a": {"stock": "s", "parts": [
                {"name": "p", "length": 100.0, "width": 50.0, "quantity": 1}
            ]}},
            "options": {},
        }
    )
    opts = project.options
    two_cheap = Solution(
        strategy="t", sheets=(_sheet_on("cheap", 0), _sheet_on("cheap", 1)), unplaced=()
    )
    one_pricey = Solution(strategy="t", sheets=(_sheet_on("pricey", 0),), unplaced=())

    assert two_cheap.sheets_used > one_pricey.sheets_used  # the cheap plan has MORE sheets
    for key_fn in (ease_rank_key, yield_rank_key):
        assert key_fn(two_cheap, project, opts) < key_fn(one_pricey, project, opts)


def test_sheets_stay_primary_when_any_stock_is_unpriced() -> None:
    # With a mixed (partly unpriced) stock table, cost is not well defined, so
    # the primary falls back to sheet count: fewer sheets wins.
    project = Project.model_validate(
        {
            "project": {"name": "t", "units": "mm"},
            "stock": {
                "priced": {
                    "material": "s", "length": 1000.0, "width": 600.0,
                    "thickness": 18.0, "quantity": 5, "cost": 10.0,
                },
                "free": {
                    "material": "s", "length": 1000.0, "width": 600.0,
                    "thickness": 18.0, "quantity": 5,
                },
            },
            "assembly": {"a": {"stock": "s", "parts": [
                {"name": "p", "length": 100.0, "width": 50.0, "quantity": 1}
            ]}},
            "options": {},
        }
    )
    opts = project.options
    one_sheet = Solution(strategy="t", sheets=(_sheet_on("priced", 0),), unplaced=())
    two_sheets = Solution(
        strategy="t", sheets=(_sheet_on("priced", 0), _sheet_on("free", 1)), unplaced=()
    )
    assert ease_rank_key(one_sheet, project, opts) < ease_rank_key(two_sheets, project, opts)
