"""Tests for the lex-rank metrics in :mod:`cutnest.pack.metrics`.

These cover the three things the ranking key cares about:

1. ``part_fit_count`` -- including rotation + grain interactions.
2. ``largest_reusable_offcut_area`` -- biggest single recoverable piece.
3. ``lex_rank_key`` -- the tuple form used by the orchestrator's sort.
"""

from __future__ import annotations

from typing import Any

from cutnest.expand import PartInstance
from cutnest.model import Project
from cutnest.pack.base import Placement, Sheet, Solution
from cutnest.pack.metrics import (
    largest_reusable_offcut_area,
    lex_rank_key,
    part_fit_count,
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
        "material": "ply",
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
            "targets": [{"assembly": "a", "quantity": 1}],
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
        stock_id="s",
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
# lex_rank_key
# ---------------------------------------------------------------------------


def test_lex_rank_key_orders_by_sheets_then_fit_then_area() -> None:
    # Build three candidates whose tuples are known by construction.
    # The sort must put fewer sheets first; on tie, higher fit count;
    # on tie, bigger reusable area.
    project = _project(
        [{"name": "p", "length": 200.0, "width": 100.0, "quantity": 1}],
        options={"min_reusable_side": 50.0},
    )
    # Candidate A: 1 sheet, 700x600 offcut -> (1, -1, -420_000).
    a = _solution(_sheet([_placement(0.0, 0.0, 300.0, 600.0)]))
    # Candidate B: 1 sheet, 400x600 offcut -> (1, -1, -240_000).
    b = _solution(_sheet([_placement(0.0, 0.0, 600.0, 600.0)]))
    # Candidate C: 2 sheets -> (2, ...) loses on the first key.
    c = _solution(
        _sheet([_placement(0.0, 0.0, 300.0, 600.0)]),
        _sheet([_placement(0.0, 0.0, 300.0, 600.0)]),
    )
    ranked = sorted(
        [("a", a), ("b", b), ("c", c)],
        key=lambda pair: lex_rank_key(pair[1], project, project.options),
    )
    assert [name for name, _ in ranked] == ["a", "b", "c"]
