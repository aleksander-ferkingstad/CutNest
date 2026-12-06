from __future__ import annotations

import pytest

from cutnest.expand import PartInstance
from cutnest.model import Options
from cutnest.pack.base import Placement, Sheet
from cutnest.pack.cut_metrics import estimate_manual_cut_metrics


def _strip_sheet(widths: list[float], *, length: float = 2400.0, kerf: float = 0.0) -> Sheet:
    placements = []
    y = 0.0
    for index, width in enumerate(widths):
        instance = PartInstance("a", 0, 0, None, f"p{index}", "m", length, width)
        placements.append(Placement(instance, 0, y, length, width, False))
        y += width + kerf
    return Sheet("stock", 0, length, y - kerf, tuple(placements))


def test_repeated_strip_dimensions_count_one_setting_and_two_cuts() -> None:
    sheet = _strip_sheet([400.0, 400.0, 400.0])

    metrics = estimate_manual_cut_metrics([sheet])

    assert metrics.cuts == 2
    assert metrics.sheet_settings == (1,)
    assert metrics.job_settings == 1
    assert metrics.setting_batches[0].slice_cuts == 2


def test_only_an_end_slice_can_fall_away_without_a_setting() -> None:
    sheet = _strip_sheet([300.0, 400.0, 500.0])

    metrics = estimate_manual_cut_metrics([sheet])

    assert metrics.cuts == 2
    assert metrics.job_settings == 2


def test_kerf_sliver_does_not_become_a_repeat_stop_setting() -> None:
    sheet = _strip_sheet([600.0, 600.0], length=2400.0, kerf=3.0)

    metrics = estimate_manual_cut_metrics([sheet], kerf=3.0)

    assert metrics.cuts == 1
    assert metrics.job_settings == 1
    assert metrics.setting_batches[0].slice_cuts == 1


def test_settings_are_reused_across_sheets_ignoring_only_float_noise() -> None:
    first = _strip_sheet([400.0, 400.0, 400.0])
    second = _strip_sheet([400.0 + 1e-8] * 3)

    metrics = estimate_manual_cut_metrics([first, second])

    assert metrics.cuts == 4
    assert metrics.sheet_settings == (1, 1)
    assert metrics.settings_per_sheet == 2
    assert metrics.job_settings == 1
    assert metrics.setting_batches[0].slice_cuts == 4


def test_nearby_but_different_dimensions_require_distinct_settings() -> None:
    first = _strip_sheet([400.0] * 3)
    second = _strip_sheet([400.2] * 3)

    metrics = estimate_manual_cut_metrics([first, second])

    assert metrics.job_settings == 2
    assert {batch.dimension for batch in metrics.setting_batches} == {400.0, 400.2}


def test_setting_batches_keep_cut_direction_separate() -> None:
    strip_sheet = _strip_sheet([400.0, 400.0, 400.0])
    column_placements = []
    for index in range(3):
        instance = PartInstance("a", 0, 0, None, f"c{index}", "m", 400.0, 1000.0)
        column_placements.append(Placement(instance, index * 400.0, 0.0, 400.0, 1000.0, False))
    column_sheet = Sheet("stock", 1, 1200.0, 1000.0, tuple(column_placements))

    metrics = estimate_manual_cut_metrics([strip_sheet, column_sheet])

    batches = {(batch.axis, batch.dimension): batch.sheets[0] for batch in metrics.setting_batches}
    assert (batches[("x", 400.0)].index, batches[("x", 400.0)].stock_id) == (2, "stock")
    assert [part.part_name for part in batches[("x", 400.0)].parts] == ["c0", "c1", "c2"]
    assert (batches[("y", 400.0)].index, batches[("y", 400.0)].stock_id) == (1, "stock")
    assert [part.part_name for part in batches[("y", 400.0)].parts] == ["p0", "p1", "p2"]
    assert metrics.sheet_settings == (1, 1)
    assert metrics.job_settings == 2


def test_legacy_work_settings_are_ignored_with_a_visible_warning() -> None:
    with pytest.warns(UserWarning, match=r"\[options\]\.work is obsolete and ignored"):
        options = Options.model_validate(
            {"work": {"track_setup_s": 60, "tools": {"table_saw": {"setup_s": 30}}}}
        )

    assert not hasattr(options, "work")
