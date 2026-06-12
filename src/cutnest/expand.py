"""Expand a `Project` into a flat list of part instances grouped by stock."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field

from cutnest.model import Grain, Project, Stock


@dataclass(frozen=True)
class PartInstance:
    """A single physical piece that needs to be cut, with its stock resolved."""

    assembly_id: str
    assembly_index: int  # 0-based copy number within the target's quantity
    target_index: int  # index into Project.targets, for per-assembly strategies
    part_id: int | None
    part_name: str
    stock_id: str
    length: float  # final dimensions, oversize already added on both edges
    width: float
    grain: Grain | None = None


@dataclass(frozen=True)
class Plan:
    """A flat list of `PartInstance` objects, also indexed by stock id."""

    instances: tuple[PartInstance, ...]
    stocks: dict[str, Stock]
    by_stock: dict[str, tuple[PartInstance, ...]] = field(default_factory=dict)

    def __len__(self) -> int:
        return len(self.instances)


def expand(project: Project, *, test_fit: bool = False) -> Plan:
    """Flatten `project` into one `PartInstance` per physical piece.

    `test_fit=True` clamps every target's quantity to 1 so the caller can plan
    a single prototype build.
    """
    instances: list[PartInstance] = []
    buckets: dict[str, list[PartInstance]] = defaultdict(list)

    for t_idx, target in enumerate(project.targets):
        asm = project.assembly[target.assembly]
        copies = 1 if test_fit else target.quantity
        for asm_idx in range(copies):
            for part in asm.parts:
                stock = project.resolved_stock_for(target.assembly, part)
                final_l = part.length + (part.oversize.length * 2 if part.oversize else 0.0)
                final_w = part.width + (part.oversize.width * 2 if part.oversize else 0.0)
                for _ in range(part.quantity):
                    inst = PartInstance(
                        assembly_id=target.assembly,
                        assembly_index=asm_idx,
                        target_index=t_idx,
                        part_id=part.id,
                        part_name=part.name,
                        stock_id=stock.id,
                        length=final_l,
                        width=final_w,
                        grain=part.grain,
                    )
                    instances.append(inst)
                    buckets[stock.id].append(inst)

    return Plan(
        instances=tuple(instances),
        stocks=dict(project.stock),
        by_stock={sid: tuple(items) for sid, items in buckets.items()},
    )
