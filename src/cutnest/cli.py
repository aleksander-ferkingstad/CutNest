"""Click-based command-line entry point."""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from typing import cast

import click

from cutnest import __version__
from cutnest.expand import expand
from cutnest.export.csv import write_csv
from cutnest.export.dxf import write_dxf
from cutnest.loader import ProjectError, load_project
from cutnest.model import Objective
from cutnest.pack.base import Solution, Strategy
from cutnest.pack.cut_tree import (
    count_cuts_per_sheet,
    largest_offcut_per_sheet,
    recoverable_offcuts_per_sheet,
)
from cutnest.pack.metrics import (
    free_rank_key,
    largest_reusable_offcut_area,
    part_fit_count,
    rank_key_for,
    reusable_value,
    total_cut_length_mm,
    total_cuts_count,
    total_operations_count,
)
from cutnest.pack.registry import (
    get_strategy,
    pool_for,
)
from cutnest.render.pdf import render_pdf

# Strategy names that ``--debug-pdfs`` renders losing PDFs for. These
# are the hand-written / opt-in strategies whose relative performance
# the user usually wants to compare visually; the rect-* variants are
# a diverse ranking pool, not "canonical" choices.
_CANONICAL_STRATEGIES: frozenset[str] = frozenset({"cuts", "waste", "colgen", "orsat"})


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
    type=str,
    default=None,
    hidden=True,
    help=(
        "Benchmarking only: skip the ranking picker and pin a single strategy. "
        "Accepts any name from ``implemented_strategies()``."
    ),
)
@click.option(
    "--orsat-budget",
    "orsat_budget_cli",
    type=click.FloatRange(min=0),
    default=None,
    help=(
        "Run the column-generation deep optimizer for up to this many "
        "seconds per stock, warm-started from the cuts layout, and add its "
        "result (plus a proven sheet-count lower bound) to the ranking. A "
        "deep-optimize pass: minutes are fine for a hard job. Default 0 "
        "(off). Requires the cutnest[orsat] extra. Overrides "
        "[options].orsat_budget when set."
    ),
)
@click.option(
    "--objective",
    "objective_cli",
    type=click.Choice(["ease", "yield"]),
    default=None,
    help=(
        "Secondary optimization objective, applied after the primary key "
        "(sheets used). 'ease' = (sheets / operations / cuts / cut_length) -- "
        "prefer layouts that are quicker and less error-prone at the saw. "
        "'yield' = (sheets / fit / largest_reusable) -- prefer layouts that "
        "leave the most reusable material. Sheet count is always primary; "
        "this never trades a sheet for the secondary objective. Overrides "
        "[options].objective; default 'ease'."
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
        "strategy was pinned via --force-strategy."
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
    objective_cli: str | None,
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

    # Resolve the run options: CLI flags win over [options], then inject
    # back so the strategies and rank key see the effective values.
    effective_budget = (
        orsat_budget_cli if orsat_budget_cli is not None else project.options.orsat_budget
    )
    effective_objective: Objective = (
        cast("Objective", objective_cli) if objective_cli is not None else project.options.objective
    )
    options = project.options.model_copy(
        update={"orsat_budget": effective_budget, "objective": effective_objective}
    )

    # Decide which strategies to run. A ``--force-strategy`` flag skips
    # the ranking and pins a single named strategy (benchmarking only);
    # otherwise we run every strategy implemented for the project's
    # ``cut_method`` and rank the resulting solutions. Orsat is added on
    # top of the heuristic candidates only when its budget is positive.
    if force_strategy is not None:
        try:
            candidates: list[Strategy] = [get_strategy(force_strategy)]
        except ValueError as e:
            click.echo(f"error: {e}", err=True)
            sys.exit(2)
    else:
        candidates = list(pool_for(options.cut_method, effective_objective))
        if not candidates:
            click.echo(
                f"error: no strategies implemented for cut_method {options.cut_method!r}",
                err=True,
            )
            sys.exit(2)
        if effective_budget > 0:
            try:
                candidates.append(get_strategy("colgen"))
            except ValueError:
                click.echo(
                    "error: --orsat-budget requires the ortools extra "
                    "(install with `uv tool install cutnest[orsat]`).",
                    err=True,
                )
                sys.exit(2)

    # Run every candidate, then rank by the objective's key. Sheet count
    # is always primary, so this never trades a sheet for the secondary
    # objective. ``ease`` prefers faster, less error-prone layouts at the
    # saw; ``yield`` swaps in the reusable-scrap signals. Python's stable
    # sort preserves the registry's preferred-first order on exact ties.
    # Free (non-guillotine / CNC) layouts have no cut tree, so the
    # cut-ease/scrap metrics don't apply -- rank them on sheets alone.
    is_guillotine = options.cut_method == "guillotine"
    key_fn = rank_key_for(effective_objective) if is_guillotine else free_rank_key
    # The candidate pool is small and every heuristic strategy is fast;
    # the only potentially-slow one is colgen, which terminates on
    # convergence well inside its budget on real jobs. A progress bar over
    # this loop just flickered and vanished, so it was removed.
    ranked: list[tuple[Strategy, Solution]] = [
        (strat, strat.solve(plan, options)) for strat in candidates
    ]
    ranked.sort(key=lambda pair: key_fn(pair[1], project, options))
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

    # Debug fan-out: render the losing canonical candidates next to
    # the winner so they can be diffed visually. Naturally a no-op
    # when only one candidate ran (pinned), since ``ranked[1:]`` is
    # empty. Limited to the canonical set (cuts/waste/orsat) because
    # the rectpack family contributes ~90 losers, which would
    # explode debug-pdf output without much added insight. Suffix
    # keeps the winner at the user-requested path so non-debug
    # callers see no surprises.
    if debug_pdfs:
        for loser_strat, loser_solution in ranked[1:]:
            if loser_strat.name not in _CANONICAL_STRATEGIES:
                continue
            loser_path = out_path.with_stem(f"{out_path.stem}.{loser_strat.name}")
            render_pdf(loser_solution, project, loser_path)
            click.echo(f"wrote {loser_path}")

    stats = solution.stats(stocks=project.stock)
    click.echo(f"wrote {out_path}")
    click.echo(f"  strategy:       {stats['strategy']}")
    click.echo(f"  sheets used:    {stats['sheets_used']}")
    # Sheet-count certificate from the column-generation engine (when it
    # ran): the LP lower bound proves how few sheets are possible. If the
    # chosen layout matches it, the plan is provably sheet-optimal; if not,
    # the gap is the most sheets that could still be saved. A gap survives
    # only because column generation already converged (no improving
    # pattern exists) -- closing it needs branch-and-price, not more time,
    # so we say so rather than let the line look like a premature stop.
    bounds = [sol.lower_bound for _, sol in ranked if sol.lower_bound is not None]
    if bounds:
        best_lb = max(bounds)
        if stats["sheets_used"] <= best_lb:
            click.echo(f"  optimality:     proven optimal ({best_lb} sheets)")
        else:
            gap = stats["sheets_used"] - best_lb
            click.echo(f"  optimality:     lower bound {best_lb} (gap {gap})")
            click.echo(
                f"                  {stats['sheets_used']} sheets found; "
                f"{best_lb} not proven reachable by this engine "
                "(needs branch-and-price, not more time)"
            )
    click.echo(f"  parts placed:   {stats['parts_placed']}")
    click.echo(f"  parts unplaced: {stats['parts_unplaced']}")
    click.echo(f"  overall yield:  {stats['total_yield'] * 100:.1f}%")
    if stats.get("total_cost") is not None:
        click.echo(f"  total cost:     {stats['total_cost']:.2f}")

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
            bounds = (
                f"{min_side:.0f}-{max_side:.0f}" if max_side is not None else f">= {min_side:.0f}"
            )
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
    # user can see how close the runner-up came and why this one won.
    # The pool is small (a handful of candidates), so every row is
    # shown; the column order tracks the active ``--objective`` so the
    # signals actually in use sit just after sheet count.
    if len(ranked) > 1:
        winner_strategy = ranked[0][0]
        if not is_guillotine:
            # Free layouts: no cut-tree metrics, so rank on sheets only.
            click.echo("  strategy ranking by sheets:")
            for strat, sol in ranked:
                marker = "*" if strat is winner_strategy else " "
                click.echo(f"   {marker} {strat.name}: {sol.sheets_used}")
        else:
            # Both objectives lead with sheets then the consolidation keys
            # (reusability-weighted offcut value, then largest single
            # offcut); they differ only in the tail.
            if effective_objective == "yield":
                click.echo(
                    "  strategy ranking by yield (sheets / reuse_value / largest_reusable / fit):"
                )
            else:
                click.echo(
                    "  strategy ranking by ease "
                    "(sheets / reuse_value / largest_reusable / operations / cuts / cut_len):"
                )
            for strat, sol in ranked:
                sheets_n = sol.sheets_used
                value = reusable_value(sol, project.options)
                area = largest_reusable_offcut_area(sol, project.options)
                marker = "*" if strat is winner_strategy else " "
                if effective_objective == "yield":
                    fit = part_fit_count(sol, project, project.options)
                    click.echo(
                        f"   {marker} {strat.name}: "
                        f"{sheets_n} / {value:.0f} / {area:.0f} mm^2 / {fit}"
                    )
                else:
                    ops = total_operations_count(sol, project.options)
                    cuts = total_cuts_count(sol, project.options)
                    length = total_cut_length_mm(sol, project.options)
                    click.echo(
                        f"   {marker} {strat.name}: "
                        f"{sheets_n} / {value:.0f} / {area:.0f} mm^2 / "
                        f"{ops} / {cuts} / {length:.0f} mm"
                    )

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
