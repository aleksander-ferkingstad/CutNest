"""Click-based command-line entry point."""

from __future__ import annotations

import logging
import sys
from pathlib import Path

import click

from cutnest import __version__
from cutnest.expand import expand
from cutnest.export.csv import write_csv
from cutnest.export.dxf import write_dxf
from cutnest.loader import ProjectError, load_project
from cutnest.pack.base import Strategy
from cutnest.pack.cut_tree import (
    count_cuts_per_sheet,
    largest_offcut_per_sheet,
    recoverable_offcuts_per_sheet,
)
from cutnest.pack.metrics import (
    lex_rank_key,
    part_fit_count,
)
from cutnest.pack.registry import (
    get_strategy,
    implemented_strategies,
    strategies_for,
)
from cutnest.render.pdf import render_pdf

_STRATEGY_CHOICES = implemented_strategies()


@click.command()
@click.argument(
    "project_file",
    type=click.Path(dir_okay=False, path_type=Path),
    default=Path("cutlist.toml"),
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
    "--force-strategy",
    "force_strategy",
    type=click.Choice(_STRATEGY_CHOICES),
    default=None,
    hidden=True,
    help=(
        "Benchmarking only: skip the lex-rank picker and pin a single strategy. "
        f"One of: {', '.join(_STRATEGY_CHOICES)}."
    ),
)
@click.option(
    "--orsat-budget",
    "orsat_budget_cli",
    type=click.FloatRange(min=0),
    default=None,
    help=(
        "Add the CP-SAT (orsat) strategy with this per-stock time budget "
        "in seconds. Default 0 (orsat disabled). Requires the cutnest[orsat] "
        "extra. Overrides [options].orsat_budget when set."
    ),
)
@click.option(
    "--orsat-no-warm-start",
    "orsat_no_warm_start",
    is_flag=True,
    default=False,
    hidden=True,
    help=(
        "Debug only: skip the cuts warm-start when running orsat. Useful for "
        "verifying CP-SAT's answer is independent of the heuristic; strictly "
        "worse than warm-started orsat at any finite time budget."
    ),
)
@click.option(
    "--debug-pdfs",
    "debug_pdfs",
    is_flag=True,
    default=False,
    hidden=True,
    help=(
        "Debug only: also render one PDF per losing strategy next to the "
        "winner's output, named <stem>.<strategy>.pdf. No-op when a single "
        "strategy was pinned via --force-strategy or [options].optimizer."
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
    project_file: Path,
    output: Path | None,
    test_fit: bool,
    csv_path: Path | None,
    dxf_path: Path | None,
    force_strategy: str | None,
    orsat_budget_cli: float | None,
    orsat_no_warm_start: bool,
    debug_pdfs: bool,
    verbose: bool,
) -> None:
    """Solve the cut list described in PROJECT_FILE (default ./cutlist.toml)."""
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.WARNING,
        format="%(levelname)s: %(message)s",
    )

    try:
        project = load_project(project_file)
    except ProjectError as e:
        click.echo(str(e), err=True)
        sys.exit(2)

    plan = expand(project, test_fit=test_fit)

    # Effective orsat budget: CLI flag wins over [options].orsat_budget.
    # Then inject back into options so OrsatStrategy.solve() sees the
    # right value.
    effective_budget = (
        orsat_budget_cli if orsat_budget_cli is not None else project.options.orsat_budget
    )
    options = project.options.model_copy(update={"orsat_budget": effective_budget})

    # Decide which strategies to run. A ``--force-strategy`` flag or the
    # deprecated ``[options].optimizer`` pin both skip the lex rank and
    # use a single named strategy; otherwise we run every strategy
    # implemented for the project's ``cut_method`` and rank the
    # resulting solutions. Orsat is added on top of the heuristic
    # candidates only when its budget is positive.
    pinned = force_strategy or options.optimizer
    if pinned is not None:
        try:
            candidates: list[Strategy] = [get_strategy(pinned)]
        except ValueError as e:
            click.echo(f"error: {e}", err=True)
            sys.exit(2)
        if pinned == "orsat" and orsat_no_warm_start:
            candidates[0].warm_start = False  # pyright: ignore[reportAttributeAccessIssue]
    else:
        candidates = list(strategies_for(options.cut_method))
        if not candidates:
            click.echo(
                f"error: no strategies implemented for cut_method {options.cut_method!r}",
                err=True,
            )
            sys.exit(2)
        if effective_budget > 0:
            try:
                orsat = get_strategy("orsat")
            except ValueError:
                click.echo(
                    "error: --orsat-budget requires the ortools extra "
                    "(install with `uv tool install cutnest[orsat]`).",
                    err=True,
                )
                sys.exit(2)
            if orsat_no_warm_start:
                orsat.warm_start = False  # pyright: ignore[reportAttributeAccessIssue]
            candidates.append(orsat)

    # Run every candidate, then rank by (sheets, -fit_count, -largest_area):
    # fewer sheets first, then more part-template fits in recoverable
    # scrap, then bigger single reusable offcut. Python's stable sort
    # preserves the registry's preferred-first order on ties.
    ranked = [(strat, strat.solve(plan, options)) for strat in candidates]
    ranked.sort(key=lambda pair: lex_rank_key(pair[1], project, options))
    _, solution = ranked[0]

    out_path = output if output is not None else project_file.with_suffix(".pdf")
    render_pdf(solution, project, out_path)

    if csv_path is not None:
        write_csv(solution, project, csv_path)
        click.echo(f"wrote {csv_path}")

    if dxf_path is not None:
        dxf_files = write_dxf(solution, project, dxf_path)
        for p in dxf_files:
            click.echo(f"wrote {p}")

    # Debug fan-out: render the losing candidates next to the winner so
    # they can be diffed visually. Naturally a no-op when only one
    # candidate ran (pinned), since ``ranked[1:]`` is empty. Suffix
    # keeps the winner at the user-requested path so non-debug callers
    # see no surprises.
    if debug_pdfs:
        for loser_strat, loser_solution in ranked[1:]:
            loser_path = out_path.with_stem(f"{out_path.stem}.{loser_strat.name}")
            render_pdf(loser_solution, project, loser_path)
            click.echo(f"wrote {loser_path}")

    stats = solution.stats(stocks=project.stock)
    click.echo(f"wrote {out_path}")
    click.echo(f"  strategy:       {stats['strategy']}")
    click.echo(f"  sheets used:    {stats['sheets_used']}")
    click.echo(f"  parts placed:   {stats['parts_placed']}")
    click.echo(f"  parts unplaced: {stats['parts_unplaced']}")
    click.echo(f"  overall yield:  {stats['total_yield'] * 100:.1f}%")
    if stats.get("total_cost") is not None:
        click.echo(f"  total cost:     {stats['total_cost']:.2f}")

    # Total saw passes across all sheets, computed from the guillotine
    # cut tree. Complements the yield % with a workflow-cost signal:
    # same yield + fewer cuts = faster, safer job at the saw. Pass
    # the project's kerf so the count discounts kerf-thin sliver
    # peels that don't represent extra physical passes.
    cuts_total = sum(c for _, c in count_cuts_per_sheet(solution.sheets, kerf=project.options.kerf))
    click.echo(f"  total cuts:     {cuts_total}")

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
        click.echo(
            f"  largest offcut: {region.length:.0f} x {region.width:.0f} mm "
            f"(ratio {region.aspect_ratio:.2f}, sheet {sheet.index + 1}, "
            f"{sheet.stock_id})"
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
        bounds = f"{min_side:.0f}-{max_side:.0f}" if max_side is not None else f">= {min_side:.0f}"
        click.echo(
            f"  reusable scrap: {len(reusable)} piece(s), "
            f"{total_area_m2:.2f} m^2 total "
            f"(short side {bounds} mm)"
        )

        # Companion shape-fit signal: how many of the project's part
        # shapes could be cut from those leftovers. Same gating as the
        # area roll-up above -- at the 0 default the count would be
        # dominated by kerf-sliver noise and tell the user nothing.
        fit = part_fit_count(solution, project, project.options)
        click.echo(f"  part fit count: {fit}  (templates x recoverable offcuts)")

    # If more than one strategy ran, expose the full ranking so the
    # user can see how close the runner-up came. Helpful for debugging
    # "why did it pick this one?" and for spotting when one strategy
    # is silently dominating the suite. The tuple is the same one the
    # sort used: sheets / fit_count / largest_reusable_area_mm^2.
    if len(ranked) > 1:
        click.echo("  strategy ranking (sheets / fit / largest_reusable):")
        for i, (strat, sol) in enumerate(ranked):
            sheets_n, neg_fit, neg_area = lex_rank_key(sol, project, project.options)
            marker = "*" if i == 0 else " "
            click.echo(f"   {marker} {strat.name}: {sheets_n} / {-neg_fit} / {-neg_area:.0f} mm^2")

    if verbose:
        for sheet in solution.sheets:
            click.echo(
                f"    {sheet.stock_id} #{sheet.index + 1}: "
                f"{len(sheet.placements)} parts, "
                f"yield {sheet.yield_fraction * 100:.1f}%"
            )

    if solution.unplaced:
        click.echo(f"warning: {len(solution.unplaced)} part(s) could not be placed", err=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
