"""Render a `Solution` to a multi-page PDF cutting plan."""

from __future__ import annotations

import colorsys
import textwrap
from collections import Counter
from pathlib import Path

from matplotlib.backends.backend_pdf import PdfPages
from matplotlib.figure import Figure
from matplotlib.patches import Rectangle

from cutnest.expand import PartInstance
from cutnest.model import Project
from cutnest.pack.base import Sheet, Solution
from cutnest.pack.cut_metrics import (
    ManualCutMetrics,
    ManualSettingBatch,
    ManualSettingSheet,
    estimate_manual_cut_metrics,
)
from cutnest.pack.cut_tree import (
    CutBranch,
    CutNode,
    NonGuillotinableError,
    build_cut_tree,
    count_cuts,
    largest_offcut_per_sheet,
    recoverable_offcuts_per_sheet,
)
from cutnest.pack.metrics import reusable_cost_savings, reusable_value, total_reusable_offcut_area
from cutnest.units import fmt_area, fmt_precise_length

# A4 landscape in inches (297 x 210 mm).
A4_LANDSCAPE = (11.69, 8.27)

# Page margins as a fraction of the figure: [left, bottom, width, height].
_SHEET_AXES_RECT = (0.05, 0.10, 0.90, 0.80)
# On-screen variant: no suptitle/footer text (the GUI shows those natively as
# crisp captions), so the drawing claims almost the whole figure.
_SHEET_SCREEN_RECT = (0.03, 0.03, 0.94, 0.94)

# Per-assembly fill palette. Quiet pastels so the dark navy part edges
# and the red kerf strips still dominate the visual; deliberately no
# red shade so the eye can always reserve red == saw cut. First entry
# is the historical part fill (light blue), keeping single-assembly
# projects visually identical to before this change.
_ASSEMBLY_PALETTE: tuple[str, ...] = (
    "#cfe2f3",  # light blue
    "#d9ead3",  # light green
    "#fce5cd",  # light peach
    "#ead1dc",  # light pink
    "#fff2cc",  # light yellow
    "#d9d2e9",  # light lavender
    "#c9daf8",  # light steel blue
    "#e6e6e6",  # light gray (cycle / overflow)
)
_PART_FILL_DEFAULT = _ASSEMBLY_PALETTE[0]
_PART_EDGE_COLOR = "#1f3a5f"  # uniform dark navy for visual consistency

# Saturated, deliberately non-pastel colours for edge-banding stripes (distinct
# from the quiet part fills). Keyed by band id via a stable hash.
_BAND_PALETTE: tuple[str, ...] = ("#e69138", "#6aa84f", "#674ea7", "#45818e", "#a64d79")
# Part-frame edge -> placement-rectangle edge, for unrotated and 90°-rotated
# placements. The exact side under rotation depends on cut direction (not
# modelled); the marked edge still follows the part's length/width axis.
_EDGE_TO_PAGE: dict[bool, dict[str, str]] = {
    False: {"top": "top", "bottom": "bottom", "left": "left", "right": "right"},
    True: {"top": "left", "bottom": "right", "left": "bottom", "right": "top"},
}


def _band_color(band_id: str) -> str:
    return _BAND_PALETTE[sum(map(ord, band_id)) % len(_BAND_PALETTE)]


def _draw_band_mark(
    ax, x0: float, y0: float, length: float, width: float, band, rotated: bool
) -> None:
    """Draw a coloured stripe on the placement edge that carries ``band``."""
    page_edge = _EDGE_TO_PAGE[rotated][band.edge]
    x1, y1 = x0 + length, y0 + width
    segments = {
        "top": ((x0, y0), (x1, y0)),
        "bottom": ((x0, y1), (x1, y1)),
        "left": ((x0, y0), (x0, y1)),
        "right": ((x1, y0), (x1, y1)),
    }
    (ax_, ay_), (bx_, by_) = segments[page_edge]
    ax.plot(
        [ax_, bx_],
        [ay_, by_],
        color=_band_color(band.band_id),
        linewidth=2.5,
        solid_capstyle="butt",
        zorder=5,
    )


