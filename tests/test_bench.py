"""Tests for the bench harness in ``cutnest.bench``.

Two groups:

* Pure logic (no external binary): ``_compare()`` regression gates and the
  ``_parse_args`` / ``benchmark_strategies`` wiring.
* End-to-end execution (``run_benchmarks``): gated on the PackingSolver binary,
  since the only bench strategy is now ``packsolver``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from cutnest.bench import (
    LARGEST_OFFCUT_AREA_TOLERANCE,
    YIELD_TOLERANCE,
    ProjectResult,
    StrategyResult,
    _compare,
    _parse_args,
    _print_report,
    main,
    run_benchmarks,
)
from cutnest.pack import packsolver
from cutnest.pack.registry import benchmark_strategies, implemented_strategies

REPO_ROOT = Path(__file__).resolve().parents[1]
BENCH_PROJECT = REPO_ROOT / "benchmarks" / "projects" / "bookshelf-simple.toml"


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


def test_missing_baseline_fails_unless_updating() -> None:
    results = {"project": ProjectResult(27, {"packsolver": _result()})}
    assert _print_report(results, {}, check_missing=False) == 1
    assert _print_report(results, {}, check_missing=False, require_baseline=False) == 0


def test_solver_error_is_never_reported_as_success() -> None:
    assert _compare(None, _result(error="solver unavailable"))[0] == "fail"
    assert _compare({"error": "old error"}, _result(error="solver unavailable"))[0] == "fail"


def test_strategy_result_serializes_repeat_stop_settings() -> None:
    assert _result(settings_total=7).to_json()["settings_total"] == 7


def test_compare_fails_when_sheets_increase() -> None:
    status, detail = _compare(_baseline_entry(), _result(sheets_used=5))
    assert status == "fail"
    assert "sheets 4 -> 5" in detail


def test_compare_fails_when_cost_increases() -> None:
    status, detail = _compare(_baseline_entry(total_cost=20.0), _result(total_cost=30.0))
    assert status == "fail"
    assert "cost 20.00 -> 30.00" in detail


def test_invalid_project_cannot_update_baseline(tmp_path) -> None:
    projects = tmp_path / "projects"
    projects.mkdir()
    (projects / "invalid.toml").write_text("[project]\nname = 'bad'\n")
    assert main(["--bench-dir", str(tmp_path), "--update", "--no-pdf"]) == 1
    assert not (tmp_path / "baseline.json").exists()


def test_filtered_update_refreshes_part_count_and_preserves_other_results(tmp_path, monkeypatch):
    projects = tmp_path / "projects"
    projects.mkdir()
    (projects / "changed.toml").touch()
    other_strategy = _baseline_entry()
    unchanged = {"parts_total": 27, "strategies": {"packsolver": _baseline_entry()}}
    baseline = {
        "projects": {
            "changed": {
                "parts_total": 1,
                "strategies": {"packsolver": _baseline_entry(), "other": other_strategy},
            },
            "unchanged": unchanged,
        }
    }
    baseline_path = tmp_path / "baseline.json"
    baseline_path.write_text(json.dumps(baseline))
    result = _result(parts_placed=2)
    monkeypatch.setattr(
        "cutnest.bench.run_benchmarks",
        lambda *args, **kwargs: {"changed": ProjectResult(2, {"packsolver": result})},
    )

    assert main(["--bench-dir", str(tmp_path), "--project", "changed", "--update", "--no-pdf"]) == 0

    updated = json.loads(baseline_path.read_text())["projects"]
    assert updated["changed"] == {
        "parts_total": 2,
        "strategies": {"packsolver": result.to_json(), "other": other_strategy},
    }
    assert updated["unchanged"] == unchanged


def test_compare_fails_when_yield_drops_more_than_tolerance() -> None:
    # 0.5pp = exactly tolerance; go one tick beyond.
    new_yield = 0.6541 - (YIELD_TOLERANCE + 0.001)
    status, detail = _compare(_baseline_entry(), _result(total_yield=new_yield))
    assert status == "fail"
    assert "yield -0.6pp" in detail


# ---------------------------------------------------------------------------
# Largest-offcut-area reporting.
# ---------------------------------------------------------------------------


def test_compare_passes_when_offcut_area_unchanged() -> None:
    # Baseline area == result area -> no gate signal at all.
    status, detail = _compare(_baseline_entry(), _result())
    assert status == "pass"
    assert "largest offcut" not in detail


def test_compare_reports_offcut_area_drop_without_failing() -> None:
    # Drop ~7.5% (> 5% default tolerance): 2000 x 925 = 1_850_000 vs
    # baseline 2_000_000.
    status, detail = _compare(
        _baseline_entry(),
        _result(largest_offcut_width=925.0),
    )
    assert status == "pass"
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
    # should not be reported (strict ``>``), a drop one tick beyond should.
    drop_in = LARGEST_OFFCUT_AREA_TOLERANCE
    drop_out = LARGEST_OFFCUT_AREA_TOLERANCE + 0.001
    # baseline area = 2_000_000; scale width to hit exact fractions.
    width_in = 1000.0 * (1 - drop_in)
    width_out = 1000.0 * (1 - drop_out)
    assert _compare(_baseline_entry(), _result(largest_offcut_width=width_in))[0] == "pass"
    status, detail = _compare(_baseline_entry(), _result(largest_offcut_width=width_out))
    assert status == "pass"
    assert "largest offcut" in detail


# ---------------------------------------------------------------------------
# Bench strategy set + argument parsing (pure logic, no binary).
# ---------------------------------------------------------------------------


def test_benchmark_strategies_is_packsolver_only() -> None:
    # The bench harness times exactly one strategy now: packsolver.
    # The retired cuts/waste/orsat pools are gone.
    assert benchmark_strategies() == ("packsolver",)


def test_benchmark_strategies_are_implemented() -> None:
    # Every default bench strategy must resolve via the registry.
    assert set(benchmark_strategies()) <= set(implemented_strategies())


def test_parse_args_defaults() -> None:
    args = _parse_args([])
    assert args.bench_dir == Path("benchmarks")
    assert args.project is None
    assert args.strategy is None
    assert args.update is False
    assert args.no_pdf is False


def test_parse_args_strategy_and_project_are_repeatable() -> None:
    args = _parse_args(["--strategy", "packsolver", "--project", "a", "--project", "b", "--no-pdf"])
    assert args.strategy == ["packsolver"]
    assert args.project == ["a", "b"]
    assert args.no_pdf is True


def test_parse_args_bench_dir_override(tmp_path: Path) -> None:
    target = tmp_path / "bench"
    args = _parse_args(["--bench-dir", str(target), "--update"])
    assert args.bench_dir == target
    assert args.update is True


# ---------------------------------------------------------------------------
# End-to-end bench execution — needs the PackingSolver binary.
# ---------------------------------------------------------------------------

pytestmark_binary = pytest.mark.skipif(
    not packsolver.available(),
    reason="PackingSolver binary not available (set CUTNEST_PACKINGSOLVER_BIN)",
)


@pytestmark_binary
def test_run_benchmarks_packsolver_end_to_end() -> None:
    if not BENCH_PROJECT.exists():
        pytest.skip(f"bench project fixture missing: {BENCH_PROJECT}")
    results = run_benchmarks([BENCH_PROJECT], ["packsolver"], pdf_dir=None)

    assert set(results) == {BENCH_PROJECT.stem}
    project_result = results[BENCH_PROJECT.stem]
    assert project_result.parts_total > 0
    assert "packsolver" in project_result.strategies

    strat = project_result.strategies["packsolver"]
    assert strat.error is None
    assert strat.sheets_used >= 1
    assert strat.parts_placed >= 1
    # round-trips cleanly through the baseline JSON schema
    assert "sheets_used" in strat.to_json()
