"""Collapse part instances into distinct part *types* with demand.

Column generation (see :mod:`cutnest.pack.colgen`) scales with the number of
distinct part *shapes*, not the number of physical pieces: a 1200-part job of
20 shapes is a 20-constraint master. This module is the bucketing that makes
that true -- it groups :class:`~cutnest.expand.PartInstance` objects by their
final ``(length, width, grain)`` shape into :class:`PartType` rows (with a
demand count) and keeps a back-map so a solved pattern's type slots can be
turned back into concrete instances for the :class:`~cutnest.pack.base.Sheet`.

The bucket key matches :func:`cutnest.pack.metrics._unique_templates`
(post-oversize dimensions + grain), so "type" means the same thing across the
ranking metrics and the optimizer.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

from cutnest.expand import PartInstance
from cutnest.model import Grain


@dataclass(frozen=True)
class PartType:
    """A distinct part shape on one stock, with how many are needed.

    ``length``/``width`` are the final dimensions (oversize already folded in
    by :func:`cutnest.expand.expand`). ``index`` is the row position in the
    per-stock type list -- the column index the master/pricer use.
    """

    index: int
    length: float
    width: float
    grain: Grain | None
    demand: int


def bucket_types(
    instances: list[PartInstance],
) -> tuple[list[PartType], dict[int, list[PartInstance]]]:
    """Group ``instances`` by shape into :class:`PartType` rows.

    Returns ``(types, instances_by_type_index)``: the distinct types in
    first-seen order (stable, so runs are deterministic) and a map from each
    type's ``index`` to the concrete instances of that shape, so a solved
    pattern can be decoded back into real placements.
    """
    order: list[tuple[float, float, Grain | None]] = []
    groups: dict[tuple[float, float, Grain | None], list[PartInstance]] = defaultdict(list)
    for inst in instances:
        key = (inst.length, inst.width, inst.grain)
        if key not in groups:
            order.append(key)
        groups[key].append(inst)

    types: list[PartType] = []
    by_index: dict[int, list[PartInstance]] = {}
    for idx, key in enumerate(order):
        members = groups[key]
        length, width, grain = key
        types.append(
            PartType(index=idx, length=length, width=width, grain=grain, demand=len(members))
        )
        by_index[idx] = members
    return types, by_index
