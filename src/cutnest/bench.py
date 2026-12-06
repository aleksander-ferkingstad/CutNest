"""Benchmark runner.

Runs every project in ``benchmarks/projects/`` against the default benchmark
strategy, captures sheet counts / yields, and compares the result to a
checked-in ``benchmarks/baseline.json``. Regressions in sheets, placement,
cost, or yield make the CLI exit non-zero.

Use ``--update`` to rewrite the baseline after a verified change.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cutnest import __version__
from cutnest.expand import expand
from cutnest.loader import ProjectError, load_project
from cutnest.pack.cut_metrics import estimate_manual_cut_metrics
from cutnest.pack.cut_tree import count_cuts_per_sheet, largest_offcut_per_sheet
from cutnest.pack.registry import (
    benchmark_strategies,
    get_strategy,
    implemented_strategies,
    prepare_strategy,
)
from cutnest.render.pdf import render_pdf

# Schema version of baseline.json — bump on backwards-incompatible changes.
SCHEMA_VERSION = 6

# Yield drop, in fraction (0.005 == 0.5 pp), tolerated vs the baseline
# before we flag a regression. Catches a kerf change or an off-by-one
# without screaming about float-precision drift.
YIELD_TOLERANCE = 0.005

# Largest-reusable-offcut area drop, as a fraction of the baseline
# value (0.05 == 5%), tolerated vs the baseline before we flag a
# reporting. Relative because area scales are wildly project-
# dependent (a sliver vs. a half-sheet); absolute mm^2 wouldn't
# generalise. Same threshold applied symmetrically when reporting
# wins. Offcut geometry can vary between otherwise equivalent solver runs.
LARGEST_OFFCUT_AREA_TOLERANCE = 0.05


@dataclass(frozen=True)
class StrategyResult:
    """Outcome of running one strategy on one project."""

    sheets_used: int
    parts_placed: int
    parts_unplaced: int
    total_yield: float
    yield_per_sheet: tuple[float, ...]
    sheets_per_stock: dict[str, int]
    total_cost: float | None = None
    # Largest recoverable offcut across all sheets in this run (the
    # biggest single empty leaf in any sheet's guillotine cut tree).
    # None when the layout is perfectly packed or the strategy errored.
    largest_offcut_length: float | None = None
    largest_offcut_width: float | None = None
    # Aspect ratio (long/short) of the largest offcut. 1.0 = square,
    # >> 1 = sliver-like. None when there's no recoverable offcut.
    largest_offcut_ratio: float | None = None
    # Total number of guillotine cuts (saw passes) summed across all
    # sheets in this run. None only when the strategy errored.
    cuts_total: int | None = None
    # Distinct repeat-stop settings across the job.
    settings_total: int | None = None
    error: str | None = None

    def to_json(self) -> dict[str, Any]:
        if self.error is not None:
            return {"error": self.error}
        out: dict[str, Any] = {
            "sheets_used": self.sheets_used,
            "parts_placed": self.parts_placed,
            "parts_unplaced": self.parts_unplaced,
            "total_yield": round(self.total_yield, 4),
            "yield_per_sheet": [round(y, 4) for y in self.yield_per_sheet],
            "sheets_per_stock": dict(sorted(self.sheets_per_stock.items())),
        }
        if self.total_cost is not None:
            out["total_cost"] = round(self.total_cost, 2)
        if self.largest_offcut_length is not None and self.largest_offcut_width is not None:
            out["largest_offcut"] = [
                round(self.largest_offcut_length, 1),
                round(self.largest_offcut_width, 1),
            ]
        if self.largest_offcut_ratio is not None:
            out["largest_offcut_ratio"] = round(self.largest_offcut_ratio, 2)
        if self.cuts_total is not None:
            out["cuts_total"] = self.cuts_total
        if self.settings_total is not None:
            out["settings_total"] = self.settings_total
        return out


@dataclass(frozen=True)
class ProjectResult:
    """All strategy results for one project."""

    parts_total: int
    strategies: dict[str, StrategyResult]

    def to_json(self) -> dict[str, Any]:
        return {
            "parts_total": self.parts_total,
            "strategies": {
                name: result.to_json() for name, result in sorted(self.strategies.items())
            },
        }


def _run_strategy(
    project_path: Path,
    strategy_name: str,
    *,
    pdf_path: Path | None,
) -> StrategyResult:
    """Execute one strategy on one project, capturing the result or error."""
    try:
        project = load_project(project_path)
        strategy = get_strategy(strategy_name)
        if not strategy.available():
            raise ValueError(f"strategy {strategy_name!r} is unavailable")
        strategy = prepare_strategy(
            strategy,
            project,
            project.options,
            prototype_first=any(asm.enabled and asm.prototype for asm in project.assembly.values()),
        )
        plan = expand(project)
        solution = strategy.solve(plan, project.options)
    except (ProjectError, ValueError) as e:
        return StrategyResult(
            sheets_used=0,
            parts_placed=0,
            parts_unplaced=0,
            total_yield=0.0,
            yield_per_sheet=(),
            sheets_per_stock={},
            error=f"{type(e).__name__}: {e}",
        )

    if pdf_path is not None:
        pdf_path.parent.mkdir(parents=True, exist_ok=True)
        render_pdf(solution, project, pdf_path)

    sheets_per_stock: dict[str, int] = {}
    for sheet in solution.sheets:
        sheets_per_stock[sheet.stock_id] = sheets_per_stock.get(sheet.stock_id, 0) + 1

    stats = solution.stats(stocks=project.stock)

    # Track the biggest reachable offcut across the run. Picks the
    # largest single empty leaf in any sheet's cut tree, dropping
    # perfectly-packed sheets (no empty leaves) along the way. The
    # `min_reusable_side` / `max_reusable_side` bounds from the project's
    # Options filter out slivers and oversize pieces.
    min_side = project.options.min_reusable_side
    max_side = project.options.max_reusable_side
    largest_l: float | None = None
    largest_w: float | None = None
    largest_ratio: float | None = None
    largest_area = 0.0
    for _, region in largest_offcut_per_sheet(
        solution.sheets, min_side=min_side, max_side=max_side
    ):
        if region is None:
            continue
        if region.area > largest_area:
            largest_area = region.area
            largest_l = region.length
            largest_w = region.width
            largest_ratio = region.aspect_ratio

    # Total saw-pass count across all sheets — a workflow-cost signal
    # complementing the material-cost signals (yield, largest offcut).
    # Pass the project's kerf so the count discounts kerf-thin sliver
    # peels that don't represent extra physical passes.
    settings_total = None
    if project.options.cut_method == "guillotine":
        cut_metrics = estimate_manual_cut_metrics(solution.sheets, kerf=project.options.kerf)
        cuts_total = cut_metrics.cuts
        settings_total = cut_metrics.job_settings
    else:
        cuts_total = sum(
            c for _, c in count_cuts_per_sheet(solution.sheets, kerf=project.options.kerf)
        )

    return StrategyResult(
        sheets_used=solution.sheets_used,
        parts_placed=solution.parts_placed,
        parts_unplaced=len(solution.unplaced),
        total_yield=stats["total_yield"],
        yield_per_sheet=tuple(s.yield_fraction for s in solution.sheets),
        sheets_per_stock=sheets_per_stock,
        total_cost=stats.get("total_cost"),
        largest_offcut_length=largest_l,
        largest_offcut_width=largest_w,
        largest_offcut_ratio=largest_ratio,
        cuts_total=cuts_total,
        settings_total=settings_total,
    )


def _project_parts_total(project_path: Path) -> int:
    """How many `PartInstance`s the project expands to (sum across materials)."""
    project = load_project(project_path)
    plan = expand(project)
    return sum(len(parts) for parts in plan.by_material.values())


def run_benchmarks(
    project_files: list[Path],
    strategies: list[str],
    *,
    pdf_dir: Path | None,
) -> dict[str, ProjectResult]:
    """Run every (project, strategy) pair and collect results."""
    results: dict[str, ProjectResult] = {}
    for pf in project_files:
        name = pf.stem
        try:
            parts_total = _project_parts_total(pf)
        except ProjectError as e:
            parts_total = 0
            print(f"!! {name}: failed to load project — {e}", file=sys.stderr)
            continue

        strategy_results: dict[str, StrategyResult] = {}
        for strat in strategies:
            pdf_path = pdf_dir / f"{name}__{strat}.pdf" if pdf_dir else None
            strategy_results[strat] = _run_strategy(pf, strat, pdf_path=pdf_path)
        results[name] = ProjectResult(parts_total=parts_total, strategies=strategy_results)
    return results


def _compare(baseline: dict[str, Any] | None, current: StrategyResult) -> tuple[str, str]:
    """Return ('pass'|'fail'|'new'|'gone', detail-string)."""
    if current.error is not None:
        return "fail", f"now errors: {current.error}"
    if baseline is None:
        return "new", (f"{current.sheets_used} sheets, {current.total_yield * 100:.1f}% yield")
    if "error" in baseline:
        return "pass", (
            f"now succeeds: {current.sheets_used} sheets, {current.total_yield * 100:.1f}% yield"
        )

    # Largest reusable offcut: a soft signal that complements yield.
    # Compared as a relative change because area scales differ wildly
    # across projects (a 50x50 sliver vs. a 2 m^2 fresh-sheet leftover).
    # Report changes in either direction; ``None`` when either side lacks the field
    # (perfectly packed sheets, errored runs, pre-area baselines).
    b_area = _offcut_area_from_baseline(baseline)
    c_area = _offcut_area_from_result(current)
    area_drop_frac: float | None = None
    if b_area is not None and c_area is not None and b_area > 0:
        area_drop_frac = (b_area - c_area) / b_area

    issues: list[str] = []
    if current.sheets_used > baseline["sheets_used"]:
        issues.append(f"sheets {baseline['sheets_used']} -> {current.sheets_used}")
    if current.parts_unplaced > baseline["parts_unplaced"]:
        issues.append(f"unplaced {baseline['parts_unplaced']} -> {current.parts_unplaced}")
    baseline_cost = baseline.get("total_cost")
    if (
        baseline_cost is not None
        and current.total_cost is not None
        and current.total_cost > baseline_cost + 0.005
    ):
        issues.append(f"cost {baseline_cost:.2f} -> {current.total_cost:.2f}")
    yield_drop = baseline["total_yield"] - current.total_yield
    if yield_drop > YIELD_TOLERANCE:
        issues.append(f"yield -{yield_drop * 100:.1f}pp")
    offcut_note = ""
    if area_drop_frac is not None and abs(area_drop_frac) > LARGEST_OFFCUT_AREA_TOLERANCE:
        offcut_note = f"largest offcut {-area_drop_frac * 100:+.1f}%"
    if issues:
        if offcut_note:
            issues.append(offcut_note)
        return "fail", "; ".join(issues)

    wins: list[str] = []
    if current.sheets_used < baseline["sheets_used"]:
        wins.append(f"sheets {baseline['sheets_used']} -> {current.sheets_used}")
    yield_gain = current.total_yield - baseline["total_yield"]
    if yield_gain > YIELD_TOLERANCE:
        wins.append(f"yield +{yield_gain * 100:.1f}pp")
    if offcut_note:
        wins.append(offcut_note)
    return "pass", "; ".join(wins)


def _offcut_area_from_result(current: StrategyResult) -> float | None:
    """Area (mm^2) of the largest offcut in a fresh result, or None.

    None when the strategy errored or perfectly packed every sheet.
    """
    if current.largest_offcut_length is None or current.largest_offcut_width is None:
        return None
    return current.largest_offcut_length * current.largest_offcut_width


def _offcut_area_from_baseline(baseline: dict[str, Any]) -> float | None:
    """Area (mm^2) from a baseline strategy entry's ``largest_offcut``.

    Returns None if the entry lacks the field entirely (older baselines
    or perfectly-packed runs) or if it's not the expected [l, w] pair.
    Mirrors ``cutnest.diff._offcut_area`` -- kept private to avoid
    coupling the two CLIs.
    """
    pair = baseline.get("largest_offcut")
    if not isinstance(pair, (list, tuple)) or len(pair) != 2:
        return None
    try:
        return float(pair[0]) * float(pair[1])
    except (TypeError, ValueError):
        return None


_STATUS_GLYPH = {"pass": "ok", "fail": "FAIL", "new": "new", "gone": "gone"}


def _print_report(
    results: dict[str, ProjectResult],
    baseline: dict[str, Any],
    *,
    check_missing: bool,
    require_baseline: bool = True,
) -> int:
    """Print a comparison table; return number of regressions.

    When ``check_missing`` is False (i.e. the user passed ``--project`` or
    ``--strategy``), we don't flag baseline entries that simply weren't
    selected in this run.
    """
    baseline_projects = baseline.get("projects", {})
    regressions = 0

    print(
        f"{'project':30s}  {'strategy':12s}  {'sheets':>6s}  "
        f"{'unplaced':>8s}  {'yield':>7s}  status  detail"
    )
    print("-" * 110)

    for name in sorted(results):
        proj = results[name]
        baseline_strats = baseline_projects.get(name, {}).get("strategies", {})
        for strat in sorted(proj.strategies):
            res = proj.strategies[strat]
            base = baseline_strats.get(strat)
            status, detail = _compare(base, res)
            if status == "new" and require_baseline:
                status, detail = "fail", "missing baseline; run --update after verification"
            if status == "fail":
                regressions += 1
            if res.error is not None:
                sheets_str = "-"
                unplaced_str = "-"
                yield_str = "-"
            else:
                sheets_str = str(res.sheets_used)
                unplaced_str = str(res.parts_unplaced)
                yield_str = f"{res.total_yield * 100:.1f}%"
            print(
                f"{name:30s}  {strat:12s}  {sheets_str:>6s}  "
                f"{unplaced_str:>8s}  {yield_str:>7s}  "
                f"{_STATUS_GLYPH[status]:6s}  {detail}"
            )

    if check_missing:
        # Projects in baseline that disappeared (only meaningful on a full run).
        for name in sorted(baseline_projects):
            if name not in results:
                for strat in sorted(baseline_projects[name].get("strategies", {})):
                    regressions += 1
                    print(
                        f"{name:30s}  {strat:12s}  {'-':>6s}  {'-':>8s}  "
                        f"{'-':>7s}  {_STATUS_GLYPH['gone']:6s}  "
                        f"missing from current run"
                    )
    return regressions


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="cutnest-bench",
        description="Run the benchmark suite and compare to baseline.json.",
    )
    parser.add_argument(
        "--bench-dir",
        type=Path,
        default=Path("benchmarks"),
        help="Directory containing projects/, baseline.json, output/ (default ./benchmarks).",
    )
    parser.add_argument(
        "--project",
        action="append",
        default=None,
        metavar="NAME",
        help="Run only this project (by file stem). Repeatable.",
    )
    parser.add_argument(
        "--strategy",
        action="append",
        default=None,
        metavar="NAME",
        help=(
            "Run only this strategy. Repeatable. Default: packsolver. "
            "Available strategies: packsolver, packsolver-free."
        ),
    )
    parser.add_argument(
        "--update",
        action="store_true",
        help="Overwrite baseline.json with the current results.",
    )
    parser.add_argument(
        "--no-pdf",
        action="store_true",
        help="Skip PDF rendering (faster; useful for CI-only runs).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    bench_dir: Path = args.bench_dir.resolve()
    projects_dir = bench_dir / "projects"
    baseline_path = bench_dir / "baseline.json"
    output_dir = bench_dir / "output"

    if not projects_dir.is_dir():
        print(f"error: no projects directory at {projects_dir}", file=sys.stderr)
        return 2

    project_files = sorted(projects_dir.glob("*.toml"))
    if args.project:
        wanted = set(args.project)
        project_files = [p for p in project_files if p.stem in wanted]
        missing = wanted - {p.stem for p in project_files}
        if missing:
            print(f"error: unknown project(s): {sorted(missing)}", file=sys.stderr)
            return 2
    if not project_files:
        print(f"error: no project TOMLs found under {projects_dir}", file=sys.stderr)
        return 2

    if args.strategy:
        unknown = sorted(set(args.strategy) - set(implemented_strategies()))
        if unknown:
            print(f"error: unknown strategy/ies: {unknown}", file=sys.stderr)
            return 2
        strategies = list(args.strategy)
    else:
        strategies = list(benchmark_strategies())

    pdf_dir = None if args.no_pdf else output_dir
    print(
        f"benchmarking {len(project_files)} project(s) x {len(strategies)} strategy/ies "
        f"(pdfs: {'off' if args.no_pdf else output_dir})\n"
    )

    results = run_benchmarks(project_files, strategies, pdf_dir=pdf_dir)
    if len(results) != len(project_files):
        print("\nFAIL: one or more benchmark projects could not be loaded", file=sys.stderr)
        return 1

    if baseline_path.exists():
        baseline = json.loads(baseline_path.read_text())
    else:
        baseline = {"schema_version": SCHEMA_VERSION, "projects": {}}

    regressions = _print_report(
        results,
        baseline,
        check_missing=(args.project is None and args.strategy is None),
        require_baseline=not args.update,
    )

    if args.update:
        if any(
            result.error is not None
            for project in results.values()
            for result in project.strategies.values()
        ):
            print("\nFAIL: refusing to update baseline with solver errors")
            return 1
        new_projects = {name: r.to_json() for name, r in sorted(results.items())}
        if args.project is not None or args.strategy is not None:
            # Filters active: merge new entries into the existing baseline
            # instead of nuking unrelated projects/strategies.
            merged: dict[str, Any] = dict(baseline.get("projects", {}))
            for name, new_data in new_projects.items():
                if name in merged:
                    merged_strats = dict(merged[name].get("strategies", {}))
                    merged_strats.update(new_data["strategies"])
                    merged[name] = {
                        **merged[name],
                        "parts_total": new_data["parts_total"],
                        "strategies": merged_strats,
                    }
                else:
                    merged[name] = new_data
            projects_section = dict(sorted(merged.items()))
        else:
            projects_section = new_projects

        # Only touch the file (and bump the timestamp) when the actual
        # numbers changed; keeps git diffs noise-free across re-runs.
        if projects_section == baseline.get("projects", {}):
            print(f"\nbaseline unchanged -> {baseline_path}")
            return 0
        report = {
            "schema_version": SCHEMA_VERSION,
            "cutnest_version": __version__,
            "generated_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
            "projects": projects_section,
        }
        baseline_path.write_text(json.dumps(report, indent=2) + "\n")
        print(f"\nbaseline updated -> {baseline_path}")
        return 0

    print()
    if regressions:
        print(f"FAIL: {regressions} regression(s) vs baseline")
        return 1
    print("PASS: no regressions")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
