"""Common types for packing strategies."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from cutnest.expand import PartInstance, Plan
from cutnest.model import Options


@dataclass(frozen=True)
class Placement:
    """One part placed on one sheet."""

    instance: PartInstance
    x: float
    y: float
    length: float  # as packed (includes kerf inflation)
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
    length: float
    width: float
    placements: tuple[Placement, ...]

    @property
    def total_area(self) -> float:
        return self.length * self.width

    @property
    def used_area(self) -> float:
        return sum(p.part_length * p.part_width for p in self.placements)

    @property
    def yield_fraction(self) -> float:
        return (self.used_area / self.total_area) if self.total_area else 0.0


@dataclass(frozen=True)
class Solution:
    """Result of running a `Strategy` on a `Plan`."""

    strategy: str
    sheets: tuple[Sheet, ...]
    unplaced: tuple[PartInstance, ...]

    @property
    def sheets_used(self) -> int:
        return len(self.sheets)

    @property
    def parts_placed(self) -> int:
        return sum(len(s.placements) for s in self.sheets)

    def stats(self) -> dict[str, Any]:
        total_area = sum(s.total_area for s in self.sheets)
        used_area = sum(s.used_area for s in self.sheets)
        overall_yield = (used_area / total_area) if total_area else 0.0
        return {
            "strategy": self.strategy,
            "sheets_used": self.sheets_used,
            "parts_placed": self.parts_placed,
            "parts_unplaced": len(self.unplaced),
            "total_yield": overall_yield,
        }


@runtime_checkable
class Strategy(Protocol):
    """A packing strategy."""

    name: str

    def solve(self, plan: Plan, options: Options) -> Solution: ...
