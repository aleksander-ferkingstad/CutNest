"""Common types for packing strategies."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from cutnest.expand import PartInstance, Plan
from cutnest.model import Grain, Options, Stock


def lock_rotation(inst: PartInstance, stock_grain: Grain | None) -> bool | None:
    """Return rotation lock for a grain-constrained part, or None if free.

    * ``None`` — no constraint (part has no declared grain).
    * ``False`` — part must NOT be rotated (its declared grain already
      matches the stock grain along the length axis).
    * ``True`` — part MUST be rotated 90° to align grain with stock.

    Stocks with no declared grain are treated as ``"length"`` (the
    common convention for sheet goods — face grain runs along the long
    side).
    """
    if inst.grain is None:
        return None
    effective_stock_grain: Grain = stock_grain or "length"
    return inst.grain != effective_stock_grain


@dataclass(frozen=True)
class Placement:
    """One part placed on one sheet.

    ``length``/``width`` are the part's actual dimensions in the
    orientation it was placed (not inflated by kerf). The kerf strip
    between this part and its neighbours lives in the empty space
    around the placement, not inside it.
    """

    instance: PartInstance
    x: float
    y: float
    length: float
    width: float
    rotated: bool

    @property
    def part_length(self) -> float:
        """Original part length (without kerf inflation)."""
        return self.instance.length if not self.rotated else self.instance.width

    @property
    def part_width(self) -> float:
        """Original part width (without kerf inflation)."""
        return self.instance.width if not self.rotated else self.instance.length


@dataclass(frozen=True)
class Sheet:
    """One sheet of stock with its placements."""

    stock_id: str
    index: int  # 0-based within this stock
    length: float  # usable length (nominal minus 2*trim_edge)
    width: float  # usable width (nominal minus 2*trim_edge)
    placements: tuple[Placement, ...]
    trim_edge: float = 0.0  # squaring allowance trimmed off each edge

    @property
    def total_area(self) -> float:
        return self.length * self.width

    @property
    def used_area(self) -> float:
        return sum(p.part_length * p.part_width for p in self.placements)

    @property
    def yield_fraction(self) -> float:
        return (self.used_area / self.total_area) if self.total_area else 0.0

    @property
    def nominal_length(self) -> float:
        """Stock length before the trim cuts are taken off."""
        return self.length + 2 * self.trim_edge

    @property
    def nominal_width(self) -> float:
        """Stock width before the trim cuts are taken off."""
        return self.width + 2 * self.trim_edge


@dataclass(frozen=True)
class Solution:
    """Result of running a `Strategy` on a `Plan`."""

    strategy: str
    sheets: tuple[Sheet, ...]
    unplaced: tuple[PartInstance, ...]
    # Optional certificate from an exact-ish engine (column generation): a
    # proven lower bound on the number of sheets. ``sheets_used == lower_bound``
    # means this solution is provably optimal on sheet count. ``None`` when the
    # strategy provides no bound (the heuristics).
    lower_bound: int | None = None

    @property
    def sheets_used(self) -> int:
        return len(self.sheets)

    @property
    def parts_placed(self) -> int:
        return sum(len(s.placements) for s in self.sheets)

    def stats(self, stocks: dict[str, Stock] | None = None) -> dict[str, Any]:
        total_area = sum(s.total_area for s in self.sheets)
        used_area = sum(s.used_area for s in self.sheets)
        overall_yield = (used_area / total_area) if total_area else 0.0
        out: dict[str, Any] = {
            "strategy": self.strategy,
            "sheets_used": self.sheets_used,
            "parts_placed": self.parts_placed,
            "parts_unplaced": len(self.unplaced),
            "total_yield": overall_yield,
        }
        if stocks is not None:
            out["total_cost"] = self.total_cost(stocks)
        return out

    def sheets_per_stock(self) -> dict[str, int]:
        """How many sheets of each stock id this solution actually used."""
        return dict(Counter(s.stock_id for s in self.sheets))

    def total_cost(self, stocks: dict[str, Stock]) -> float | None:
        """Sum of `stock.cost * sheets_used` across stocks.

        Returns ``None`` when at least one stock that has sheets in this
        solution does not declare a ``cost`` — we'd rather surface nothing
        than make up a partial total.
        """
        used = self.sheets_per_stock()
        if not used:
            return None
        total = 0.0
        any_priced = False
        for stock_id, n in used.items():
            stock = stocks.get(stock_id)
            if stock is None or stock.cost is None:
                return None
            any_priced = True
            total += stock.cost * n
        return total if any_priced else None


@runtime_checkable
class Strategy(Protocol):
    """A packing strategy."""

    name: str

    def solve(self, plan: Plan, options: Options) -> Solution: ...

    def available(self) -> bool:
        """Whether this strategy can run (e.g. its external binary resolves)."""
        ...
