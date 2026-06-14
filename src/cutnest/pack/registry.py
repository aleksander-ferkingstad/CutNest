"""Lookup table for packing strategies."""

from __future__ import annotations

from collections.abc import Callable

from cutnest.model import CutMethod
from cutnest.pack.base import Strategy
from cutnest.pack.cuts import CutsStrategy
from cutnest.pack.waste import WasteStrategy

_IMPLEMENTED: dict[str, Callable[[], Strategy]] = {
    "waste": WasteStrategy,
    "cuts": CutsStrategy,
}

# Which strategies produce a valid layout for each cut method. Order
# is preserved when the orchestrator iterates candidates (insertion
# order survives the stable lex-rank sort on ties), so list the
# preferred-first option first for each method.
_BY_CUT_METHOD: dict[CutMethod, tuple[str, ...]] = {
    "guillotine": ("cuts", "waste"),
    "free": (),
}


def get_strategy(name: str) -> Strategy:
    """Return a fresh `Strategy` instance for `name`.

    Raises `ValueError` for unknown names.
    """
    factory = _IMPLEMENTED.get(name)
    if factory is not None:
        return factory()
    raise ValueError(f"unknown strategy: {name!r}")


def implemented_strategies() -> tuple[str, ...]:
    """Names of currently-implemented strategies."""
    return tuple(sorted(_IMPLEMENTED))


def strategies_for(cut_method: CutMethod) -> tuple[Strategy, ...]:
    """All strategies implemented for the given cut method.

    Returns fresh instances. Empty tuple when no strategy is implemented
    for ``cut_method`` (today: ``"free"``); the caller is expected to
    surface that as a user-facing error rather than silently picking
    something else.
    """
    return tuple(get_strategy(n) for n in _BY_CUT_METHOD.get(cut_method, ()))
