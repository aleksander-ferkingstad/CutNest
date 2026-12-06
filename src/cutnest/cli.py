"""Click-based command-line entry point."""

from __future__ import annotations

import logging
import sys
from pathlib import Path

import click
from tqdm import tqdm

from cutnest import __version__
from cutnest.expand import expand
from cutnest.export.csv import write_csv
from cutnest.export.dxf import write_dxf
from cutnest.loader import ProjectError, load_project, load_raw
from cutnest.model import Options, Project
from cutnest.pack.cut_metrics import estimate_manual_cut_metrics
from cutnest.pack.cut_tree import largest_offcut_per_sheet, recoverable_offcuts_per_sheet
from cutnest.pack.metrics import banding_bom, part_fit_count, reusable_cost_savings
from cutnest.pack.prototype import with_all_prototypes
from cutnest.pack.registry import pool_for, prepare_strategy
from cutnest.params import OptimizeResult, ParamError, optimize_params
from cutnest.render.pdf import render_pdf
from cutnest.units import FEET_PER_METER, fmt_area, fmt_dims, fmt_length, length_suffix


# --- output styling ---------------------------------------------------------
# click.echo strips these ANSI codes automatically when stdout is not a TTY
# (piped to a file or captured by tests), so redirected output stays plain.
def _dim(s: str) -> str:
    return click.style(s, dim=True)


def _good(s: str) -> str:
    return click.style(s, fg="green")


def _warn(s: str) -> str:
    return click.style(s, fg="yellow")


def _head(s: str) -> str:
    return click.style(s, fg="cyan", bold=True)


def _stat(label: str, value: str, *, value_fg: str | None = None, bold: bool = False) -> None:
    """Print ``  label   value`` with the label dimmed and the value optionally coloured."""
    padded = _dim(label.ljust(16))
    styled = click.style(value, fg=value_fg, bold=bold) if (value_fg or bold) else value
    click.echo(f"  {padded}{styled}")


def _report_param_result(project: Project, result: OptimizeResult) -> None:
    """Print the nominal-vs-optimized comparison from a param sweep."""
    click.echo(
        _head("param optimization") + _dim(f"  (grid search, {result.grid_total} combinations)")
    )
    for name in sorted(project.param):
        nv = result.nominal.values[name]
        bv = result.best.values[name]
        if abs(nv - bv) > 1e-9:
            change = _good(f"{nv:g} -> {bv:g} mm")
        else:
            change = _dim(f"{nv:g} mm (unchanged)")
        click.echo(f"    {_dim(name + ':')} {change}")
    ny = result.nominal.solution.stats()["total_yield"] * 100
    by = result.best.solution.stats()["total_yield"] * 100

    def describe(trial, yield_percent: float) -> str:
        text = f"{trial.sheets} sheets, {yield_percent:.1f}% yield"
        if project.options.objective == "cost":
            cost = trial.solution.total_cost(trial.project.stock)
            text += f", cost {cost if cost is not None else 0.0:.2f}"
        if trial.unplaced:
            text += f", {trial.unplaced} unplaced"
        if trial.solution.extra_stock:
            text += f", {sum(trial.solution.extra_stock.values())} additional sheets needed"
        return text

    _stat("baseline:", describe(result.nominal, ny))
    if result.improved:
        saved = result.nominal.sheets - result.best.sheets
        if result.best.unplaced < result.nominal.unplaced:
            note = "  (more parts placed)"
        elif sum(result.best.solution.extra_stock.values()) < sum(
            result.nominal.solution.extra_stock.values()
        ):
            note = "  (fewer additional sheets needed)"
        elif project.options.objective == "cost":
            note = ""
        elif saved > 0:
            note = f"  (saved {saved} sheet{'s' if saved != 1 else ''})"
        else:
            note = "  (same sheets, less waste)"
        _stat("optimized:", describe(result.best, by) + note, value_fg="green")
    else:
        click.echo("  " + _dim("no improvement: nominal dimensions already best (baseline kept)"))
    click.echo()


