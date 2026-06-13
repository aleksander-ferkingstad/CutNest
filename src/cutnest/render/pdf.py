"""Render a `Solution` to a multi-page PDF cutting plan."""

from __future__ import annotations

from pathlib import Path

from matplotlib.backends.backend_pdf import PdfPages
from matplotlib.figure import Figure
from matplotlib.patches import Rectangle

from cutnest.model import Project
from cutnest.pack.base import Sheet, Solution
from cutnest.pack.cut_tree import (
    CutBranch,
    CutNode,
    Region,
    build_cut_tree,
    count_cuts,
    largest_offcut,
    largest_offcut_per_sheet,
)

# A4 landscape in inches (297 x 210 mm).
A4_LANDSCAPE = (11.69, 8.27)

# Page margins as a fraction of the figure: [left, bottom, width, height].
_SHEET_AXES_RECT = (0.05, 0.10, 0.90, 0.80)


def render_pdf(solution: Solution, project: Project, out_path: str | Path) -> Path:
    """Write a printable cutting plan to `out_path` and return the resolved path."""
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)

    kerf = project.options.kerf
    with PdfPages(out) as pdf:
        for sheet in solution.sheets:
            fig = Figure(figsize=A4_LANDSCAPE)
            _draw_sheet(fig, project, sheet, kerf=kerf)
            pdf.savefig(fig)
        fig = Figure(figsize=A4_LANDSCAPE)
        _draw_summary(fig, project, solution)
        pdf.savefig(fig)

    return out


def _draw_sheet(fig: Figure, project: Project, sheet: Sheet, *, kerf: float = 0.0) -> None:
    ax = fig.add_axes(_SHEET_AXES_RECT)
    ax.set_aspect("equal", adjustable="box")
    nominal_l = sheet.nominal_length
    nominal_w = sheet.nominal_width
    ax.set_xlim(0, nominal_l)
    ax.set_ylim(nominal_w, 0)  # origin at top-left, like a CAD drawing
    ax.set_xticks([])
    ax.set_yticks([])
    for spine in ax.spines.values():
        spine.set_visible(False)

    # Outer sheet rectangle at nominal stock dimensions.
    ax.add_patch(
        Rectangle(
            (0, 0),
            nominal_l,
            nominal_w,
            fill=False,
            linewidth=1.5,
            edgecolor="black",
        )
    )

    # Trim-edge band along all four sides (the squaring allowance the
    # user trims off before laying out the parts). Drawn as four strips
    # so the usable area in the middle stays clear of the band fill.
    trim = sheet.trim_edge
    if trim > 0:
        band_color = "#f1d6c0"  # warm light tan, easy to spot but quiet
        band_alpha = 0.55
        ax.add_patch(  # top
            Rectangle(
                (0, 0),
                nominal_l,
                trim,
                facecolor=band_color,
                edgecolor="none",
                alpha=band_alpha,
            )
        )
        ax.add_patch(  # bottom
            Rectangle(
                (0, nominal_w - trim),
                nominal_l,
                trim,
                facecolor=band_color,
                edgecolor="none",
                alpha=band_alpha,
            )
        )
        ax.add_patch(  # left
            Rectangle(
                (0, trim),
                trim,
                nominal_w - 2 * trim,
                facecolor=band_color,
                edgecolor="none",
                alpha=band_alpha,
            )
        )
        ax.add_patch(  # right
            Rectangle(
                (nominal_l - trim, trim),
                trim,
                nominal_w - 2 * trim,
                facecolor=band_color,
                edgecolor="none",
                alpha=band_alpha,
            )
        )

    for placement in sheet.placements:
        _draw_placement(ax, placement, offset=trim)

    # Guillotine cuts: walk the cut tree and draw each cut as a
    # kerf-wide strip in the saw-blade color. The strip's thickness
    # equals the actual kerf (in mm, to scale), so cuts visually consume
    # exactly the material they remove — no fixed display-units linewidth
    # that would look fat at 1:9 scale. This also subsumes the old
    # per-placement kerf bands: every saw pass shows up here, including
    # the cuts around isolated parts that the per-placement bands missed.
    # Numbering is intentionally omitted; cut order is intuitive enough
    # and per-cut markers collide when adjacent cuts sit kerf-apart. The
    # total count goes in the footer as a complexity indicator.
    cut_count = 0
    if sheet.placements:
        tree = build_cut_tree(sheet)
        _draw_cut_strips(ax, tree, offset=trim, kerf=kerf)
        cut_count = count_cuts(tree, kerf=kerf)
        # Highlight the largest reachable offcut on this sheet so the
        # cutter can see at a glance which piece is worth labelling and
        # adding to the scrap rack. Filter slivers below the user's
        # min_offcut_to_track threshold so the highlight never lands on
        # something too thin to actually reuse.
        offcut = largest_offcut(tree, min_side=project.options.min_offcut_to_track)
        if offcut is not None:
            _draw_offcut_highlight(ax, offcut, offset=trim)

    title = f"{project.project.name}  —  sheet {sheet.index + 1}  ({sheet.stock_id})"
    fig.suptitle(title, fontsize=14, y=0.965)

    scale = _figure_scale(fig, sheet)
    extras: list[str] = []
    if trim > 0:
        extras.append(f"trim {trim:.0f} mm")
    if kerf > 0:
        extras.append(f"kerf {kerf:.1f} mm")
    extras_suffix = ("   |   " + "   |   ".join(extras)) if extras else ""
    footer = (
        f"{nominal_l:.0f} x {nominal_w:.0f} mm{extras_suffix}   |   "
        f"{len(sheet.placements)} parts placed   |   "
        f"{cut_count} cuts   |   "
        f"yield {sheet.yield_fraction * 100:.1f}%   |   "
        f"scale ~1:{scale:.0f} on A4 landscape"
    )
    fig.text(0.5, 0.04, footer, ha="center", fontsize=9)


