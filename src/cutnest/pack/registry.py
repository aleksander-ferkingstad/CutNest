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


def get_strategy(name: str) -> Strategy:
    """Return a fresh `Strategy` instance for `name`.

    Raises `ValueError` for unknown names.
    """
    factory = _IMPLEMENTED.get(name)
    if factory is not None:
        return factory()
    raise ValueError(f"unknown optimizer: {name!r}")


def implemented_strategies() -> tuple[str, ...]:
    """Names of currently-implemented strategies."""
    return tuple(sorted(_IMPLEMENTED))
