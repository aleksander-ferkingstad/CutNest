"""Lookup table for packing strategies."""

from __future__ import annotations

from collections.abc import Callable

from cutnest.pack.base import Strategy
from cutnest.pack.cuts import CutsStrategy
from cutnest.pack.waste import WasteStrategy

_IMPLEMENTED: dict[str, Callable[[], Strategy]] = {
    "waste": WasteStrategy,
    "cuts": CutsStrategy,
}

# Optimizer names that are valid in the schema but not yet implemented.
_PLANNED = {"per-assembly", "first-assembly"}


def get_strategy(name: str) -> Strategy:
    """Return a fresh `Strategy` instance for `name`.

    Raises `NotImplementedError` for strategies that are valid in the schema
    but not yet implemented, and `ValueError` for unknown names.
    """
    factory = _IMPLEMENTED.get(name)
    if factory is not None:
        return factory()
    if name in _PLANNED:
        available = ", ".join(sorted(_IMPLEMENTED))
        raise NotImplementedError(
            f"optimizer {name!r} is declared in the schema but not yet "
            f"implemented; available: {available}"
        )
    raise ValueError(f"unknown optimizer: {name!r}")


def implemented_strategies() -> tuple[str, ...]:
    """Names of currently-implemented strategies."""
    return tuple(sorted(_IMPLEMENTED))


def planned_strategies() -> tuple[str, ...]:
    """Names of strategies that are valid in the schema but not yet implemented."""
    return tuple(sorted(_PLANNED))
