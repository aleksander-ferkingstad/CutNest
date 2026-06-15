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
    ease_rank_key,
    largest_reusable_offcut_area,
    lex_rank_key,
    part_fit_count,
    total_cut_length_mm,
    total_cuts_count,
    total_operations_count,
)
from cutnest.pack.registry import (
    get_strategy,
    strategies_for,
)
from cutnest.render.pdf import render_pdf

# Top-K rows shown in the ranking summary. The full pool can be ~95
# strategies (the rectpack guillotine family contributes most of
# them), so we cap the printed table at the first few and tell the
# user how many we elided. Tweakable here without touching anything
# else; tests assert against the header text, not the exact K.
_RANKING_PRINT_TOP_K = 4

# Strategy names that are *always* shown in the ranking table even if
# they fall outside the top-K, and that ``--debug-pdfs`` always
# renders. These are the hand-written / opt-in strategies whose
# relative performance the user almost always wants to see; the
# rectpack family is treated as a diverse ranking pool, not a list
# of "canonical" choices.
_CANONICAL_STRATEGIES: frozenset[str] = frozenset({"cuts", "waste", "orsat"})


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
        "Benchmarking only: skip the lex-rank picker and pin a single strategy. "
        "Accepts any name from ``implemented_strategies()`` -- the rectpack "
        "family alone contributes ~90 names so they're not enumerated here."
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
    "--rank-by",
    "rank_by",
    type=click.Choice(["default", "ease"]),
    default="default",
    help=(
        "How to break ties when strategies tie on sheets used. "
        "'default' = (sheets / fit / largest_reusable) -- prefer layouts "
        "that leave the most usable scrap. "
        "'ease' = (sheets / cuts / cut_length / fit / largest_reusable) -- "
        "prefer layouts that are quicker and less error-prone at the saw. "
        "Sheet count is always the primary key; this flag never trades "
        "material for cut-ease."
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
    rank_by: str,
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
            # ``click.Choice`` used to gate this with a generic 'invalid
            # choice' message; we now accept any string and validate
            # here so the help text doesn't have to enumerate ~95 names.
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

    # Run every candidate, then rank by the active key. Sheet count is
    # always primary, so this never trades material for tiebreaker
    # signals. The default key prefers usable scrap shape; ``--rank-by
    # ease`` swaps in (cuts, cut_length) ahead of the scrap signals
    # for operators who'd rather have a faster, less error-prone job
    # at the saw when sheet count is already tied. Python's stable
    # sort preserves the registry's preferred-first order on ties.
    key_fn = ease_rank_key if rank_by == "ease" else lex_rank_key
    ranked = [(strat, strat.solve(plan, options)) for strat in candidates]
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
    # is silently dominating the suite. All metrics are always shown
    # so cross-strategy comparison doesn't require a second run; the
    # column order tracks the active ``--rank-by`` so the tiebreakers
    # actually in use sit just after sheet count. With the rectpack
    # family the pool is large, so we cap the table at the first
    # ``_RANKING_PRINT_TOP_K`` rows and print a count for the rest.
    if len(ranked) > 1:
        if rank_by == "ease":
            click.echo(
                "  strategy ranking by ease "
                "(sheets / operations / cuts / cut_len / fit / largest_reusable):"
            )
        else:
            click.echo(
                "  strategy ranking "
                "(sheets / fit / largest_reusable / operations / cuts / cut_len):"
            )
        top_k = ranked[:_RANKING_PRINT_TOP_K]
        # Always append rows for canonical strategies that fell
        # outside the top-K, so the user can see how cuts/waste/orsat
        # compare even when the rectpack family dominates the head
        # of the list. Preserves original rank order in each group.
        top_k_names = {pair[0].name for pair in top_k}
        canonical_extras = [
            pair
            for pair in ranked
            if pair[0].name in _CANONICAL_STRATEGIES and pair[0].name not in top_k_names
        ]
        shown = top_k + canonical_extras
        hidden_count = len(ranked) - len(shown)
        winner_strategy = ranked[0][0]
        for strat, sol in shown:
            sheets_n = sol.sheets_used
            fit = part_fit_count(sol, project, project.options)
            area = largest_reusable_offcut_area(sol, project.options)
            ops = total_operations_count(sol, project.options)
            cuts = total_cuts_count(sol, project.options)
            length = total_cut_length_mm(sol, project.options)
            marker = "*" if strat is winner_strategy else " "
            if rank_by == "ease":
                click.echo(
                    f"   {marker} {strat.name}: "
                    f"{sheets_n} / {ops} / {cuts} / {length:.0f} mm / "
                    f"{fit} / {area:.0f} mm^2"
                )
            else:
                click.echo(
                    f"   {marker} {strat.name}: "
                    f"{sheets_n} / {fit} / {area:.0f} mm^2 / "
                    f"{ops} / {cuts} / {length:.0f} mm"
                )
        if hidden_count > 0:
            click.echo(f"   ... and {hidden_count} more candidate(s)")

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
