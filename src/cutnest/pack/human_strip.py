"""Experimental repeat-first strip layouts for manual guillotine cutting."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Literal

from cutnest.expand import PartInstance, Plan
from cutnest.model import Options, Stock
from cutnest.pack.base import Placement, Sheet, Solution, lock_rotation

_EPS = 1e-6
_ROW_ORDERS: tuple[Literal["wide", "narrow", "repeat"], ...] = (
    "wide",
    "narrow",
    "repeat",
)


@dataclass(frozen=True)
class _Piece:
    instance: PartInstance
    rotated: bool
    length: float
    width: float
    order: int


@dataclass
class _Strip:
    height: float
    frequency: int
    first_order: int
    pieces: list[tuple[_Piece, float]] = field(default_factory=list)
    used_length: float = 0.0


@dataclass
class _SheetRows:
    strips: list[_Strip] = field(default_factory=list)
    used_width: float = 0.0


def human_strip_candidates(plan: Plan, options: Options) -> tuple[Solution, ...]:
    """Generate a small set of repeated-width strip layouts.

    The prototype deliberately supports only one fresh sheet size per
    material. It packs equal-width parts into lengthwise strips, then stacks
    those strips across sheets. It does not replace the primary optimizer.
    """
    if (
        options.cut_method != "guillotine"
        or options.cut_stages != 3
        or options.first_cut != "any"
        or not plan.by_material
    ):
        return ()
    if any(
        len(plan.stocks_by_material.get(material, ())) != 1
        or plan.stocks_by_material[material][0].is_offcut
        for material in plan.by_material
    ):
        return ()

    candidates: list[Solution] = []
    seen: set[tuple[object, ...]] = set()
    rotations = (False, True) if options.allow_rotation else (False,)
    orientation_modes: list[tuple[float | None, bool]] = [(None, rotated) for rotated in rotations]
    for dimension in _target_dimensions(plan):
        orientation_modes.extend((dimension, rotated) for rotated in rotations)
    for target_dimension, rotated in orientation_modes:
        for row_order in _ROW_ORDERS:
            candidate = _pack(plan, options, rotated, row_order, target_dimension)
            signature = _signature(candidate)
            if signature not in seen:
                seen.add(signature)
                candidates.append(candidate)
    return tuple(candidates)


def _pack(
    plan: Plan,
    options: Options,
    rotated: bool,
    row_order: Literal["wide", "narrow", "repeat"],
    target_dimension: float | None,
) -> Solution:
    all_sheets: list[Sheet] = []
    for material, instances in plan.by_material.items():
        stock = plan.stocks_by_material[material][0]
        all_sheets.extend(
            _pack_material(
                instances,
                stock,
                options,
                rotated,
                row_order,
                target_dimension,
            )
        )

    placed = {id(placement.instance) for sheet in all_sheets for placement in sheet.placements}
    unplaced = tuple(instance for instance in plan.instances if id(instance) not in placed)
    return Solution(strategy="human-strip", sheets=tuple(all_sheets), unplaced=unplaced)


def _pack_material(
    instances: tuple[PartInstance, ...],
    stock: Stock,
    options: Options,
    rotate_unlocked: bool,
    row_order: Literal["wide", "narrow", "repeat"],
    target_dimension: float | None,
) -> list[Sheet]:
    usable_length = stock.length - 2 * options.trim_edge
    usable_width = stock.width - 2 * options.trim_edge
    gap = options.kerf + options.part_spacing
    if usable_length <= 0 or usable_width <= 0:
        return []

    groups: dict[float, list[_Piece]] = {}
    for order, instance in enumerate(instances):
        required_rotation = lock_rotation(instance, stock.grain)
        piece_rotated = _choose_rotation(
            instance,
            options,
            rotate_unlocked,
            target_dimension,
            required_rotation,
            usable_length,
            usable_width,
        )
        piece_length = instance.width if piece_rotated else instance.length
        piece_width = instance.length if piece_rotated else instance.width
        if piece_length > usable_length + _EPS or piece_width > usable_width + _EPS:
            continue
        key = round(piece_width, 6)
        groups.setdefault(key, []).append(
            _Piece(instance, piece_rotated, piece_length, piece_width, order)
        )

    strips: list[_Strip] = []
    for key in sorted(groups, reverse=True):
        strips.extend(_pack_equal_width(groups[key], key, usable_length, gap))

    if row_order == "wide":
        strips.sort(key=lambda strip: (-strip.height, -strip.used_length, strip.first_order))
    elif row_order == "narrow":
        strips.sort(key=lambda strip: (strip.height, -strip.used_length, strip.first_order))
    else:
        strips.sort(
            key=lambda strip: (
                -strip.frequency,
                -strip.height,
                -strip.used_length,
                strip.first_order,
            )
        )

    sheet_rows: list[_SheetRows] = []
    for strip in strips:
        target = next(
            (
                rows
                for rows in sheet_rows
                if rows.used_width + (gap if rows.strips else 0) + strip.height
                <= usable_width + _EPS
            ),
            None,
        )
        if target is None:
            if len(sheet_rows) >= stock.quantity:
                continue
            target = _SheetRows()
            sheet_rows.append(target)
        if target.strips:
            target.used_width += gap
        target.strips.append(strip)
        target.used_width += strip.height

    sheets: list[Sheet] = []
    for sheet_index, rows in enumerate(sheet_rows):
        placements: list[Placement] = []
        y = 0.0
        for strip_index, strip in enumerate(rows.strips):
            if strip_index:
                y += gap
            for piece, relative_x in strip.pieces:
                placements.append(
                    Placement(
                        instance=piece.instance,
                        x=relative_x,
                        y=y,
                        length=piece.length,
                        width=piece.width,
                        rotated=piece.rotated,
                    )
                )
            y += strip.height
        sheets.append(
            Sheet(
                stock_id=stock.id,
                index=sheet_index,
                length=usable_length,
                width=usable_width,
                placements=tuple(placements),
                trim_edge=options.trim_edge,
            )
        )
    return sheets


def _choose_rotation(
    instance: PartInstance,
    options: Options,
    fallback: bool,
    target_dimension: float | None,
    required: bool | None,
    usable_length: float,
    usable_width: float,
) -> bool:
    if required is not None:
        return required
    rotations = (False, True) if options.allow_rotation else (False,)
    if target_dimension is not None:
        for rotated in rotations:
            width = instance.length if rotated else instance.width
            length = instance.width if rotated else instance.length
            if (
                round(width, 6) == target_dimension
                and length <= usable_length + _EPS
                and width <= usable_width + _EPS
            ):
                return rotated
    if fallback in rotations:
        return fallback
    return rotations[0]


def _target_dimensions(plan: Plan) -> tuple[float, ...]:
    frequencies: Counter[float] = Counter()
    for instance in plan.instances:
        frequencies[round(instance.length, 6)] += 1
        frequencies[round(instance.width, 6)] += 1
    if not frequencies:
        return ()
    most_repeated = min(frequencies, key=lambda dimension: (-frequencies[dimension], dimension))
    return tuple(dict.fromkeys((most_repeated, min(frequencies), max(frequencies))))


def _pack_equal_width(
    pieces: list[_Piece], dimension: float, length_capacity: float, gap: float
) -> list[_Strip]:
    strips: list[_Strip] = []
    for piece in sorted(pieces, key=lambda item: (-item.length, item.order)):
        if piece.length > length_capacity + _EPS:
            continue
        strip = next(
            (
                candidate
                for candidate in strips
                if candidate.used_length + (gap if candidate.pieces else 0) + piece.length
                <= length_capacity + _EPS
            ),
            None,
        )
        if strip is None:
            strip = _Strip(piece.width, len(pieces), piece.order)
            strips.append(strip)
        if strip.pieces:
            strip.used_length += gap
        strip.pieces.append((piece, strip.used_length))
        strip.used_length += piece.length
        strip.height = max(strip.height, piece.width)
    return strips


def _signature(solution: Solution) -> tuple[object, ...]:
    return (
        *(
            (
                sheet.stock_id,
                tuple(
                    sorted(
                        (
                            id(placement.instance),
                            placement.x,
                            placement.y,
                            placement.length,
                            placement.width,
                            placement.rotated,
                        )
                        for placement in sheet.placements
                    )
                ),
            )
            for sheet in solution.sheets
        ),
        ("unplaced", tuple(sorted(id(instance) for instance in solution.unplaced))),
    )