def _gradient_shades(base_hex: str, n: int) -> list[str]:
    """Return n hex shades, lightest first, sharing the hue/saturation of base_hex.

    Lightness sweeps 0.93 → 0.65 so copy 0 is noticeably lighter than
    the last copy while all shades stay readable with dark text.
    """
    if n <= 1:
        return [base_hex]
    r = int(base_hex[1:3], 16) / 255.0
    g = int(base_hex[3:5], 16) / 255.0
    b = int(base_hex[5:7], 16) / 255.0
    h, _l, s = colorsys.rgb_to_hls(r, g, b)
    shades = []
    for i in range(n):
        t = i / (n - 1)
        lightness = 0.93 - t * 0.28  # 0.93 (lightest) → 0.65 (darkest)
        nr, ng, nb = colorsys.hls_to_rgb(h, lightness, s)
        shades.append(f"#{round(nr * 255):02x}{round(ng * 255):02x}{round(nb * 255):02x}")
    return shades


def _assembly_letter_map(project: Project) -> dict[str, str]:
    """Map each assembly_id to a single uppercase letter (A, B, C …).

    Used as a compact assembly identifier in part labels — short enough
    to fit even in small rectangles. Wraps after Z (rare for cabinetry).
    """
    return {aid: chr(ord("A") + i % 26) for i, aid in enumerate(project.assembly.keys())}


def part_label(
    inst: PartInstance,
    letter_map: dict[str, str],
    prototype_ids: frozenset[str] = frozenset(),
) -> str:
    """The compact identifier shared by the drawing and its dimension table."""
    is_proto = inst.assembly_id in prototype_ids and inst.assembly_index == 0
    letter = letter_map.get(inst.assembly_id, "?")
    return f"{'P' if is_proto else ''}{letter}{inst.part_id if inst.part_id is not None else ''}"


def _assembly_color_map(project: Project) -> dict[tuple[str, int], str]:
    """Map (assembly_id, assembly_index) → hex fill colour.

    Each assembly gets a palette hue; each copy index gets a lightness
    shade from light (index 0) to slightly darker (last copy). Single
    assembly with single copy maps to the default fill so no special
    case is needed downstream.
    """
    result: dict[tuple[str, int], str] = {}
    for i, (aid, asm) in enumerate(project.assembly.items()):
        base = _ASSEMBLY_PALETTE[i % len(_ASSEMBLY_PALETTE)]
        for idx, shade in enumerate(_gradient_shades(base, asm.quantity)):
            result[(aid, idx)] = shade
    return result


def render_figures(
    solution: Solution,
    project: Project,
    *,
    for_screen: bool = False,
    include_summary: bool = True,
) -> list[Figure]:
    """Build the cutting-plan figures: one per sheet, plus an optional summary.

    Shared by `render_pdf` (full print version) and the GUI. With
    ``for_screen=True`` the in-figure suptitle/footer are dropped (the GUI shows
    that text natively as crisp captions) and the drawing fills the figure.
    With ``include_summary=False`` the trailing summary page is omitted (the GUI
    surfaces those stats natively instead).
    """
    kerf = project.options.kerf
    color_map = _assembly_color_map(project)
    letter_map = _assembly_letter_map(project)
    prototype_ids = frozenset(aid for aid, asm in project.assembly.items() if asm.prototype)
    total_sheets = len(solution.sheets)
    try:
        cut_metrics = (
            estimate_manual_cut_metrics(solution.sheets, kerf=kerf)
            if project.options.cut_method == "guillotine"
            else None
        )
    except NonGuillotinableError:
        cut_metrics = None
    figures: list[Figure] = []
    for sheet_index, sheet in enumerate(solution.sheets):
        fig = Figure(figsize=A4_LANDSCAPE)
        _draw_sheet(
            fig,
            project,
            sheet,
            kerf=kerf,
            color_map=color_map,
            letter_map=letter_map,
            prototype_ids=prototype_ids,
            total_sheets=total_sheets,
            sheet_number=sheet_index + 1,
            for_screen=for_screen,
            setting_count=(
                cut_metrics.sheet_settings[sheet_index] if cut_metrics is not None else None
            ),
            show_manual_metrics=cut_metrics is not None,
        )
        figures.append(fig)
    if include_summary:
        summary = Figure(figsize=A4_LANDSCAPE)
        _draw_summary(summary, project, solution, color_map=color_map, cut_metrics=cut_metrics)
        figures.append(summary)
        if cut_metrics is not None and cut_metrics.setting_batches:
            figures.extend(_draw_setting_batches(project, cut_metrics))
        if not for_screen:
            figures.extend(_draw_small_part_reference(project, solution))
    return figures


