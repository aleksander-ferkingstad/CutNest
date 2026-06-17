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
from cutnest.pack.cut_tree import (
    count_cuts_per_sheet,
    largest_offcut_per_sheet,
    recoverable_offcuts_per_sheet,
)
from cutnest.pack.metrics import part_fit_count, reusable_cost_savings
from cutnest.pack.packsolver import available as packsolver_available
from cutnest.pack.prototype import PrototypeFirstStrategy
from cutnest.pack.registry import pool_for
from cutnest.params import OptimizeResult, ParamError, optimize_params
from cutnest.render.pdf import render_pdf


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
    """Print an aligned ``  label   value`` line with a dim label.

    The label (with its trailing pad) is dimmed; the value optionally coloured.
    Padding matches the historical 16-column label width so existing string
    assertions and shop-floor muscle memory hold.
    """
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
    _stat("baseline:", f"{result.nominal.sheets} sheets, {ny:.1f}% yield")
    if result.improved:
        saved = result.nominal.sheets - result.best.sheets
        if saved > 0:
            note = f"  (saved {saved} sheet{'s' if saved != 1 else ''})"
        else:
            note = "  (same sheets, less waste)"
        _stat("optimized:", f"{result.best.sheets} sheets, {by:.1f}% yield{note}", value_fg="green")
    else:
        click.echo("  " + _dim("no improvement: nominal dimensions already best (baseline kept)"))
    click.echo()


