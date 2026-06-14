"""Tests for the bench regression-gating logic in ``cutnest.bench``.

Focuses on ``_compare()``: covers the existing sheets/unplaced/yield
gates (a couple of sanity tests) plus the new
``LARGEST_OFFCUT_AREA_TOLERANCE`` gate, including baselines that
predate the area field.
"""

from __future__ import annotations

from typing import Any

from cutnest.bench import (
    LARGEST_OFFCUT_AREA_TOLERANCE,
    YIELD_TOLERANCE,
    StrategyResult,
    _compare,
)


def _baseline_entry(**overrides: Any) -> dict[str, Any]:
    """Minimal v5 baseline strategy entry; baseline area = 2_000_000 mm^2."""
    base: dict[str, Any] = {
        "sheets_used": 4,
        "parts_placed": 27,
        "parts_unplaced": 0,
        "total_yield": 0.6541,
        "yield_per_sheet": [0.7, 0.7, 0.7, 0.5],
        "sheets_per_stock": {"plywood": 4},
        "largest_offcut": [2000.0, 1000.0],
        "largest_offcut_ratio": 2.0,
        "cuts_total": 33,
    }
    base.update(overrides)
    return base


def _result(**overrides: Any) -> StrategyResult:
    """Matching StrategyResult; defaults align with `_baseline_entry`."""
    fields: dict[str, Any] = {
        "sheets_used": 4,
        "parts_placed": 27,
        "parts_unplaced": 0,
        "total_yield": 0.6541,
        "yield_per_sheet": (0.7, 0.7, 0.7, 0.5),
        "sheets_per_stock": {"plywood": 4},
        "largest_offcut_length": 2000.0,
        "largest_offcut_width": 1000.0,
        "largest_offcut_ratio": 2.0,
        "cuts_total": 33,
    }
    fields.update(overrides)
    return StrategyResult(**fields)


# ---------------------------------------------------------------------------
# Sanity: the existing gates still behave as before.
# ---------------------------------------------------------------------------


def test_compare_passes_when_unchanged() -> None:
    status, detail = _compare(_baseline_entry(), _result())
    assert status == "pass"
    assert detail == ""


def test_compare_fails_when_sheets_increase() -> None:
    status, detail = _compare(_baseline_entry(), _result(sheets_used=5))
    assert status == "fail"
    assert "sheets 4 -> 5" in detail


def test_compare_fails_when_yield_drops_more_than_tolerance() -> None:
    # 0.5pp = exactly tolerance; go one tick beyond.
    new_yield = 0.6541 - (YIELD_TOLERANCE + 0.001)
    status, detail = _compare(_baseline_entry(), _result(total_yield=new_yield))
    assert status == "fail"
    assert "yield -0.6pp" in detail


# ---------------------------------------------------------------------------
# New: largest-offcut-area gate.
# ---------------------------------------------------------------------------


def test_compare_passes_when_offcut_area_unchanged() -> None:
    # Baseline area == result area -> no gate signal at all.
    status, detail = _compare(_baseline_entry(), _result())
    assert status == "pass"
    assert "largest offcut" not in detail


def test_compare_fails_when_offcut_area_drops_beyond_tolerance() -> None:
    # Drop ~7.5% (> 5% default tolerance): 2000 x 925 = 1_850_000 vs
    # baseline 2_000_000.
    status, detail = _compare(
        _baseline_entry(),
        _result(largest_offcut_width=925.0),
    )
    assert status == "fail"
    assert "largest offcut -7.5%" in detail


def test_compare_passes_when_offcut_area_drop_within_tolerance() -> None:
    # 2% drop -> within the 5% default, no fail and no detail line.
    status, detail = _compare(
        _baseline_entry(),
        _result(largest_offcut_width=980.0),
    )
    assert status == "pass"
    assert "largest offcut" not in detail


def test_compare_reports_offcut_area_gain_in_detail() -> None:
    # +10% area: 2000 x 1100 = 2_200_000 vs baseline 2_000_000.
    status, detail = _compare(
        _baseline_entry(),
        _result(largest_offcut_width=1100.0),
    )
    assert status == "pass"
    assert "largest offcut +10.0%" in detail


def test_compare_skips_offcut_gate_when_baseline_lacks_field() -> None:
    # Older baselines (or perfectly-packed runs) won't have the field.
    # The gate must silently no-op rather than fabricate a regression.
    base = _baseline_entry()
    del base["largest_offcut"]
    status, detail = _compare(
        base,
        _result(largest_offcut_length=10.0, largest_offcut_width=10.0),
    )
    assert status == "pass"
    assert "largest offcut" not in detail


def test_compare_skips_offcut_gate_when_current_lacks_field() -> None:
    # Mirror: a perfectly-packed current run has no offcut to compare
    # against the baseline pair.
    status, detail = _compare(
        _baseline_entry(),
        _result(
            largest_offcut_length=None,
            largest_offcut_width=None,
            largest_offcut_ratio=None,
        ),
    )
    assert status == "pass"
    assert "largest offcut" not in detail


def test_compare_reports_offcut_alongside_other_regressions() -> None:
    # Sheets up AND area down -> both surface in the same detail line.
    status, detail = _compare(
        _baseline_entry(),
        _result(sheets_used=5, largest_offcut_width=750.0),
    )
    assert status == "fail"
    assert "sheets 4 -> 5" in detail
    assert "largest offcut -25.0%" in detail


def test_compare_uses_module_tolerance_constant() -> None:
    # Sanity-check the constant is wired in: a drop equal to tolerance
    # should NOT fail (strict ``>``), a drop one tick beyond should.
    drop_in = LARGEST_OFFCUT_AREA_TOLERANCE
    drop_out = LARGEST_OFFCUT_AREA_TOLERANCE + 0.001
    # baseline area = 2_000_000; scale width to hit exact fractions.
    width_in = 1000.0 * (1 - drop_in)
    width_out = 1000.0 * (1 - drop_out)
    assert _compare(_baseline_entry(), _result(largest_offcut_width=width_in))[0] == "pass"
    assert _compare(_baseline_entry(), _result(largest_offcut_width=width_out))[0] == "fail"
