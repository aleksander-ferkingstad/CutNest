"""Two-stage guillotine knapsack pricer for column generation.

Given dual prices for each part type (from the column-generation master in
:mod:`cutnest.pack.colgen`), this finds the highest-value *cutting pattern* for
one sheet -- a full two-stage shelf layout. That pattern, if its value exceeds
the sheet cost, is the new column the master needs.

The model is the nested knapsack that the two-stage structure begs for:

* a **strip** of a given height ``h`` is filled by an inner knapsack -- pack
  parts (each oriented so its y-extent is <= ``h``) left-to-right along the
  sheet length, maximizing the dual value carried; this gives ``V(h)``;
* the **sheet** is filled by an outer knapsack -- stack strips along the sheet
  width, maximizing total strip value.

Every pattern is therefore a strips-then-rips two-stage layout *by
construction*, so it is track-saw friendly exactly like
:mod:`cutnest.pack.cuts`; the engine cannot emit a deep guillotine layout.

Geometry is discretized to whole millimetres (``_SCALE``). Kerf is reserved
after every part and every strip (one trailing kerf is allowed back). The
discretization is **conservative**: part/strip extents and the kerf round
*up* (:func:`_ceil_i`) and sheet capacities round *down* (:func:`_floor_i`),
so any pattern the DP certifies as fitting also fits when laid out with the
parts' true (possibly fractional) dimensions in
:func:`cutnest.pack.colgen._pattern_to_column`. A naive round-to-nearest would
let a part whose extent rounds down overflow the sheet, or two strips whose
heights round down overlap vertically. Inputs are integer millimetres in
practice, where ceil/floor are exact no-ops.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from cutnest.model import Grain
from cutnest.pack.types import PartType

_SCALE = 1  # millimetre DP resolution
_EPS = 1e-9


def _ceil_i(value: float) -> int:
    """Round an item extent / kerf *up* to the DP grid (never under-reserve)."""
    return math.ceil(value * _SCALE - _EPS)


def _floor_i(value: float) -> int:
    """Round a sheet capacity *down* to the DP grid (never over-promise)."""
    return math.floor(value * _SCALE + _EPS)


@dataclass(frozen=True)
class Slot:
    """One part placed in a strip, in the orientation the pricer chose."""

    type_index: int
    along_x: float  # x-extent (length placed)
    along_y: float  # y-extent (width placed)
    rotated: bool


@dataclass(frozen=True)
class Strip:
    """A horizontal strip (stage-1 cut) holding left-to-right rips (stage-2)."""

    height: float
    slots: tuple[Slot, ...]


@dataclass(frozen=True)
class Pattern:
    """A full single-sheet two-stage layout = one master column."""

    strips: tuple[Strip, ...]

    def counts(self) -> dict[int, int]:
        """How many of each part type this pattern cuts (the column entries)."""
        out: dict[int, int] = {}
        for strip in self.strips:
            for slot in strip.slots:
                out[slot.type_index] = out.get(slot.type_index, 0) + 1
        return out


# (along_x, along_y, rotated) for one allowed placement of a type.
_Orientation = tuple[float, float, bool]


def orientations(
    ptype: PartType,
    *,
    allow_rotation: bool,
    respect_grain: bool,
    stock_grain: Grain | None,
) -> list[_Orientation]:
    """Allowed placements of ``ptype`` as ``(along_x, along_y, rotated)``.

    Honours grain locks (collapse to one orientation) and ``allow_rotation``;
    a square part collapses to one orientation. Mirrors the orientation rules
    in :func:`cutnest.pack.base.lock_rotation` / :mod:`cutnest.pack.cuts`.
    """
    base: _Orientation = (ptype.length, ptype.width, False)
    rotated: _Orientation = (ptype.width, ptype.length, True)
    if respect_grain and ptype.grain is not None:
        effective: Grain = stock_grain or "length"
        must_rotate = ptype.grain != effective
        return [rotated] if must_rotate else [base]
    if not allow_rotation or ptype.length == ptype.width:
        return [base]
    return [base, rotated]


@dataclass(frozen=True)
class _Item:
    """An inner-knapsack item: one type in one chosen orientation."""

    type_index: int
    x_cost: int  # along_x + kerf, scaled
    value: float  # dual price
    along_x: float
    along_y: float
    rotated: bool


def _unbounded_knapsack(items: list[_Item], capacity: int) -> tuple[float, list[_Item]]:
    """Max-value unbounded knapsack along one axis; returns (value, chosen).

    A type may repeat (a strip can hold several copies). Reconstructs the
    chosen multiset via a carry/choice table.
    """
    if capacity <= 0 or not items:
        return 0.0, []
    dp = [0.0] * (capacity + 1)
    choice = [-1] * (capacity + 1)  # -1 = carry from c-1; else index into items
    for c in range(1, capacity + 1):
        best = dp[c - 1]
        pick = -1
        for i, it in enumerate(items):
            if it.x_cost <= c:
                cand = dp[c - it.x_cost] + it.value
                if cand > best:
                    best = cand
                    pick = i
        dp[c] = best
        choice[c] = pick
    chosen: list[_Item] = []
    c = capacity
    while c > 0:
        i = choice[c]
        if i < 0:
            c -= 1
            continue
        chosen.append(items[i])
        c -= items[i].x_cost
    return dp[capacity], chosen


def price(
    types: list[PartType],
    duals: list[float],
    *,
    usable_l: float,
    usable_w: float,
    kerf: float,
    allow_rotation: bool,
    respect_grain: bool,
    stock_grain: Grain | None,
) -> tuple[float, Pattern]:
    """Best-value two-stage pattern for one sheet under the given duals.

    Returns ``(value, pattern)`` where ``value`` is the sum of dual prices of
    the parts the pattern cuts. The caller (column generation) compares it to
    the sheet cost: a column improves the master iff ``value > cost``.
    """
    kerf_i = _ceil_i(kerf)
    cap_x = _floor_i(usable_l) + kerf_i  # one trailing kerf allowed back
    cap_y = _floor_i(usable_w) + kerf_i

    # All candidate strip heights = the distinct y-extents any type can present.
    oriented: dict[int, list[_Orientation]] = {
        t.index: orientations(
            t,
            allow_rotation=allow_rotation,
            respect_grain=respect_grain,
            stock_grain=stock_grain,
        )
        for t in types
    }
    height_set: set[int] = set()
    for t in types:
        for ax, ay, _ in oriented[t.index]:
            if _ceil_i(ax) + kerf_i <= cap_x and _ceil_i(ay) + kerf_i <= cap_y:
                height_set.add(_ceil_i(ay))
    if not height_set:
        return 0.0, Pattern(strips=())

    # Inner: best strip for each candidate height.
    strip_value: dict[int, float] = {}
    strip_slots: dict[int, list[Slot]] = {}
    for h in height_set:
        items: list[_Item] = []
        for t in types:
            if duals[t.index] <= 0.0:
                continue
            best_xcost: int | None = None
            best_or: _Orientation | None = None
            for ax, ay, rot in oriented[t.index]:
                ax_i, ay_i = _ceil_i(ax), _ceil_i(ay)
                if ay_i <= h and ax_i + kerf_i <= cap_x:
                    xc = ax_i + kerf_i
                    if best_xcost is None or xc < best_xcost:
                        best_xcost = xc
                        best_or = (ax, ay, rot)
            if best_xcost is not None and best_or is not None:
                items.append(
                    _Item(
                        type_index=t.index,
                        x_cost=best_xcost,
                        value=duals[t.index],
                        along_x=best_or[0],
                        along_y=best_or[1],
                        rotated=best_or[2],
                    )
                )
        value, chosen = _unbounded_knapsack(items, cap_x)
        if value > 0.0 and chosen:
            strip_value[h] = value
            strip_slots[h] = [
                Slot(it.type_index, it.along_x, it.along_y, it.rotated) for it in chosen
            ]

    if not strip_value:
        return 0.0, Pattern(strips=())

    # Outer: stack strips (by height) to maximize total value.
    heights = sorted(strip_value)
    outer_items = [
        _Item(
            type_index=-1,  # unused for the outer layer
            x_cost=h + kerf_i,  # a strip consumes its height + a kerf
            value=strip_value[h],
            along_x=0.0,
            along_y=float(h),
            rotated=False,
        )
        for h in heights
    ]
    _, chosen_strips = _unbounded_knapsack(outer_items, cap_y)

    strips = tuple(
        Strip(height=item.along_y, slots=tuple(strip_slots[int(item.along_y)]))
        for item in chosen_strips
    )
    total = sum(strip_value[int(item.along_y)] for item in chosen_strips)
    return total, Pattern(strips=strips)
