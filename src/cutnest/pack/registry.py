"""Strategy registry: name → strategy lookup shared by CLI, param sweep, and prototype wrapper."""

from __future__ import annotations

from collections.abc import Callable

from cutnest.model import CutMethod, Options, Project
from cutnest.pack.base import Strategy
from cutnest.pack.packsolver import PackSolverFreeStrategy, PackSolverStrategy
from cutnest.pack.prototype import PrototypeFirstStrategy
from cutnest.pack.refine import ConsolidationStrategy
from cutnest.pack.shortage import ShortageStrategy
from cutnest.pack.workshop import WorkshopStrategy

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


def prepare_strategy(
    strategy: Strategy,
    project: Project,
    options: Options,
    *,
    prototype_first: bool,
    prototype_fill: bool = True,
    compare_settings: bool = True,
) -> Strategy:
    """Wrap ``strategy`` for prototype-first packing and repeatable settings.

    ``prototype_fill=False`` keeps the prototype front sheets free of bulk parts.
    To prototype every assembly, pass a project from ``with_all_prototypes``.
    An outer settings search can disable duplicate comparisons while retaining
    the repeat-first candidates.
    """
    has_prototype = False
    if prototype_first:
        prototype_ids = frozenset(
            aid for aid, asm in project.assembly.items() if asm.enabled and asm.prototype
        )
        if prototype_ids:
            strategy = PrototypeFirstStrategy(strategy, prototype_ids, fill_gaps=prototype_fill)
            has_prototype = True
    if options.prefer_fewer_cuts and options.cut_method == "guillotine":
        strategy = WorkshopStrategy(
            strategy, include_human_strip=not has_prototype, compare_settings=compare_settings
        )
    return ConsolidationStrategy(ShortageStrategy(strategy))


def benchmark_strategies() -> tuple[str, ...]:
    """Strategy names the bench harness times by default."""
    return ("packsolver",)