def _optimize_project_params(
    project_file: Path, project: Project, options: Options, *, max_trials: int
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
                raw, project.param, options, max_trials=max_trials, on_trial=_on_trial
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
    "--test-fit",
    is_flag=True,
    default=False,
    help="Lay out exactly one of each target assembly (prototype run).",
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
        "Prototype-first mode: pack one copy of each assembly that has "
        "'prototype = true' in the TOML onto the first sheets, then pack "
        "the rest normally. Lets you assemble and validate one of each "
        "type before committing to the full cut. No-op if no assemblies "
        "are marked prototype."
    ),
)
@click.option(
    "--optimize-params",
    "optimize_params_flag",
    is_flag=True,
    default=False,
    help=(
        "Grid-search the [param.*] dimensions for the layout that uses the "
        "fewest sheets (ties broken by least waste), then solve at those "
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
    test_fit: bool,
    csv_path: Path | None,
    dxf_path: Path | None,
    time_budget_cli: float | None,
    prototype_first: bool,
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

    # Parametric sweep (opt-in): pick the [param.*] dimensions that pack into
    # the fewest sheets, then solve at those values. Runs before expand so the
    # rest of the pipeline sees the resolved project.
    if optimize_params_flag:
        if not project.param:
            click.echo(
                "error: --optimize-params needs at least one [param.<id>] block",
                err=True,
            )
            sys.exit(2)
        project = _optimize_project_params(
            resolved_project_file, project, options, max_trials=param_trials
        )

    plan = expand(project, test_fit=test_fit)

    # One engine per cut constraint (PackingSolver). Free has no engine yet.
    pool = pool_for(options.cut_method)
    if not pool:
        click.echo(
            f"error: no packing engine for cut_method {options.cut_method!r} "
            "(free/CNC support via PackingSolver's rectangle solver is pending)",
            err=True,
        )
        sys.exit(2)
    strategy = pool[0]
    if strategy.name == "packsolver" and not packsolver_available():
        click.echo(
            "error: the PackingSolver binary was not found. Build and install "
            "it locally with `cutnest-install-packsolver` (requires git, cmake, "
            "and a C++ toolchain). It installs into ~/.local/share/cutnest/bin/ "
            "so every CutNest entry point on the machine picks it up, "
            "regardless of which Python environment ran the install. "
            "Alternatively, point $CUTNEST_PACKINGSOLVER_BIN at an existing "
            "`packingsolver_rectangleguillotine` binary.",
            err=True,
        )
        sys.exit(2)

    # Prototype-first mode: wrap so phase 1 packs one copy
    # of each prototype assembly onto dedicated sheets at the front, then
    # phase 2 packs the rest. Two-phase split is required because the
    # inner packer re-sorts parts on every beam step — instance ordering
    # alone cannot enforce early placement.
    if prototype_first:
        proto_ids = frozenset(aid for aid, asm in project.assembly.items() if asm.prototype)
        if not proto_ids:
            click.echo(
                "warning: --prototype has no effect: no assemblies have 'prototype = true'",
                err=True,
            )
        else:
            strategy = PrototypeFirstStrategy(strategy, proto_ids)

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
    stats = solution.stats(stocks=project.stock)
    click.echo(_dim("wrote ") + str(out_path))
    click.echo()
    click.echo(_head("result"))
    _stat("strategy:", str(stats["strategy"]), value_fg="green", bold=True)
    _stat("sheets used:", str(stats["sheets_used"]), bold=True)
    _stat("parts placed:", str(stats["parts_placed"]))
    _stat(
        "parts unplaced:",
        str(stats["parts_unplaced"]),
        value_fg="red" if stats["parts_unplaced"] else None,
    )
    _stat("overall yield:", f"{stats['total_yield'] * 100:.1f}%")
    if stats.get("total_cost") is not None:
        buy_cost = stats["total_cost"]
        _stat("buy cost:", f"{buy_cost:.2f}")
        savings = reusable_cost_savings(solution, project.stock, project.options)
        if savings is not None:
            _stat(
                "effective cost:",
                _good(f"{buy_cost - savings:.2f}") + _dim("  (after reusable offcuts)"),
            )

    # The remaining metrics are read off the guillotine cut tree, which a
    # free (non-guillotine / CNC) layout has no equivalent of -- so they're
    # printed only for the guillotine cut method.
    if is_guillotine:
        # Total saw passes across all sheets, computed from the guillotine
        # cut tree. Complements the yield % with a workflow-cost signal:
        # same yield + fewer cuts = faster, safer job at the saw. Pass
        # the project's kerf so the count discounts kerf-thin sliver
        # peels that don't represent extra physical passes.
        cuts_total = sum(
            c for _, c in count_cuts_per_sheet(solution.sheets, kerf=project.options.kerf)
        )
        _stat("total cuts:", str(cuts_total))

        # Largest recoverable offcut across the whole solution. Complements
        # the yield % with a usable-piece signal: same yield + bigger offcut
        # = more material the cutter can save. Filtered by the
        # `min_reusable_side` / `max_reusable_side` bounds so kerf slivers
        # and pieces too big to count as scrap don't appear here.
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
                f"{region.length:.0f} x {region.width:.0f} mm "
                + _dim(
                    f"(ratio {region.aspect_ratio:.2f}, sheet {sheet.index + 1}, {sheet.stock_id})"
                ),
            )

        # Reusable scrap roll-up across the whole solution. Two layouts with
        # the same overall yield can differ wildly in *recoverable* scrap:
        # one big square-ish piece per sheet beats many small fragments at
        # the offcut rack. Only printed when `min_reusable_side` is set,
        # because at the 0 default every kerf sliver counts as "recoverable"
        # and the number is meaningless.
        if min_side > 0:
            reusable = [
                r
                for _, regions in recoverable_offcuts_per_sheet(
                    solution.sheets, min_side=min_side, max_side=max_side
                )
                for r in regions
            ]
            total_area_m2 = sum(r.area for r in reusable) / 1e6
            bounds = (
                f"{min_side:.0f}-{max_side:.0f}" if max_side is not None else f">= {min_side:.0f}"
            )
            _stat(
                "reusable scrap:",
                f"{len(reusable)} piece(s), {total_area_m2:.2f} m^2 total "
                + _dim(f"(short side {bounds} mm)"),
            )

            # Companion shape-fit signal: how many of the project's part
            # shapes could be cut from those leftovers. Same gating as the
            # area roll-up above -- at the 0 default the count would be
            # dominated by kerf-sliver noise and tell the user nothing.
            fit = part_fit_count(solution, project, project.options)
            _stat("part fit count:", f"{fit}" + _dim("  (templates x recoverable offcuts)"))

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