def render_pdf(solution: Solution, project: Project, out_path: str | Path) -> Path:
    """Write a printable cutting plan to `out_path` and return the resolved path."""
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    with PdfPages(out) as pdf:
        for fig in render_figures(solution, project):
            pdf.savefig(fig)
    return out


def _draw_sheet(
    fig: Figure,
    project: Project,
    sheet: Sheet,
    *,
    kerf: float = 0.0,
    color_map: dict[tuple[str, int], str] | None = None,
    letter_map: dict[str, str] | None = None,
    prototype_ids: frozenset[str] = frozenset(),
    total_sheets: int | None = None,
    sheet_number: int | None = None,
    for_screen: bool = False,
    setting_count: int | None = None,
    show_manual_metrics: bool = True,
) -> None:
    ax = fig.add_axes(_SHEET_SCREEN_RECT if for_screen else _SHEET_AXES_RECT)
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
        _draw_placement(
            ax,
            placement,
            offset=trim,
            color_map=color_map,
            letter_map=letter_map,
            prototype_ids=prototype_ids,
            project=project,
        )

    # Guillotine cuts: walk the cut tree and draw each cut as a
    # kerf-wide strip in the saw-blade color. The strip's thickness
    # equals the actual kerf (in mm, to scale), so cuts visually consume
    # exactly the material they remove — no fixed display-units linewidth
    # that would look fat at 1:9 scale. This also subsumes the old
    # per-placement kerf bands: every saw pass shows up here, including
    # the cuts around isolated parts that the per-placement bands missed.
    # The recovered tree is not a verified workshop sequence. Per-cut markers
    # also collide when adjacent cuts sit kerf-apart.
    # A free (CNC / water / laser) layout is not cut with guillotine passes, so
    # we draw no cut strips and omit the cut count — even when the packing
    # happens to be guillotine-decomposable (uniform rectangular parts often
    # are). Gate on the requested cut method, not on whether a cut tree exists.
    cut_count: int | None = None
    if sheet.placements and project.options.cut_method == "guillotine":
        try:
            tree = build_cut_tree(sheet)
        except NonGuillotinableError:
            tree = None
        if tree is not None:
            _draw_cut_strips(ax, tree, offset=trim, kerf=kerf)
            cut_count = count_cuts(tree, kerf=kerf)
            if show_manual_metrics and setting_count is None:
                setting_count = estimate_manual_cut_metrics([sheet], kerf=kerf).job_settings

    # On-screen the GUI shows this title/footer text natively as crisp captions
    # (matplotlib text looks oversized once an A4 figure is downscaled into a
    # grid cell), so skip it here and let the drawing fill the figure.
    if not for_screen:
        _draw_sheet_annotations(
            fig,
            project,
            sheet,
            kerf=kerf,
            trim=trim,
            nominal_l=nominal_l,
            nominal_w=nominal_w,
            cut_count=cut_count,
            setting_count=setting_count,
            total_sheets=total_sheets,
            sheet_number=sheet_number,
        )


def _draw_sheet_annotations(
    fig: Figure,
    project: Project,
    sheet: Sheet,
    *,
    kerf: float,
    trim: float,
    nominal_l: float,
    nominal_w: float,
    cut_count: int | None,
    total_sheets: int | None,
    setting_count: int | None = None,
    sheet_number: int | None = None,
) -> None:
    """Title (top) and stats footer (bottom) for a printed sheet page."""
    # "sheet N of M" gives the cutter immediate context: which page
    # of the job they're holding, how many to go. Falls back to bare
    # "sheet N" when the total isn't known (e.g. someone calling
    # `_draw_sheet` directly in a test).
    number = sheet_number if sheet_number is not None else sheet.index + 1
    if total_sheets is not None:
        sheet_label = f"sheet {number} of {total_sheets}"
    else:
        sheet_label = f"sheet {number}"
    title = f"{project.project.name}  -  {sheet_label}  ({sheet.stock_id})"
    fig.suptitle(title, fontsize=14, y=0.965)

    scale = _figure_scale(fig, sheet)
    units = project.project.units
    suffix = "in" if units == "inch" else "mm"
    extras: list[str] = []
    if trim > 0:
        extras.append(f"trim {fmt_precise_length(trim, units)} {suffix}")
    if kerf > 0:
        extras.append(f"kerf {fmt_precise_length(kerf, units)} {suffix}")
    if project.options.part_spacing > 0:
        spacing = fmt_precise_length(project.options.part_spacing, units)
        extras.append(f"extra spacing {spacing} {suffix}")
    extras_suffix = ("   |   " + "   |   ".join(extras)) if extras else ""
    cuts_seg = f"{cut_count} inferred cuts   |   " if cut_count is not None else ""
    if setting_count is not None:
        cuts_seg += f"{setting_count} inferred dimensions   |   "
    footer = (
        f"{fmt_precise_length(nominal_l, units)} x {fmt_precise_length(nominal_w, units)} "
        f"{suffix}{extras_suffix}   |   {len(sheet.placements)} parts placed\n"
        f"{cuts_seg}"
        f"yield {sheet.yield_fraction * 100:.1f}%   |   "
        f"scale ~1:{scale:.0f} on A4 landscape"
    )
    fig.text(0.5, 0.045, footer, ha="center", va="center", fontsize=9)


