"""Compare two ``baseline.json`` files and print a delta report.

Used to answer "did my change actually help?" without squinting at
``git diff`` on the baseline JSON. Pure stdlib + click; no solving
or rendering.

Schema expected: v5 (see ``benchmarks/baseline.json``).
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import click

_SCHEMA = 5


# Per-metric description: which key, how to display it, and which
# direction counts as "better". The cut-tree's largest-offcut metric
# is a list (length, width); area is what we care about.
Direction = Literal["lower", "higher"]


@dataclass(frozen=True)
class Metric:
    key: str
    label: str
    direction: Direction
    fmt: Callable[[Any], str]


def _fmt_int(v: Any) -> str:
    return f"{int(v)}"


def _fmt_pct(v: Any) -> str:
    return f"{float(v) * 100:.2f}%"


def _fmt_ratio(v: Any) -> str:
    return f"{float(v):.2f}"


def _fmt_offcut(v: Any) -> str:
    if not isinstance(v, (list, tuple)) or len(v) != 2:
        return "-"
    return f"{int(v[0])} x {int(v[1])}"


def _offcut_area(v: Any) -> float | None:
    if not isinstance(v, (list, tuple)) or len(v) != 2:
        return None
    return float(v[0]) * float(v[1])


_METRICS: tuple[Metric, ...] = (
    Metric("sheets_used", "sheets", "lower", _fmt_int),
    Metric("cuts_total", "cuts", "lower", _fmt_int),
    Metric("total_yield", "yield", "higher", _fmt_pct),
    Metric("largest_offcut", "largest offcut", "higher", _fmt_offcut),
    Metric("largest_offcut_ratio", "offcut ratio", "lower", _fmt_ratio),
    Metric("parts_unplaced", "unplaced", "lower", _fmt_int),
)


@dataclass(frozen=True)
class Delta:
    metric: Metric
    before: Any
    after: Any
    # +1 = improved, -1 = regressed, 0 = unchanged or incomparable
    score: int


def _compare_value(metric: Metric, before: Any, after: Any) -> int:
    """Return +1 / -1 / 0 for improved / regressed / unchanged."""
    if before is None or after is None:
        return 0
    if metric.key == "largest_offcut":
        ba, aa = _offcut_area(before), _offcut_area(after)
        if ba is None or aa is None or ba == aa:
            return 0
        return 1 if aa > ba else -1
    try:
        bv, av = float(before), float(after)
    except (TypeError, ValueError):
        return 0
    if bv == av:
        return 0
    return 1 if (av < bv) == (metric.direction == "lower") else -1


def _diff_strategy(before: dict[str, Any], after: dict[str, Any]) -> list[Delta]:
    deltas: list[Delta] = []
    for metric in _METRICS:
        b = before.get(metric.key)
        a = after.get(metric.key)
        if b is None and a is None:
            continue
        deltas.append(Delta(metric, b, a, _compare_value(metric, b, a)))
    return deltas


def _load_baseline(path: Path) -> dict[str, Any]:
    try:
        raw = path.read_text()
    except FileNotFoundError as e:
        raise click.ClickException(f"baseline not found: {path}") from e
    except OSError as e:
        raise click.ClickException(f"cannot read {path}: {e}") from e
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        raise click.ClickException(f"invalid JSON in {path}: {e}") from e
    if not isinstance(data, dict):
        raise click.ClickException(f"{path}: expected a JSON object at top level")
    version = data.get("schema_version")
    if version != _SCHEMA:
        raise click.ClickException(f"{path}: expected schema_version={_SCHEMA}, got {version!r}")
    projects = data.get("projects")
    if not isinstance(projects, dict):
        raise click.ClickException(f"{path}: missing 'projects' object")
    return data


def _format_delta(delta: Delta, *, color: bool) -> str:
    before_s = delta.metric.fmt(delta.before) if delta.before is not None else "-"
    after_s = delta.metric.fmt(delta.after) if delta.after is not None else "-"
    if delta.before == delta.after or (delta.score == 0 and before_s == after_s):
        return f"  {delta.metric.label:<14} {after_s:>14}     (no change)"
    arrow = "->"
    body = f"{before_s:>10} {arrow} {after_s:<10}"
    if delta.score > 0:
        line = f"  {delta.metric.label:<14} {body}  ✓"
        return click.style(line, fg="green") if color else line
    if delta.score < 0:
        line = f"  {delta.metric.label:<14} {body}  ✗"
        return click.style(line, fg="red") if color else line
    return f"  {delta.metric.label:<14} {body}   "


def _render_report(
    before: dict[str, Any],
    after: dict[str, Any],
    *,
    color: bool,
    only_changes: bool,
) -> tuple[str, int, int]:
    """Build the report text and return (text, improved, regressed)."""
    lines: list[str] = []
    project_names = sorted(set(before["projects"]) | set(after["projects"]))
    total_improved = 0
    total_regressed = 0

    for name in project_names:
        b_proj = before["projects"].get(name)
        a_proj = after["projects"].get(name)
        if b_proj is None:
            lines.append(f"+ {name}  (new in after)")
            continue
        if a_proj is None:
            lines.append(f"- {name}  (removed in after)")
            continue

        b_strats = b_proj.get("strategies", {})
        a_strats = a_proj.get("strategies", {})
        strategy_names = sorted(set(b_strats) | set(a_strats))

        project_lines: list[str] = []
        for strat in strategy_names:
            bs = b_strats.get(strat)
            as_ = a_strats.get(strat)
            if bs is None:
                project_lines.append(f"  [{strat}]  new strategy in after")
                continue
            if as_ is None:
                project_lines.append(f"  [{strat}]  removed in after")
                continue

            deltas = _diff_strategy(bs, as_)
            improved = sum(1 for d in deltas if d.score > 0)
            regressed = sum(1 for d in deltas if d.score < 0)
            total_improved += improved
            total_regressed += regressed

            if only_changes and improved == 0 and regressed == 0:
                continue

            project_lines.append(f"  [{strat}]")
            for delta in deltas:
                if only_changes and delta.score == 0:
                    continue
                project_lines.append(_format_delta(delta, color=color))

        if project_lines:
            lines.append(name)
            lines.extend(project_lines)
            lines.append("")

    return "\n".join(lines).rstrip(), total_improved, total_regressed


@click.command()
@click.argument(
    "before",
    type=click.Path(dir_okay=False, path_type=Path, exists=True),
)
@click.argument(
    "after",
    type=click.Path(dir_okay=False, path_type=Path, exists=True),
)
@click.option(
    "--only-changes",
    is_flag=True,
    default=False,
    help="Hide metrics that didn't change. Useful for short diffs.",
)
@click.option(
    "--no-color",
    is_flag=True,
    default=False,
    help="Disable ANSI colour output (auto-disabled for non-TTYs).",
)
def main(before: Path, after: Path, only_changes: bool, no_color: bool) -> None:
    """Compare two ``baseline.json`` files and print a delta report.

    Improvements are marked ✓ (green), regressions ✗ (red). Exit code
    is 0 when nothing regressed and 1 when any metric got worse, so the
    command is usable as a CI gate during algorithm work.
    """
    use_color = not no_color and sys.stdout.isatty()

    b = _load_baseline(before)
    a = _load_baseline(after)

    report, improved, regressed = _render_report(b, a, color=use_color, only_changes=only_changes)

    click.echo(f"diff: {before} -> {after}")
    click.echo("")
    if report:
        click.echo(report)
        click.echo("")
    summary = f"{improved} improvement(s), {regressed} regression(s)"
    if regressed > 0:
        click.echo(click.style(summary, fg="red") if use_color else summary)
        sys.exit(1)
    elif improved > 0:
        click.echo(click.style(summary, fg="green") if use_color else summary)
    else:
        click.echo(summary)


if __name__ == "__main__":
    main()
