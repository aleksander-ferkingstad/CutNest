"""Expand a `Project` into a flat list of part instances grouped by material."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field

from cutnest.model import Grain, Project, Stock


@dataclass(frozen=True)
class PartInstance:
    """A single physical piece that needs to be cut, with its material resolved."""

    assembly_id: str
    assembly_index: int  # 0-based copy number within the target's quantity
    target_index: int  # index into Project.targets (preserves target order)
    part_id: int | None
    part_name: str
    material: str  # primary material this part is cut from
    length: float  # final dimensions, oversize already added on both edges
    width: float
    grain: Grain | None = None


@dataclass(frozen=True)
class Plan:
    """A flat list of `PartInstance` objects, indexed by material."""

    instances: tuple[PartInstance, ...]
    stocks: dict[str, Stock]
    by_material: dict[str, tuple[PartInstance, ...]] = field(default_factory=dict)
    stocks_by_material: dict[str, list[Stock]] = field(default_factory=dict)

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
                primary = part.primary_material or asm.primary_material
                assert primary is not None, "guaranteed by validator"
                final_l = part.length + (part.oversize.length * 2 if part.oversize else 0.0)
                final_w = part.width + (part.oversize.width * 2 if part.oversize else 0.0)
                for _ in range(part.quantity):
                    inst = PartInstance(
                        assembly_id=target.assembly,
                        assembly_index=asm_idx,
                        target_index=t_idx,
                        part_id=part.id,
                        part_name=part.name,
                        material=primary,
                        length=final_l,
                        width=final_w,
                        grain=part.grain,
                    )
                    instances.append(inst)
                    buckets[primary].append(inst)

    stocks_by_material: dict[str, list[Stock]] = {}
    for stk in project.stock.values():
        stocks_by_material.setdefault(stk.material, []).append(stk)

    return Plan(
        instances=tuple(instances),
        stocks=dict(project.stock),
        by_material={mat: tuple(items) for mat, items in buckets.items()},
        stocks_by_material=stocks_by_material,
    )
