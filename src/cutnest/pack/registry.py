"""Strategy registry: name → strategy lookup shared by CLI, param sweep, and prototype wrapper."""

from __future__ import annotations

from collections.abc import Callable

from cutnest.model import CutMethod
from cutnest.pack.base import Strategy
from cutnest.pack.packsolver import PackSolverFreeStrategy, PackSolverStrategy

_IMPLEMENTED: dict[str, Callable[[], Strategy]] = {
    "packsolver": PackSolverStrategy,
    "packsolver-free": PackSolverFreeStrategy,
}

# The candidate pool per cut constraint: PackingSolver's rectangleguillotine
# solver for guillotine, its rectangle solver for free.
_BY_CUT_METHOD: dict[CutMethod, tuple[str, ...]] = {
    "guillotine": ("packsolver",),
    "free": ("packsolver-free",),
}


def get_strategy(name: str) -> Strategy:
    """Return a fresh :class:`Strategy` for ``name``; ``ValueError`` if unknown."""
    factory = _IMPLEMENTED.get(name)
    if factory is not None:
        return factory()
    raise ValueError(f"unknown strategy: {name!r}")


def implemented_strategies() -> tuple[str, ...]:
    """Names of currently-implemented strategies."""
    return tuple(sorted(_IMPLEMENTED))


def pool_for(cut_method: CutMethod) -> tuple[Strategy, ...]:
    """Candidate solvers for a cut constraint (fresh instances).

    Returns an empty tuple when no strategy is registered for the cut method.
    """
    return tuple(get_strategy(n) for n in _BY_CUT_METHOD.get(cut_method, ()))


def benchmark_strategies() -> tuple[str, ...]:
    """Strategy names the bench harness times by default."""
    return ("packsolver",)