def _optimize_project_params(
    project_file: Path,
    project: Project,
    options: Options,
    *,
    max_trials: int,
    prototype_first: bool,
    prototype_all: bool,
    prototype_fill: bool,
) -> Project:
    """Grid-search the project's [param.*] dimensions and return the project
    resolved at the winning values. Exits(2) on a user-facing error."""
    raw = load_raw(project_file)
    with tqdm(total=None, desc="params searching…", unit="combo", leave=False) as bar:

        def _on_trial(run: int, total: int) -> None:
            bar.total = total
            bar.n = run
            bar.refresh()

        try:
            result = optimize_params(
                raw,
                project.param,
                options,
                max_trials=max_trials,
                on_trial=_on_trial,
                prototype_first=prototype_first,
                prototype_all=prototype_all,
                prototype_fill=prototype_fill,
            )
        except ParamError as e:
            bar.close()
            click.echo(f"error: {e}", err=True)
            sys.exit(2)

    _report_param_result(project, result)
    return result.best.project


@click.command()
@click.option(
    "-p",
    "--project",
    "project_file_opt",
    type=click.Path(dir_okay=False, path_type=Path),
    required=True,
    help="Project file to solve.",
)
@click.option(
    "-o",
    "--output",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help="Path to write the cutting plan PDF (default: <project>.pdf next to PROJECT_FILE).",
)
@click.option(
    "--csv",
    "csv_path",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help=(
        "Also write a per-part CSV cut list to this path "
        "(one row per placement, plus tail rows for any unplaced parts)."
    ),
)
@click.option(
    "--dxf",
    "dxf_path",
    type=click.Path(file_okay=True, dir_okay=True, path_type=Path),
    default=None,
    help=(
        "Also write one DXF per sheet under this path "
        "(directory by default; a *.dxf path is used as a filename prefix). "
        "Layers: SHEET, TRIM, PARTS, LABELS. Units: mm."
    ),
)
@click.option(
    "--time-budget",
    "--deep-budget",
    "time_budget_cli",
    type=click.FloatRange(min=0),
    default=None,
    help=(
        "Solver time budget in seconds for the PackingSolver engine (anytime "
        "tree search; it reaches its best in well under a second on most jobs, "
        "so a couple of seconds is plenty). Overrides [options].deep_budget. "
        "(--deep-budget is a deprecated alias.)"
    ),
)
@click.option(
    "--prototype",
    "prototype_first",
    is_flag=True,
    default=False,
    help=(
        "Compatibility flag: assemblies marked 'prototype = true' are "
        "automatically packed first. Warns if no assemblies are marked."
    ),
)
@click.option(
    "--prototype-all",
    is_flag=True,
    default=False,
    help="Prototype every assembly, ignoring 'prototype' in the TOML. Implies --prototype.",
)
@click.option(
    "--prototype-fill/--no-prototype-fill",
    "prototype_fill",
    default=True,
    show_default=True,
    help=(
        "Fill gaps on the prototype sheets with other parts (densest), or keep "
        "them to prototype parts only so cutting just those sheets gives one "
        "test build."
    ),
)
@click.option(
    "--optimize-params",
    "optimize_params_flag",
    is_flag=True,
    default=False,
    help=(
        "Grid-search the [param.*] dimensions using the selected sheets or cost "
        "objective, then solve at those "
        "values. No-op-with-error if no [param.*] blocks are defined."
    ),
)
@click.option(
    "--param-trials",
    "param_trials",
    type=click.IntRange(min=1),
    default=2000,
    show_default=True,
    help=(
        "Maximum number of param combinations to evaluate. The full grid "
        "(product of each param's min..max by step) must not exceed this; a "
        "larger grid is rejected so coverage is never silently truncated."
    ),
)
@click.option(
    "-v",
    "--verbose",
    is_flag=True,
    default=False,
    help="Show solver warnings and per-sheet statistics.",
)
@click.version_option(__version__, package_name="cutnest")
def main(
    project_file_opt: Path,
    output: Path | None,
    csv_path: Path | None,
    dxf_path: Path | None,
    time_budget_cli: float | None,
    prototype_first: bool,
    prototype_all: bool,
    prototype_fill: bool,
    optimize_params_flag: bool,
    param_trials: int,
    verbose: bool,
) -> None:
    """Solve the cut list described by --project."""
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.WARNING,
        format="%(levelname)s: %(message)s",
    )

    resolved_project_file = project_file_opt

    try:
        project = load_project(resolved_project_file)
    except ProjectError as e:
        click.echo(str(e), err=True)
        sys.exit(2)

    # Solver time budget: CLI flag wins over [options].deep_budget.
    budget = time_budget_cli if time_budget_cli is not None else project.options.deep_budget
    options = project.options.model_copy(update={"deep_budget": budget})
    if prototype_all:
        prototype_first = True
        project = with_all_prototypes(project)
    elif any(asm.enabled and asm.prototype for asm in project.assembly.values()):
        prototype_first = True

    if optimize_params_flag:
        if not project.param:
            click.echo(
                "error: --optimize-params needs at least one [param.<id>] block",
                err=True,
            )
            sys.exit(2)
        project = _optimize_project_params(
            resolved_project_file,
            project,
            options,
            max_trials=param_trials,
            prototype_first=prototype_first,
            prototype_all=prototype_all,
            prototype_fill=prototype_fill,
        )

    plan = expand(project)

    pool = pool_for(options.cut_method)
    if not pool:
        click.echo(
            f"error: no packing engine for cut_method {options.cut_method!r}",
            err=True,
        )
        sys.exit(2)
    strategy = pool[0]
    if not strategy.available():
        click.echo(
            "error: the PackingSolver binary was not found. Build and install "
            "it locally with `cutnest-install-packsolver` (requires git, cmake, "
            "and a C++ toolchain). It installs into ~/.local/share/cutnest/bin/ "
            "so every CutNest entry point on the machine picks it up, "
            "regardless of which Python environment ran the install. "
            "Alternatively, point $CUTNEST_PACKINGSOLVER_BIN at an existing "
            "PackingSolver binary directory.",
            err=True,
        )
        sys.exit(2)

    if prototype_first:
        proto_ids = frozenset(
            aid for aid, asm in project.assembly.items() if asm.enabled and asm.prototype
        )
        if not proto_ids:
            click.echo(
                "warning: --prototype has no effect: no assemblies have 'prototype = true'",
                err=True,
            )
    strategy = prepare_strategy(
        strategy,
        project,
        options,
        prototype_first=prototype_first,
        prototype_fill=prototype_fill,
    )

    solution = strategy.solve(plan, options)

    out_path = output if output is not None else resolved_project_file.with_suffix(".pdf")
    render_pdf(solution, project, out_path)

    if csv_path is not None:
        write_csv(solution, project, csv_path)
        click.echo(f"wrote {csv_path}")

    if dxf_path is not None:
        dxf_files = write_dxf(solution, project, dxf_path)
        for p in dxf_files:
            click.echo(f"wrote {p}")

    is_guillotine = options.cut_method == "guillotine"
    units = project.project.units
    stats = solution.stats(stocks=project.stock)
    click.echo(_dim("wrote ") + str(out_path))
    click.echo()
    click.echo(_head("result"))
    if units != "mm":
        _stat("units:", units)
    _stat("strategy:", str(stats["strategy"]), value_fg="green", bold=True)
    _stat("sheets used:", str(stats["sheets_used"]), bold=True)
    for stock_id, count in sorted(solution.extra_stock.items()):
        used = solution.sheets_per_stock()[stock_id]
        available = project.stock[stock_id].quantity
        _stat(f"short {stock_id}:", f"{count} sheet(s) ({used}/{available} used)")
    _stat("parts placed:", str(stats["parts_placed"]))
    _stat(
        "parts unplaced:",
        str(stats["parts_unplaced"]),
        value_fg="red" if stats["parts_unplaced"] else None,
    )
    _stat("overall yield:", f"{stats['total_yield'] * 100:.1f}%")
    offcut_ids = project.offcut_ids
    if offcut_ids:
        used = sum(1 for s in solution.sheets if s.stock_id in offcut_ids)
        available = sum(project.stock[i].quantity for i in offcut_ids)
        _stat("offcuts used:", f"{used} of {available} reclaimed piece(s)")
    if stats.get("total_cost") is not None:
        stock_cost = stats["total_cost"]
        _stat("stock cost:", f"{stock_cost:.2f}")
        savings = reusable_cost_savings(solution, project.stock, project.options)
        if savings is not None:
            _stat(
                "effective cost:",
                _good(f"{stock_cost - savings:.2f}") + _dim("  (after reusable offcuts)"),
            )

    # Cut-tree metrics: only for guillotine layouts.
    if is_guillotine:
        cut_metrics = estimate_manual_cut_metrics(solution.sheets, kerf=project.options.kerf)
        _stat("job settings:", f"{cut_metrics.job_settings} unique")
        _stat("sheet settings:", str(cut_metrics.settings_per_sheet))
        _stat("total cuts:", str(cut_metrics.cuts))

        min_side = project.options.min_reusable_side
        max_side = project.options.max_reusable_side
        per_sheet = largest_offcut_per_sheet(solution.sheets, min_side=min_side, max_side=max_side)
        best = max(
            ((sheet, region) for sheet, region in per_sheet if region is not None),
            key=lambda pair: pair[1].area,
            default=None,
        )
        if best is not None:
            sheet, region = best
            _stat(
                "largest offcut:",
                f"{fmt_dims(region.length, region.width, units)} "
                + _dim(
                    f"(ratio {region.aspect_ratio:.2f}, sheet {sheet.index + 1}, {sheet.stock_id})"
                ),
            )

        if min_side > 0:
            reusable = [
                r
                for _, regions in recoverable_offcuts_per_sheet(
                    solution.sheets, min_side=min_side, max_side=max_side
                )
                for r in regions
            ]
            total_area = sum(r.area for r in reusable)
            if max_side is not None:
                bounds = f"{fmt_length(min_side, units)}-{fmt_length(max_side, units)}"
            else:
                bounds = f">= {fmt_length(min_side, units)}"
            _stat(
                "reusable scrap:",
                f"{len(reusable)} piece(s), {fmt_area(total_area, units)} total "
                + _dim(f"(short side {bounds} {length_suffix(units)})"),
            )

            fit = part_fit_count(solution, project, project.options)
            _stat("part fit count:", f"{fit}" + _dim("  (templates x recoverable offcuts)"))

    # Edge-banding BOM (independent of cut method): linear meters + cost per band.
    bands = banding_bom(solution, project.banding)
    if bands:
        total_band_cost = 0.0
        priced = False
        for b in bands:
            run = f"{b.meters * FEET_PER_METER:.2f} ft" if units == "inch" else f"{b.meters:.2f} m"
            line = run
            if b.cost is not None:
                line += _dim(f"  ({b.cost:.2f})")
                total_band_cost += b.cost
                priced = True
            _stat(f"band {b.name or b.band_id}:", line)
        if priced:
            _stat("banding cost:", f"{total_band_cost:.2f}")

    if verbose:
        for sheet in solution.sheets:
            click.echo(
                f"    {sheet.stock_id} #{sheet.index + 1}: "
                f"{len(sheet.placements)} parts, "
                f"yield {sheet.yield_fraction * 100:.1f}%"
            )

    if solution.unplaced:
        click.echo(
            click.style(
                f"warning: {len(solution.unplaced)} part(s) could not be placed",
                fg="red",
            ),
            err=True,
        )
        sys.exit(1)


if __name__ == "__main__":
    main()
