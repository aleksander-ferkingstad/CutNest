"""Click-based command-line entry point."""

from __future__ import annotations

import logging
import sys
import threading
import time
from pathlib import Path
from typing import cast

import click
from tqdm import tqdm

from cutnest import __version__
from cutnest.expand import expand
from cutnest.export.csv import write_csv
from cutnest.export.dxf import write_dxf
from cutnest.loader import ProjectError, load_project, load_raw
from cutnest.model import Objective, Options, Project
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
    reusable_cost_savings,
    reusable_value,
    total_cut_length_mm,
    total_cuts_count,
    total_operations_count,
)
from cutnest.pack.prototype import PrototypeFirstStrategy
from cutnest.pack.registry import (
    get_strategy,
    pool_for,
)
from cutnest.params import OptimizeResult, ParamError, optimize_params
from cutnest.render.pdf import render_pdf

# Strategy names that ``--debug-pdfs`` renders losing PDFs for. These
# are the hand-written / opt-in strategies whose relative performance
# the user usually wants to compare visually; the rect-* variants are
# a diverse ranking pool, not "canonical" choices.
_CANONICAL_STRATEGIES: frozenset[str] = frozenset({"cuts", "waste", "colgen"})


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
        _head("param optimization")
        + _dim(f"  (grid search, {result.grid_total} combinations)")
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
    with tqdm(
        total=None, desc="params searching…", unit="combo", leave=False
    ) as bar:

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
    "--deep-budget",
    "--orsat-budget",
    "deep_budget_cli",
    type=click.FloatRange(min=0),
    default=None,
    help=(
        "Run the column-generation deep optimizer (colgen) for up to this "
        "many seconds, warm-started from the heuristic layouts, and add its "
        "result (plus a proven sheet-count lower bound) to the ranking. A "
        "deep-optimize pass: minutes are fine for a hard job. Default 0 "
        "(off). Requires the cutnest[colgen] extra. Overrides "
        "[options].deep_budget when set. (--orsat-budget is a deprecated alias.)"
    ),
)
@click.option(
    "--objective",
    "objective_cli",
    type=click.Choice(["ease", "yield", "sequential"]),
    default=None,
    help=(
        "Optimization objective. 'ease' (default) = prefer fewer cuts / "
        "operations at the saw. 'yield' = prefer larger reusable offcuts. "
        "'sequential' = pack each assembly onto dedicated sheets in "
        "declaration order (cut A → assemble A → cut B → …); requires "
        "cut_method = 'guillotine'. Sheet count is always primary for "
        "ease/yield; sequential trades yield for workflow safety. "
        "Overrides [options].objective."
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
        "values. Each trial uses only the fast heuristic strategies, so the "
        "sweep stays quick regardless of --deep-budget; colgen (if a deep "
        "budget is set) runs once on the winning dimensions. No-op-with-error "
        "if no [param.*] blocks are defined."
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
    project_file_opt: Path,
    output: Path | None,
    test_fit: bool,
    csv_path: Path | None,
    dxf_path: Path | None,
    force_strategy: str | None,
    deep_budget_cli: float | None,
    objective_cli: str | None,
    prototype_first: bool,
    optimize_params_flag: bool,
    param_trials: int,
    debug_pdfs: bool,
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

    # Resolve the run options: CLI flags win over [options], then inject
    # back so the strategies and rank key see the effective values.
    effective_budget = (
        deep_budget_cli if deep_budget_cli is not None else project.options.deep_budget
    )
    effective_objective: Objective = (
        cast("Objective", objective_cli) if objective_cli is not None else project.options.objective
    )
    options = project.options.model_copy(
        update={"deep_budget": effective_budget, "objective": effective_objective}
    )

    # Parametric sweep (opt-in): pick the [param.*] dimensions that pack into
    # the fewest sheets, then solve normally at those values. Runs before
    # expand so the rest of the pipeline sees the resolved project.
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

    if effective_objective == "sequential" and options.cut_method != "guillotine":
        click.echo(
            "error: objective 'sequential' requires cut_method = 'guillotine'", err=True
        )
        sys.exit(2)

    # Decide which strategies to run. A ``--force-strategy`` flag skips
    # the ranking and pins a single named strategy (benchmarking only);
    # otherwise we run every strategy implemented for the project's
    # ``cut_method`` and rank the resulting solutions. The colgen deep
    # engine is added on top of the heuristic candidates only when its
    # budget is positive (and the objective isn't sequential).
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
        # The deep engine (colgen) is a two-stage *guillotine* solver, so it is
        # added only for guillotine jobs. On a 'free' job it would impose an
        # unnecessary guillotine constraint and -- worse -- its guillotine LP
        # bound would print as a "proven optimal" certificate that is false for
        # the free optimum. It is also skipped for the 'sequential' objective,
        # which deliberately trades sheet count for a cut-then-assemble workflow
        # that colgen (ranked on sheet count) would silently discard.
        if (
            effective_budget > 0
            and effective_objective != "sequential"
            and options.cut_method == "guillotine"
        ):
            try:
                candidates.append(get_strategy("colgen"))
            except ValueError:
                click.echo(
                    "error: --deep-budget requires the ortools extra "
                    "(install with `uv tool install cutnest[colgen]`).",
                    err=True,
                )
                sys.exit(2)

    # Prototype-first mode: wrap each candidate so phase 1 packs one copy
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
            candidates = [PrototypeFirstStrategy(s, proto_ids) for s in candidates]

    # Run every candidate, then rank by the objective's key. Sheet count
    # is always primary, so this never trades a sheet for the secondary
    # objective. ``ease`` prefers faster, less error-prone layouts at the
    # saw; ``yield`` swaps in the reusable-scrap signals. Python's stable
    # sort preserves the registry's preferred-first order on exact ties.
    # Free (non-guillotine / CNC) layouts have no cut tree, so the
    # cut-ease/scrap metrics don't apply -- rank them on sheets alone.
    is_guillotine = options.cut_method == "guillotine"
    key_fn = rank_key_for(effective_objective) if is_guillotine else free_rank_key
    # Run the fast heuristics first; then, if the colgen deep engine is in the
    # pool with a positive budget, run it in a background thread behind a timed
    # progress bar (it can run for seconds-to-minutes, so the main thread polls
    # the clock and redraws the bar every 0.25 s). colgen is warm-started from
    # the heuristic layouts and carries an LP lower-bound certificate. The
    # engine is detected by name so a prototype-wrapped colgen is still routed
    # to the timed bar rather than blocking the heuristic loop silently.
    def _is_deep(s: Strategy) -> bool:
        return effective_budget > 0 and s.name == "colgen"

    heuristic_candidates = [s for s in candidates if not _is_deep(s)]
    deep_candidate = next((s for s in candidates if _is_deep(s)), None)

    ranked: list[tuple[Strategy, Solution]] = []
    with tqdm(
        heuristic_candidates,
        desc="heuristics",
        unit="strategy",
        bar_format="{desc}  [{n}/{total}]",
        leave=False,
        disable=len(heuristic_candidates) <= 1,
    ) as hbar:
        for s in heuristic_candidates:
            hbar.set_description(f"{s.name}…")
            ranked.append((s, s.solve(plan, options)))
            hbar.update(1)
    # Placement first: a layout that places every part must beat one that
    # drops parts, even though the latter may use fewer sheets (an empty
    # 0-sheet solution would otherwise win the sheet-count key outright).
    ranked.sort(key=lambda pair: (len(pair[1].unplaced), key_fn(pair[1], project, options)))

    if deep_candidate is not None:
        total = max(1, round(effective_budget))
        bar: tqdm = tqdm(  # type: ignore[type-arg]
            total=total,
            desc=f"{deep_candidate.name}  searching…",
            unit="s",
            bar_format="{desc}  {bar} {n:.0f}/{total}s",
            leave=False,
        )
        result: list[Solution | None] = [None]
        error: list[Exception | None] = [None]

        def _run() -> None:
            # Solver failures (a missing extra, an ortools build error) must not
            # die unobserved in the worker thread; stash and surface after join.
            try:
                result[0] = deep_candidate.solve(plan, options)
            except Exception as exc:
                error[0] = exc

        t = threading.Thread(target=_run, daemon=True)
        t.start()
        t0 = time.monotonic()
        while t.is_alive():
            bar.n = min(time.monotonic() - t0, total)
            bar.refresh()
            time.sleep(0.25)
        t.join()
        bar.n = total
        bar.refresh()
        bar.close()

        if error[0] is not None:
            click.echo(
                f"error: deep optimizer ({deep_candidate.name}) failed: {error[0]}",
                err=True,
            )
            sys.exit(2)
        if result[0] is not None:
            ranked.append((deep_candidate, result[0]))
            ranked.sort(
                key=lambda pair: (len(pair[1].unplaced), key_fn(pair[1], project, options))
            )

    if not ranked:
        click.echo("error: no strategy produced a solution", err=True)
        sys.exit(2)
    _, solution = ranked[0]

    out_path = output if output is not None else resolved_project_file.with_suffix(".pdf")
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
    # empty. Limited to the canonical set (cuts/waste/colgen) because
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
    click.echo(_dim("wrote ") + str(out_path))
    click.echo()
    click.echo(_head("result"))
    _stat("strategy:", str(stats["strategy"]), value_fg="green", bold=True)
    _stat("sheets used:", str(stats["sheets_used"]), bold=True)
    # Sheet-count certificate from the column-generation engine (when it
    # ran): the LP lower bound proves how few sheets are possible. If the
    # chosen layout matches it, the plan is provably sheet-optimal; if not,
    # the gap is the most sheets that could still be saved. A gap survives
    # only because column generation already converged (no improving
    # pattern exists) -- closing it needs branch-and-price, not more time,
    # so we say so rather than let the line look like a premature stop.
    # Only certify when the winning layout places every part: the bound counts
    # sheets needed to place ALL parts, so it cannot certify a layout that drops
    # some (its sheet count would spuriously fall at or below the bound). colgen
    # withholds the bound for multi-stock-size materials, so a present bound is
    # already a valid global lower bound on sheet count.
    bounds = [sol.lower_bound for _, sol in ranked if sol.lower_bound is not None]
    if bounds and not solution.unplaced:
        best_lb = max(bounds)
        if stats["sheets_used"] <= best_lb:
            _stat("optimality:", f"proven optimal ({best_lb} sheets)", value_fg="green")
        else:
            gap = stats["sheets_used"] - best_lb
            _stat("optimality:", f"lower bound {best_lb} (gap {gap})", value_fg="yellow")
            click.echo(
                _dim(
                    f"                  {stats['sheets_used']} sheets found; "
                    f"{best_lb} not proven reachable by this engine "
                    "(needs branch-and-price, not more time)"
                )
            )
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
                    f"(ratio {region.aspect_ratio:.2f}, sheet {sheet.index + 1}, "
                    f"{sheet.stock_id})"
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

    # If more than one strategy ran, expose the full ranking so the
    # user can see how close the runner-up came and why this one won.
    # The pool is small (a handful of candidates), so every row is
    # shown; the column order tracks the active ``--objective`` so the
    # signals actually in use sit just after sheet count.
    if len(ranked) > 1:
        winner_strategy = ranked[0][0]

        def _rank_row(marker: str, name: str, metrics: str, *, won: bool) -> None:
            text = f"   {marker} {name}: {metrics}"
            click.echo(click.style(text, fg="green", bold=True) if won else _dim(text))

        click.echo()
        if not is_guillotine:
            # Free layouts: no cut-tree metrics, so rank on sheets only.
            click.echo(_head("  strategy ranking by sheets:"))
            for strat, sol in ranked:
                marker = "*" if strat is winner_strategy else " "
                _rank_row(marker, strat.name, str(sol.sheets_used), won=strat is winner_strategy)
        else:
            # Both objectives lead with sheets then the consolidation keys
            # (reusability-weighted offcut value, then largest single
            # offcut); they differ only in the tail.
            if effective_objective == "yield":
                click.echo(
                    _head("  strategy ranking by yield")
                    + _dim(" (sheets / reuse_value / largest_reusable / fit):")
                )
            else:
                click.echo(
                    _head("  strategy ranking by ease")
                    + _dim(
                        " (sheets / reuse_value / largest_reusable / operations / cuts / cut_len):"
                    )
                )
            for strat, sol in ranked:
                sheets_n = sol.sheets_used
                value = reusable_value(sol, project.options)
                area = largest_reusable_offcut_area(sol, project.options)
                marker = "*" if strat is winner_strategy else " "
                won = strat is winner_strategy
                if effective_objective == "yield":
                    fit = part_fit_count(sol, project, project.options)
                    metrics = f"{sheets_n} / {value:.0f} / {area:.0f} mm^2 / {fit}"
                else:
                    ops = total_operations_count(sol, project.options)
                    cuts = total_cuts_count(sol, project.options)
                    length = total_cut_length_mm(sol, project.options)
                    metrics = (
                        f"{sheets_n} / {value:.0f} / {area:.0f} mm^2 / "
                        f"{ops} / {cuts} / {length:.0f} mm"
                    )
                _rank_row(marker, strat.name, metrics, won=won)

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
