"""Render a `Solution` to a multi-page PDF cutting plan."""

from __future__ import annotations

from pathlib import Path

from matplotlib.backends.backend_pdf import PdfPages
from matplotlib.figure import Figure
from matplotlib.patches import Rectangle

from cutnest.model import Project
from cutnest.pack.base import Sheet, Solution

# A4 landscape in inches (297 x 210 mm).
A4_LANDSCAPE = (11.69, 8.27)

# Page margins as a fraction of the figure: [left, bottom, width, height].
_SHEET_AXES_RECT = (0.05, 0.10, 0.90, 0.80)


def render_pdf(solution: Solution, project: Project, out_path: str | Path) -> Path:
    """Write a printable cutting plan to `out_path` and return the resolved path."""
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)

    with PdfPages(out) as pdf:
        for sheet in solution.sheets:
            fig = Figure(figsize=A4_LANDSCAPE)
            _draw_sheet(fig, project, sheet)
            pdf.savefig(fig)
        fig = Figure(figsize=A4_LANDSCAPE)
        _draw_summary(fig, project, solution)
        pdf.savefig(fig)

    return out


def _draw_sheet(fig: Figure, project: Project, sheet: Sheet) -> None:
    ax = fig.add_axes(_SHEET_AXES_RECT)
    ax.set_aspect("equal", adjustable="box")
    ax.set_xlim(0, sheet.length)
    ax.set_ylim(sheet.width, 0)  # origin at top-left, like a CAD drawing
    ax.set_xticks([])
    ax.set_yticks([])
    for spine in ax.spines.values():
        spine.set_visible(False)

    ax.add_patch(
        Rectangle(
            (0, 0),
            sheet.length,
            sheet.width,
            fill=False,
            linewidth=1.5,
            edgecolor="black",
        )
    )

    for placement in sheet.placements:
        _draw_placement(ax, placement)

    title = f"{project.project.name}  —  sheet {sheet.index + 1}  ({sheet.stock_id})"
    fig.suptitle(title, fontsize=14, y=0.965)

    scale = _figure_scale(fig, sheet)
    footer = (
        f"{sheet.length:.0f} x {sheet.width:.0f} mm   |   "
        f"{len(sheet.placements)} parts placed   |   "
        f"yield {sheet.yield_fraction * 100:.1f}%   |   "
        f"scale ~1:{scale:.0f} on A4 landscape"
    )
    fig.text(0.5, 0.04, footer, ha="center", fontsize=9)


def _draw_placement(ax, placement) -> None:
    ax.add_patch(
        Rectangle(
            (placement.x, placement.y),
            placement.length,
            placement.width,
            facecolor="#cfe2f3",
            edgecolor="#1f3a5f",
            linewidth=0.6,
        )
    )

    inst = placement.instance
    label = inst.part_name
    if inst.part_id is not None:
        label = f"#{inst.part_id} {label}"

    cx = placement.x + placement.length / 2
    cy = placement.y + placement.width / 2
    # Font size that fits in the smaller dimension of the placement. The
    # constants are tuned for sheets ~2.4 m wide rendered on A4.
    short_side = min(placement.length, placement.width)
    font_size = max(4.0, min(9.0, short_side * 0.04))
    ax.text(cx, cy, label, ha="center", va="center", fontsize=font_size)

    dims = f"{placement.part_length:.0f} x {placement.part_width:.0f}"
    if placement.rotated:
        dims += "  (R)"
    ax.text(
        placement.x + 5,
        placement.y + 5,
        dims,
        ha="left",
        va="top",
        fontsize=max(3.5, font_size - 2),
        color="#444",
    )


def _figure_scale(fig: Figure, sheet: Sheet) -> float:
    """Approximate denominator of the print scale (1:N)."""
    fig_w_in, fig_h_in = fig.get_size_inches()
    draw_w_mm = fig_w_in * _SHEET_AXES_RECT[2] * 25.4
    draw_h_mm = fig_h_in * _SHEET_AXES_RECT[3] * 25.4
    return max(sheet.length / draw_w_mm, sheet.width / draw_h_mm)


def _draw_summary(fig: Figure, project: Project, solution: Solution) -> None:
    stats = solution.stats()
    by_stock: dict[str, dict[str, float]] = {}
    for sheet in solution.sheets:
        agg = by_stock.setdefault(
            sheet.stock_id, {"sheets": 0.0, "used": 0.0, "total": 0.0, "parts": 0.0}
        )
        agg["sheets"] += 1
        agg["used"] += sheet.used_area
        agg["total"] += sheet.total_area
        agg["parts"] += len(sheet.placements)

    fig.suptitle(f"{project.project.name}  —  summary", fontsize=16, y=0.95)

    lines = [
        f"Strategy:        {stats['strategy']}",
        f"Sheets used:     {stats['sheets_used']}",
        f"Parts placed:    {stats['parts_placed']}",
        f"Parts unplaced:  {stats['parts_unplaced']}",
        f"Overall yield:   {stats['total_yield'] * 100:.1f}%",
        "",
        "By stock:",
    ]
    for stock_id, agg in by_stock.items():
        yld = (agg["used"] / agg["total"] * 100) if agg["total"] else 0.0
        available = project.stock[stock_id].quantity
        lines.append(
            f"  {stock_id:<20} sheets {int(agg['sheets'])}/{available}   "
            f"parts {int(agg['parts'])}   yield {yld:.1f}%"
        )

    fig.text(
        0.08,
        0.85,
        "\n".join(lines),
        ha="left",
        va="top",
        family="monospace",
        fontsize=11,
    )