def _draw_placement(
    ax,
    placement,
    *,
    offset: float = 0.0,
    color_map: dict[tuple[str, int], str] | None = None,
    letter_map: dict[str, str] | None = None,
    prototype_ids: frozenset[str] = frozenset(),
    project: Project | None = None,
) -> None:
    x0 = placement.x + offset
    y0 = placement.y + offset
    length = placement.length
    width = placement.width

    inst = placement.instance
    fill = _PART_FILL_DEFAULT
    if color_map:
        fill = color_map.get((inst.assembly_id, inst.assembly_index), fill)

    ax.add_patch(
        Rectangle(
            (x0, y0),
            length,
            width,
            facecolor=fill,
            edgecolor=_PART_EDGE_COLOR,
            linewidth=0.6,
        )
    )

    label = part_label(inst, letter_map or {}, prototype_ids)

    cx = x0 + length / 2
    cy = y0 + width / 2
    # Font size that fits in the smaller dimension of the placement. The
    # constants are tuned for sheets ~2.4 m wide rendered on A4.
    short_side = min(length, width)
    font_size = max(4.0, min(9.0, short_side * 0.04))
    ax.text(cx, cy, label, ha="center", va="center", fontsize=font_size)

    # Dimensions sit on the edges they describe so the cutter reads each
    # number against the side it belongs to — no mental decoding of an
    # "L x W" pair. Horizontal length goes along the top inside edge;
    # vertical width goes along the left inside edge, rotated 90° to
    # read bottom-to-top. The numbers are the placement's actual on-page
    # extents (so what you see is what you cut); the "(R)" marker still
    # communicates that the part is in its grain-rotated orientation.
    dim_font = max(3.5, min(7.0, short_side * 0.03))
    edge_inset = max(2.0, short_side * 0.04)  # grows with the part
    dim_color = "#555"
    units = project.project.units if project else "mm"

    ax.text(
        cx,
        y0 + edge_inset,
        fmt_precise_length(length, units),
        ha="center",
        va="top",
        fontsize=dim_font,
        color=dim_color,
    )
    ax.text(
        x0 + edge_inset,
        cy,
        fmt_precise_length(width, units),
        ha="center",
        va="bottom",
        rotation=90,
        rotation_mode="anchor",
        fontsize=dim_font,
        color=dim_color,
    )

    # Copy counter in the bottom-left corner: "1/5" = copy 1 of 5.
    # Only shown when the assembly has more than one copy so single-copy
    # projects don't get noisy "1/1" labels everywhere.
    total_copies = project.assembly[inst.assembly_id].quantity if project else 1
    if total_copies > 1:
        copy_label = f"{inst.assembly_index + 1}/{total_copies}"
        copy_font = max(3.0, dim_font - 1.0)
        ax.text(
            x0 + edge_inset,
            y0 + width - edge_inset,
            copy_label,
            ha="left",
            va="top",
            fontsize=copy_font,
            color="#666",
        )

    if placement.rotated:
        ax.text(
            x0 + length - edge_inset,
            y0 + width - edge_inset,
            "(R)",
            ha="right",
            va="bottom",
            fontsize=max(3.5, dim_font - 0.5),
            color="#888",
            style="italic",
        )

    # Grain arrow: a faint double-headed arrow showing the on-page grain
    # direction. Grain runs along the part's length for grain="length" and its
    # width for grain="width"; a 90° placement turns that axis, so the on-page
    # arrow is horizontal iff (grain=="length") differs from `rotated`.
    if inst.grain is not None and short_side > 40:
        horizontal = (inst.grain == "length") != placement.rotated
        half = (length if horizontal else width) * 0.18
        dx, dy = (half, 0.0) if horizontal else (0.0, half)
        ax.annotate(
            "",
            xy=(cx + dx, cy + dy),
            xytext=(cx - dx, cy - dy),
            arrowprops={"arrowstyle": "<->", "color": "#8aa0b0", "lw": 0.7},
        )

    # Band marks: a saturated stripe just inside each banded edge so the shop
    # sees which edges get tape. The part-frame edge follows a 90° rotation.
    for band in inst.banding:
        _draw_band_mark(ax, x0, y0, length, width, band, placement.rotated)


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


