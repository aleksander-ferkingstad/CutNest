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
from cutnest.pack.cut_tree import (
    count_cuts_per_sheet,
    largest_offcut_per_sheet,
    recoverable_offcuts_per_sheet,
)
from cutnest.pack.registry import get_strategy, implemented_strategies
from cutnest.render.pdf import render_pdf

_OPTIMIZER_CHOICES = implemented_strategies()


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
    "--optimizer",
    type=click.Choice(_OPTIMIZER_CHOICES),
    default=None,
    help=(f"Override [options].optimizer for this run. One of: {', '.join(_OPTIMIZER_CHOICES)}."),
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
    optimizer: str | None,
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

    chosen = optimizer or project.options.optimizer
    try:
        strategy = get_strategy(chosen)
    except ValueError as e:
        click.echo(f"error: {e}", err=True)
        sys.exit(2)

    plan = expand(project, test_fit=test_fit)
    solution = strategy.solve(plan, project.options)

    out_path = output if output is not None else project_file.with_suffix(".pdf")
    render_pdf(solution, project, out_path)

    if csv_path is not None:
        write_csv(solution, project, csv_path)
        click.echo(f"wrote {csv_path}")

    if dxf_path is not None:
        dxf_files = write_dxf(solution, project, dxf_path)
        for p in dxf_files:
            click.echo(f"wrote {p}")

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
