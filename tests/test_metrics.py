"""Tests for the offcut metrics in :mod:`cutnest.pack.metrics`.

These cover the reusable-offcut signals that survive the PackingSolver-native
refactor:

1. ``part_fit_count`` -- including rotation + grain interactions.
2. ``largest_reusable_offcut_area`` -- biggest single recoverable piece.
3. ``total_reusable_offcut_area`` -- all recoverable pieces summed.
4. ``reusable_value`` -- reusability-weighted offcut score.
5. ``total_cuts_count`` -- kerf-discounted saw passes.

Solutions are hand-built here, so no packing binary is needed.
"""

from __future__ import annotations

from typing import Any

from cutnest.expand import PartInstance
from cutnest.model import Project
from cutnest.pack.base import Placement, Sheet, Solution
from cutnest.pack.metrics import (
    largest_reusable_offcut_area,
    part_fit_count,
    reusable_value,
    total_cuts_count,
    total_reusable_offcut_area,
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
# total_cuts_count
# ---------------------------------------------------------------------------


def test_total_cuts_count_sums_kerf_discounted_passes_across_sheets() -> None:
    # Two sheets each with one corner-placed part: every sheet has 2
    # margin peels (right + bottom), so the total is 4.
    project = _project([{"name": "p", "length": 200.0, "width": 100.0, "quantity": 1}])
    s1 = _sheet([_placement(0.0, 0.0, 200.0, 100.0)])
    s2 = _sheet([_placement(0.0, 0.0, 200.0, 100.0)])
    assert total_cuts_count(_solution(s1, s2), project.options) == 4