def _figure_scale(fig: Figure, sheet: Sheet) -> float:
    """Approximate denominator of the print scale (1:N)."""
    fig_w_in, fig_h_in = fig.get_size_inches()
    draw_w_mm = fig_w_in * _SHEET_AXES_RECT[2] * 25.4
    draw_h_mm = fig_h_in * _SHEET_AXES_RECT[3] * 25.4
    return max(sheet.nominal_length / draw_w_mm, sheet.nominal_width / draw_h_mm)


def _draw_summary(
    fig: Figure,
    project: Project,
    solution: Solution,
    *,
    color_map: dict[tuple[str, int], str] | None = None,
    cut_metrics: ManualCutMetrics | None = None,
) -> None:
    stats = solution.stats(stocks=project.stock)
    by_stock: dict[str, dict[str, float]] = {}
    for sheet in solution.sheets:
        agg = by_stock.setdefault(
            sheet.stock_id, {"sheets": 0.0, "used": 0.0, "total": 0.0, "parts": 0.0}
        )
        agg["sheets"] += 1
        agg["used"] += sheet.used_area
        agg["total"] += sheet.total_area
        agg["parts"] += len(sheet.placements)

    fig.suptitle(f"{project.project.name}  -  summary", fontsize=16, y=0.95)

    lines = [
        f"Strategy:        {stats['strategy']}",
        f"Sheets used:     {stats['sheets_used']}",
        f"Parts placed:    {stats['parts_placed']}",
        f"Parts unplaced:  {stats['parts_unplaced']}",
        f"Overall yield:   {stats['total_yield'] * 100:.1f}%",
    ]
    if project.options.cut_method == "guillotine":
        if cut_metrics is None:
            try:
                cut_metrics = estimate_manual_cut_metrics(
                    solution.sheets, kerf=project.options.kerf
                )
            except NonGuillotinableError:
                cut_metrics = None
        if cut_metrics is not None:
            lines += [
                f"Inferred dimensions: {cut_metrics.job_settings} distinct job-wide "
                "(not tool adjustments)",
                f"Inferred cuts:       {cut_metrics.cuts} (not a verified cutting sequence)",
            ]
    if stats.get("total_cost") is not None:
        stock_cost = stats["total_cost"]
        lines.append(f"Stock cost:      {stock_cost:.2f}")
        savings = reusable_cost_savings(solution, project.stock, project.options)
        if savings is not None:
            lines.append(f"Effective cost:  {stock_cost - savings:.2f}  (after reusable offcuts)")
    lines += [
        "",
        "By stock:",
    ]
    for stock_id, agg in by_stock.items():
        yld = (agg["used"] / agg["total"] * 100) if agg["total"] else 0.0
        available = project.stock[stock_id].quantity
        lines.append(
            f"  {stock_id:<20} sheets {int(agg['sheets'])}/{available}   "
            f"parts {int(agg['parts'])}   yield {yld:.1f}%"
            + (
                f"   SHORT {solution.extra_stock[stock_id]}"
                if stock_id in solution.extra_stock
                else ""
            )
        )

    # Largest recoverable offcut per sheet — the biggest single piece of
    # waste the cutter can save without re-stacking offcuts. Sheets that
    # are perfectly packed (or whose only offcuts fall outside the
    # `min_reusable_side` / `max_reusable_side` bounds) don't get a line.
    min_side = project.options.min_reusable_side
    max_side = project.options.max_reusable_side
    usable_area_mm2: float | None
    try:
        offcuts = [
            (sheet, region)
            for sheet, region in largest_offcut_per_sheet(
                solution.sheets, min_side=min_side, max_side=max_side
            )
            if region
        ]
        # Recoverable-material roll-up: the raw usable area above the
        # reusable threshold, and the shape-weighted estimate that the
        # ranker actually optimizes (thin/marginal pieces discounted). Both
        # in m^2; the weighted one is an "effective usable area".
        usable_area_mm2 = total_reusable_offcut_area(solution, project.options)
        usable_est_mm2 = reusable_value(solution, project.options)
        piece_count = sum(
            len(regions)
            for _, regions in recoverable_offcuts_per_sheet(
                solution.sheets, min_side=min_side, max_side=max_side
            )
        )
    except NonGuillotinableError:
        offcuts = []  # free / non-guillotine layout: no cut-tree offcut analysis
        usable_area_mm2 = None
    units = project.project.units
    if usable_area_mm2 is not None:
        if max_side is not None:
            bounds = f"{fmt_precise_length(min_side, units)}-{fmt_precise_length(max_side, units)}"
        else:
            bounds = f">= {fmt_precise_length(min_side, units)}"
        suffix = "in" if units == "inch" else "mm"
        lines.append("")
        lines.append(
            f"Reusable offcut: {fmt_area(usable_area_mm2, units)} in {piece_count} piece(s) "
            f"(short side {bounds} {suffix})"
        )
        lines.append(f"Est. usable:     {fmt_area(usable_est_mm2, units)}  (shape-weighted)")
    if offcuts:
        lines.append("")
        lines.append("Largest offcut per sheet:")
        # Right-align dimensions in a fixed column so the eye can scan
        # for the biggest piece quickly; aspect ratio sits in its own
        # column on the right (1.0 = square, larger = more sliver-like).
        sheet_numbers = {id(sheet): i for i, sheet in enumerate(solution.sheets, start=1)}
        for sheet, region in offcuts:
            tag = f"sheet {sheet_numbers[id(sheet)]} ({sheet.stock_id})"
            lines.append(
                f"  {tag:<28}  {fmt_precise_length(region.length, units)} x "
                f"{fmt_precise_length(region.width, units)} {suffix}   "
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

    if color_map:
        _draw_assembly_legend(fig, project, color_map, _assembly_letter_map(project))


def _draw_setting_batches(project: Project, cut_metrics: ManualCutMetrics) -> list[Figure]:
    """Render a reference index of repeat-stop dimensions grouped across sheets."""
    entries: list[tuple[ManualSettingBatch, list[str]]] = []
    units = project.project.units
    suffix = "in" if units == "inch" else "mm"
    letter_map = _assembly_letter_map(project)
    for batch in cut_metrics.setting_batches:
        dimension = fmt_precise_length(batch.dimension, units)
        refs = "; ".join(
            _format_setting_sheet(sheet, project, letter_map, include_dimensions=True)
            for sheet in batch.sheets
        )
        lines = textwrap.wrap(
            f"  {dimension:>8} {suffix}  |  {batch.slice_cuts:>3} "
            f"slice {'cut' if batch.slice_cuts == 1 else 'cuts'}  |  {refs}",
            width=108,
            subsequent_indent=" " * 16,
        )
        for start in range(0, len(lines), 20):
            chunk = lines[start : start + 20]
            if start:
                chunk = [
                    f"  {dimension} {suffix} | {batch.slice_cuts} slice "
                    f"{'cut' if batch.slice_cuts == 1 else 'cuts'} | continued",
                    *chunk,
                ]
            entries.append((batch, chunk))

    pages: list[list[tuple[ManualSettingBatch, list[str]]]] = []
    page: list[tuple[ManualSettingBatch, list[str]]] = []
    page_lines = 0
    last_axis: str | None = None
    for entry in entries:
        batch, wrapped = entry
        axis_heading = batch.axis != last_axis
        needed = len(wrapped) + int(axis_heading)
        if page and page_lines + needed > 26:
            pages.append(page)
            page = []
            page_lines = 0
            last_axis = None
            axis_heading = True
            needed = len(wrapped) + 1
        page.append(entry)
        page_lines += needed
        last_axis = batch.axis
    if page:
        pages.append(page)

    figures: list[Figure] = []
    for page_number, page_entries in enumerate(pages, start=1):
        fig = Figure(figsize=A4_LANDSCAPE)
        title = f"{project.project.name}  -  repeat-stop batches"
        if len(pages) > 1:
            title += f"  ({page_number}/{len(pages)})"
        fig.suptitle(title, fontsize=16, y=0.95)
        lines = [
            "Inferred spans may include kerf, gaps or intermediate blanks: "
            "NOT finished part sizes or stop settings.",
            "Bracketed sizes are actual part cut sizes in native orientation. "
            "Use the sheet dimensions for rotated parts.",
            "For example, an 83 mm span can reference an 80 mm part plus 3 mm kerf.",
            "This is a layout reference, not a cutting sequence or a list of "
            "dimensions to set on a stop.",
            "Prepare the required blanks before batching; references can include "
            "parts inside a larger blank.",
            "One-off dimensions still need measuring; slice cuts are inferred, "
            "not actual setup changes.",
            "Part labels and copy numbers match the sheet drawings; see the part key.",
            "",
        ]
        last_axis = None
        for batch, wrapped in page_entries:
            if batch.axis != last_axis:
                heading = (
                    "Length-axis cuts (vertical cut lines)"
                    if batch.axis == "x"
                    else "Width-axis cuts (horizontal cut lines)"
                )
                lines.extend(
                    (heading, "  Inferred span | Slice cuts | References [native cut size]")
                )
                last_axis = batch.axis
            lines.extend(wrapped)
        fig.text(
            0.06,
            0.88,
            "\n".join(lines),
            ha="left",
            va="top",
            family="monospace",
            fontsize=10,
        )
        figures.append(fig)
    key = Figure(figsize=A4_LANDSCAPE)
    key.suptitle(f"{project.project.name}  -  part key", fontsize=16, y=0.95)
    key_lines = [
        "The letter and part ID match labels in the sheet diagrams. "
        "P marks a prototype copy; copy numbers identify cabinet copies.",
        "",
    ]
    for assembly_id, assembly in project.assembly.items():
        if not assembly.enabled:
            continue
        letter = letter_map.get(assembly_id, "?")
        part_names = []
        for part in assembly.parts:
            label = f"{letter}{part.id if part.id is not None else ''}"
            labels = [f"P{label}"] if assembly.prototype else []
            if not assembly.prototype or assembly.quantity > 1:
                labels.append(label)
            part_names.append(f"{'/'.join(labels)} {part.name}")
        key_lines.extend(
            textwrap.wrap(
                f"[{letter}] {assembly_id}: {'; '.join(part_names)}",
                width=108,
                subsequent_indent="    ",
            )
        )
    key.text(
        0.06,
        0.88,
        "\n".join(key_lines),
        ha="left",
        va="top",
        family="monospace",
        fontsize=10,
    )
    return [key, *figures]


def _draw_small_part_reference(project: Project, solution: Solution) -> list[Figure]:
    units = project.project.units
    suffix = "in" if units == "inch" else "mm"
    letter_map = _assembly_letter_map(project)
    lines: list[str] = []
    for sheet_number, sheet in enumerate(solution.sheets, start=1):
        counts = Counter(
            (p.instance, p.length, p.width, p.rotated)
            for p in sheet.placements
            if min(p.length, p.width) < 100.0
        )
        for (instance, length, width, rotated), count in counts.items():
            reference = _format_setting_sheet(
                ManualSettingSheet(sheet_number, sheet.stock_id, (instance,) * count),
                project,
                letter_map,
            )
            horizontal = fmt_precise_length(length, units)
            vertical = fmt_precise_length(width, units)
            lines.extend(
                textwrap.wrap(
                    f"{reference} | H {horizontal} / V {vertical} {suffix}"
                    f"{' (R)' if rotated else ''} | {instance.part_name}",
                    width=108,
                    subsequent_indent="    ",
                )
            )
    figures: list[Figure] = []
    for start in range(0, len(lines), 28):
        fig = Figure(figsize=A4_LANDSCAPE)
        fig.suptitle(f"{project.project.name}  -  small-part dimensions", fontsize=16, y=0.95)
        heading = [
            "Parts narrower than 100 mm: readable dimensions for crowded sheet labels.",
            "H = horizontal / V = vertical, as drawn; (R) = rotated. Quantities and "
            "copy numbers match the drawings.",
            "Cut sizes include oversize and edge-banding allowances. This is a "
            "reference, not a cut order.",
            "",
        ]
        fig.text(
            0.06,
            0.88,
            "\n".join([*heading, *lines[start : start + 28]]),
            ha="left",
            va="top",
            family="monospace",
            fontsize=10,
        )
        figures.append(fig)
    return figures


def _format_setting_sheet(
    sheet: ManualSettingSheet,
    project: Project,
    letter_map: dict[str, str],
    *,
    include_dimensions: bool = False,
) -> str:
    counts: Counter[tuple[str, int, int | None, str, float, float]] = Counter()
    for instance in sheet.parts:
        counts[
            (
                instance.assembly_id,
                instance.assembly_index,
                instance.part_id,
                instance.part_name,
                instance.length,
                instance.width,
            )
        ] += 1

    part_refs: list[str] = []
    for (assembly_id, assembly_index, part_id, part_name, length, width), count in sorted(
        counts.items(), key=lambda item: (item[0][0], item[0][1], item[0][2] or 0, item[0][3])
    ):
        assembly = project.assembly[assembly_id]
        prototype_prefix = "P" if assembly.prototype and assembly_index == 0 else ""
        label = (
            f"{prototype_prefix}{letter_map.get(assembly_id, '?')}"
            f"{part_id if part_id is not None else ''}"
        )
        copy = f"({assembly_index + 1}/{assembly.quantity})" if assembly.quantity > 1 else ""
        ref = f"{label}{copy}"
        if part_id is None:
            ref += f" {part_name}"
        if count > 1:
            ref += f" x{count}"
        if include_dimensions:
            units = project.project.units
            suffix = "in" if units == "inch" else "mm"
            length_text = fmt_precise_length(length, units)
            width_text = fmt_precise_length(width, units)
            ref += f" [{length_text} x {width_text} {suffix}]"
        part_refs.append(ref)

    parts = ", ".join(part_refs) if part_refs else "see sheet diagram"
    return f"sheet {sheet.index} ({sheet.stock_id}): {parts}"


def _draw_assembly_legend(
    fig: Figure,
    project: Project,
    color_map: dict[tuple[str, int], str],
    letter_map: dict[str, str] | None = None,
) -> None:
    """Render a gradient-swatch legend: one row per assembly, one swatch per copy."""
    assemblies = [(aid, asm) for aid, asm in project.assembly.items() if asm.enabled]
    n = len(assemblies)
    row_h = 0.05
    legend_h = min(0.70, max(0.08, n * row_h + 0.08))
    legend_top = 0.85
    ax = fig.add_axes((0.62, legend_top - legend_h, 0.35, legend_h))
    ax.set_xlim(0, 1)
    ax.set_ylim(0, 1)
    ax.set_xticks([])
    ax.set_yticks([])
    for spine in ax.spines.values():
        spine.set_visible(False)

    ax.text(0.0, 1.0, "Assembly colours", ha="left", va="top", fontsize=12, weight="bold")

    swatch_h = 0.55 / max(n, 1)
    row_gap = 0.85 / max(n, 1)
    max_swatches = 8  # cap gradient strip width
    swatch_strip_w = 0.28
    y = 1.0 - 0.14
    prototype_ids = frozenset(aid for aid, asm in project.assembly.items() if asm.prototype)
    for aid, asm in assemblies:
        y_bot = y - swatch_h
        qty = asm.quantity
        n_shown = min(qty, max_swatches)
        sw = swatch_strip_w / n_shown
        for idx in range(n_shown):
            shade = color_map.get((aid, idx), _PART_FILL_DEFAULT)
            ax.add_patch(
                Rectangle(
                    (idx * sw, y_bot),
                    sw,
                    swatch_h,
                    facecolor=shade,
                    edgecolor=_PART_EDGE_COLOR,
                    linewidth=0.4,
                )
            )
        letter = (letter_map or {}).get(aid, "")
        letter_prefix = f"[{letter}] " if letter else ""
        proto_tag = " [P]" if aid in prototype_ids else ""
        qty_tag = f"  ×{qty}" if qty > 1 else ""  # noqa: RUF001 (deliberate display glyph)
        ax.text(
            swatch_strip_w + 0.03,
            y_bot + swatch_h / 2,
            f"{letter_prefix}{aid}{proto_tag}{qty_tag}",
            ha="left",
            va="center",
            fontsize=9,
            family="monospace",
        )
        y -= row_gap
