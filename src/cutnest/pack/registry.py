"""Strategy registry.

CutNest's packing engine is `fontanf/PackingSolver <https://github.com/fontanf/packingsolver>`_
(see :mod:`cutnest.pack.packsolver`), wrapped as the single guillotine
:class:`~cutnest.pack.base.Strategy`. The in-tree pure-Python packers (the old
``cuts`` beam, the ``rectpack`` ``waste``/``rect-*`` pool, the ``nest`` free
packer, ``colgen``, ``orsat``) have been retired in favour of it.

The registry is kept as a thin name→strategy lookup so the CLI, the parametric
sweep, and the prototype-first wrapper share one place to resolve the engine.

``cut_method="free"`` (CNC / water jet / laser) currently has **no** strategy:
PackingSolver's ``rectangle`` solver is the planned engine for that cell but is
not wired yet, so ``pool_for("free")`` returns an empty tuple and the CLI
surfaces a clear "unsupported" error rather than silently substituting.
"""

from __future__ import annotations

from collections.abc import Callable

from cutnest.model import CutMethod
from cutnest.pack.base import Strategy
from cutnest.pack.packsolver import PackSolverStrategy

_IMPLEMENTED: dict[str, Callable[[], Strategy]] = {
    "packsolver": PackSolverStrategy,
}

# The candidate pool per cut constraint. Guillotine = PackingSolver's
# rectangleguillotine solver. Free is intentionally empty until the rectangle
# solver is wrapped.
_BY_CUT_METHOD: dict[CutMethod, tuple[str, ...]] = {
    "guillotine": ("packsolver",),
    "free": (),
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

    Returns an empty tuple when no solver serves the cell yet (today:
    ``cut_method="free"``), which the caller surfaces as a user-facing error.
    """
    return tuple(get_strategy(n) for n in _BY_CUT_METHOD.get(cut_method, ()))


def benchmark_strategies() -> tuple[str, ...]:
    """Strategy names the bench harness times by default."""
    return ("packsolver",)