def _draw_placement(ax, placement, *, offset: float = 0.0) -> None:
    ax.add_patch(
        Rectangle(
            (placement.x + offset, placement.y + offset),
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

    cx = placement.x + offset + placement.length / 2
    cy = placement.y + offset + placement.width / 2
    # Font size that fits in the smaller dimension of the placement. The
    # constants are tuned for sheets ~2.4 m wide rendered on A4.
    short_side = min(placement.length, placement.width)
    font_size = max(4.0, min(9.0, short_side * 0.04))
    ax.text(cx, cy, label, ha="center", va="center", fontsize=font_size)

    dims = f"{placement.part_length:.0f} x {placement.part_width:.0f}"
    if placement.rotated:
        dims += "  (R)"
    ax.text(
        placement.x + offset + 5,
        placement.y + offset + 5,
        dims,
        ha="left",
        va="top",
        fontsize=max(3.5, font_size - 2),
        color="#444",
    )


# Cuts share the kerf color: a saw cut IS a kerf-wide strip of removed
# material. Same red as the old per-placement kerf bands so the visual
# vocabulary stays consistent.
_CUT_COLOR = "#d9534f"
_CUT_ALPHA = 0.55
# Fallback hairline width (display points) for the kerf=0 case, where a
# data-units strip would be invisible. Just enough to convey structure.
_CUT_HAIRLINE_WIDTH = 0.4
_CUT_HAIRLINE_ALPHA = 0.45


def _draw_cut_strips(ax, root: CutNode, *, offset: float, kerf: float) -> None:
    """Draw each guillotine cut as a kerf-wide strip.

    The strip is centered on the cut position so it represents the saw
    blade's actual footprint (material removed = kerf wide, centered on
    the cut line). When kerf is zero, falls back to a hairline so the
    cut structure remains visible.
    """
    half = kerf / 2.0

    def visit(node: CutNode) -> None:
        if not isinstance(node, CutBranch):
            return
        r = node.region
        if node.axis == "x":
            xc = r.x + node.position + offset
            y0 = r.y + offset
            length_along = r.width
            if kerf > 0:
                ax.add_patch(
                    Rectangle(
                        (xc - half, y0),
                        kerf,
                        length_along,
                        facecolor=_CUT_COLOR,
                        edgecolor="none",
                        alpha=_CUT_ALPHA,
                        zorder=3,
                    )
                )
            else:
                ax.plot(
                    [xc, xc],
                    [y0, y0 + length_along],
                    color=_CUT_COLOR,
                    alpha=_CUT_HAIRLINE_ALPHA,
                    linewidth=_CUT_HAIRLINE_WIDTH,
                    zorder=3,
                )
        else:  # axis == "y"
            yc = r.y + node.position + offset
            x0 = r.x + offset
            length_along = r.length
            if kerf > 0:
                ax.add_patch(
                    Rectangle(
                        (x0, yc - half),
                        length_along,
                        kerf,
                        facecolor=_CUT_COLOR,
                        edgecolor="none",
                        alpha=_CUT_ALPHA,
                        zorder=3,
                    )
                )
            else:
                ax.plot(
                    [x0, x0 + length_along],
                    [yc, yc],
                    color=_CUT_COLOR,
                    alpha=_CUT_HAIRLINE_ALPHA,
                    linewidth=_CUT_HAIRLINE_WIDTH,
                    zorder=3,
                )
        visit(node.first)
        visit(node.second)

    visit(root)


# Largest-offcut highlight: a dashed green frame on the sheet page so the
# cutter can spot the most useful scrap without reading the summary page.
# Green is chosen to contrast with both the blue parts and the red cuts
# without looking like another saw kerf.
_OFFCUT_COLOR = "#2e8b57"  # forest green
_OFFCUT_ALPHA = 0.9
_OFFCUT_LINEWIDTH = 1.2


def _draw_offcut_highlight(ax, region: Region, *, offset: float) -> None:
    """Outline ``region`` and label its dimensions inside the frame.

    Inset slightly from the offcut edge so the kerf strips drawn earlier
    stay visible at the boundary. Skipped silently for regions too small
    to fit the inset (which would only happen for sub-kerf offcuts the
    caller has already chosen not to filter).
    """
    inset = 1.5  # mm; keeps the dashed frame off the kerf strip
    x = region.x + offset + inset
    y = region.y + offset + inset
    length = region.length - 2 * inset
    width = region.width - 2 * inset
    if length <= 0 or width <= 0:
        return

    ax.add_patch(
        Rectangle(
            (x, y),
            length,
            width,
            fill=False,
            edgecolor=_OFFCUT_COLOR,
            linewidth=_OFFCUT_LINEWIDTH,
            linestyle="--",
            alpha=_OFFCUT_ALPHA,
            zorder=2,
        )
    )

    cx = region.x + offset + region.length / 2
    cy = region.y + offset + region.width / 2
    short_side = min(region.length, region.width)
    font_size = max(5.0, min(10.0, short_side * 0.035))
    label = f"offcut  {region.length:.0f} x {region.width:.0f} mm"
    ax.text(
        cx,
        cy,
        label,
        ha="center",
        va="center",
        fontsize=font_size,
        color=_OFFCUT_COLOR,
        weight="bold",
    )


def _figure_scale(fig: Figure, sheet: Sheet) -> float:
    """Approximate denominator of the print scale (1:N)."""
    fig_w_in, fig_h_in = fig.get_size_inches()
    draw_w_mm = fig_w_in * _SHEET_AXES_RECT[2] * 25.4
    draw_h_mm = fig_h_in * _SHEET_AXES_RECT[3] * 25.4
    return max(sheet.nominal_length / draw_w_mm, sheet.nominal_width / draw_h_mm)
    """Approximate denominator of the print scale (1:N)."""
    fig_w_in, fig_h_in = fig.get_size_inches()
    draw_w_mm = fig_w_in * _SHEET_AXES_RECT[2] * 25.4
    draw_h_mm = fig_h_in * _SHEET_AXES_RECT[3] * 25.4
    return max(sheet.nominal_length / draw_w_mm, sheet.nominal_width / draw_h_mm)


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

    # Largest recoverable offcut per sheet — the biggest single piece of
    # waste the cutter can save without re-stacking offcuts. Sheets that
    # are perfectly packed (or whose only offcuts are below
    # `min_offcut_to_track`) don't get a line.
    min_side = project.options.min_offcut_to_track
    offcuts = [
        (sheet, region)
        for sheet, region in largest_offcut_per_sheet(solution.sheets, min_side=min_side)
        if region
    ]
    if offcuts:
        lines.append("")
        lines.append("Largest offcut per sheet:")
        # Right-align dimensions in a fixed column so the eye can scan
        # for the biggest piece quickly; aspect ratio sits in its own
        # column on the right (1.0 = square, larger = more sliver-like).
        for sheet, region in offcuts:
            tag = f"sheet {sheet.index + 1} ({sheet.stock_id})"
            lines.append(
                f"  {tag:<28}  {region.length:>5.0f} x {region.width:>5.0f} mm   "
                f"ratio {region.aspect_ratio:>4.2f}"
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
