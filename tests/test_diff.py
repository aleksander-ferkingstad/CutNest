"""Tests for the ``cutnest-diff`` subcommand."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from cutnest.diff import (
    _METRICS,
    Metric,
    _compare_value,
    _diff_strategy,
    main,
)

# Find each metric by key so individual tests can grab the one they want
# without depending on the order in `_METRICS`.
_METRIC_BY_KEY = {m.key: m for m in _METRICS}


def _baseline(**projects: dict) -> dict:
    """Minimal v5 baseline shell with the given projects payload."""
    return {
        "schema_version": 5,
        "cutnest_version": "0.1.0",
        "generated_at": "2026-06-13T00:00:00+00:00",
        "projects": projects,
    }


def _strategy(
    *,
    sheets: int = 4,
    cuts: int = 30,
    yield_: float = 0.65,
    offcut: tuple[float, float] = (2000.0, 800.0),
    ratio: float = 2.5,
    unplaced: int = 0,
) -> dict:
    return {
        "sheets_used": sheets,
        "parts_placed": 27,
        "parts_unplaced": unplaced,
        "total_yield": yield_,
        "yield_per_sheet": [yield_],
        "sheets_per_stock": {"plywood": sheets},
        "largest_offcut": list(offcut),
        "largest_offcut_ratio": ratio,
        "cuts_total": cuts,
    }


def _project(**strategies: dict) -> dict:
    return {"parts_total": 27, "strategies": strategies}


# --- _compare_value -------------------------------------------------


def test_compare_value_lower_is_better_for_cuts() -> None:
    cuts_metric = _METRIC_BY_KEY["cuts_total"]
    assert _compare_value(cuts_metric, 30, 20) == 1  # fewer cuts = better
    assert _compare_value(cuts_metric, 20, 30) == -1
    assert _compare_value(cuts_metric, 20, 20) == 0


def test_compare_value_higher_is_better_for_yield() -> None:
    yld = _METRIC_BY_KEY["total_yield"]
    assert _compare_value(yld, 0.60, 0.65) == 1
    assert _compare_value(yld, 0.65, 0.60) == -1
    assert _compare_value(yld, 0.65, 0.65) == 0


def test_compare_value_largest_offcut_compares_area_not_lex() -> None:
    """A 100x400 offcut is better than a 200x100 offcut even though
    the first dimension shrank."""
    offcut = _METRIC_BY_KEY["largest_offcut"]
    assert _compare_value(offcut, [200, 100], [100, 400]) == 1  # 20000 -> 40000
    assert _compare_value(offcut, [100, 400], [200, 100]) == -1
    assert _compare_value(offcut, [100, 400], [100, 400]) == 0


def test_compare_value_handles_missing_values() -> None:
    cuts_metric = _METRIC_BY_KEY["cuts_total"]
    assert _compare_value(cuts_metric, None, 20) == 0
    assert _compare_value(cuts_metric, 20, None) == 0


# --- _diff_strategy -------------------------------------------------


def test_diff_strategy_returns_one_delta_per_metric() -> None:
    before = _strategy()
    after = _strategy(cuts=20, yield_=0.70)
    deltas = _diff_strategy(before, after)
    by_key = {d.metric.key: d for d in deltas}
    assert by_key["cuts_total"].score == 1
    assert by_key["total_yield"].score == 1
    assert by_key["sheets_used"].score == 0  # unchanged
    assert by_key["parts_unplaced"].score == 0


def test_diff_strategy_flags_regressions() -> None:
    before = _strategy(cuts=20)
    after = _strategy(cuts=30)
    deltas = _diff_strategy(before, after)
    cuts_delta = next(d for d in deltas if d.metric.key == "cuts_total")
    assert cuts_delta.score == -1


# --- CLI -----------------------------------------------------------


def _write(path: Path, payload: dict) -> Path:
    path.write_text(json.dumps(payload))
    return path


def test_cli_reports_no_changes_when_baselines_match(tmp_path: Path) -> None:
    payload = _baseline(p1=_project(cuts=_strategy()))
    a = _write(tmp_path / "a.json", payload)
    b = _write(tmp_path / "b.json", payload)

    runner = CliRunner()
    result = runner.invoke(main, [str(a), str(b), "--no-color"])

    assert result.exit_code == 0
    assert "0 improvement(s), 0 regression(s)" in result.output


def test_cli_exits_nonzero_on_regression(tmp_path: Path) -> None:
    before = _baseline(p1=_project(cuts=_strategy(cuts=20)))
    after = _baseline(p1=_project(cuts=_strategy(cuts=30)))
    a = _write(tmp_path / "a.json", before)
    b = _write(tmp_path / "b.json", after)

    runner = CliRunner()
    result = runner.invoke(main, [str(a), str(b), "--no-color"])

    assert result.exit_code == 1
    assert "1 regression" in result.output


def test_cli_exit_zero_on_pure_improvement(tmp_path: Path) -> None:
    before = _baseline(p1=_project(cuts=_strategy(cuts=30, yield_=0.60)))
    after = _baseline(p1=_project(cuts=_strategy(cuts=20, yield_=0.70)))
    a = _write(tmp_path / "a.json", before)
    b = _write(tmp_path / "b.json", after)

    runner = CliRunner()
    result = runner.invoke(main, [str(a), str(b), "--no-color"])

    assert result.exit_code == 0
    assert "improvement" in result.output


def test_cli_only_changes_hides_unchanged_metrics(tmp_path: Path) -> None:
    before = _baseline(p1=_project(cuts=_strategy(cuts=30)))
    after = _baseline(p1=_project(cuts=_strategy(cuts=20)))
    a = _write(tmp_path / "a.json", before)
    b = _write(tmp_path / "b.json", after)

    runner = CliRunner()
    result = runner.invoke(main, [str(a), str(b), "--no-color", "--only-changes"])

    assert result.exit_code == 0
    assert "cuts" in result.output
    # The yield row didn't change, so it shouldn't be in the report.
    assert "yield" not in result.output


def test_cli_handles_new_and_removed_projects(tmp_path: Path) -> None:
    before = _baseline(only_in_before=_project(cuts=_strategy()))
    after = _baseline(only_in_after=_project(cuts=_strategy()))
    a = _write(tmp_path / "a.json", before)
    b = _write(tmp_path / "b.json", after)

    runner = CliRunner()
    result = runner.invoke(main, [str(a), str(b), "--no-color"])

    assert result.exit_code == 0
    assert "+ only_in_after" in result.output
    assert "- only_in_before" in result.output


def test_cli_rejects_wrong_schema_version(tmp_path: Path) -> None:
    before = _baseline(p1=_project(cuts=_strategy()))
    before["schema_version"] = 3
    a = _write(tmp_path / "a.json", before)
    b = _write(tmp_path / "b.json", _baseline(p1=_project(cuts=_strategy())))

    runner = CliRunner()
    result = runner.invoke(main, [str(a), str(b), "--no-color"])

    assert result.exit_code != 0
    assert "schema_version" in result.output


def test_cli_rejects_invalid_json(tmp_path: Path) -> None:
    a = tmp_path / "bad.json"
    a.write_text("{not valid json")
    b = _write(tmp_path / "good.json", _baseline(p1=_project(cuts=_strategy())))

    runner = CliRunner()
    result = runner.invoke(main, [str(a), str(b), "--no-color"])

    assert result.exit_code != 0
    assert "invalid JSON" in result.output


# --- Sanity --------------------------------------------------------


@pytest.mark.parametrize("metric", _METRICS)
def test_every_metric_has_a_working_formatter(metric: Metric) -> None:
    """Catches the case where a new metric is added without wiring fmt."""
    # Pick a value the formatter can swallow.
    sample: object
    if metric.key == "largest_offcut":
        sample = [100, 200]
    elif metric.key == "total_yield":
        sample = 0.5
    elif metric.key == "largest_offcut_ratio":
        sample = 1.5
    else:
        sample = 4
    assert isinstance(metric.fmt(sample), str)
