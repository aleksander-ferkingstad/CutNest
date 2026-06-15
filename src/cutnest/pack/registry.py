"""Lookup table for packing strategies.

This is the single place where strategy names map to factory thunks.
Beyond the two original strategies (``cuts``, ``waste``) we register
the full rectpack guillotine family -- 18 algorithms x 5 input
orderings -- as ``rect-<placement>-<split>-<order>``, minus the one
combination that is identical to ``waste``. The point is to give the
ranking layer enough diverse candidates that ties on ``sheets_used``
become common, which is exactly where the ease tiebreakers earn
their keep.

The orchestrator iterates registered strategies in insertion order
and Python's sort is stable, so the order here doubles as the
preferred-on-ties order. ``cuts`` and ``waste`` come first so they
win ties against the brand-new rect-* siblings.
"""

from __future__ import annotations

from collections.abc import Callable
from functools import partial
from typing import Any

from rectpack import (  # type: ignore[import-untyped]
    GuillotineBafLas,
    GuillotineBafLlas,
    GuillotineBafMaxas,
    GuillotineBafMinas,
    GuillotineBafSas,
    GuillotineBafSlas,
    GuillotineBlsfLas,
    GuillotineBlsfLlas,
    GuillotineBlsfMaxas,
    GuillotineBlsfMinas,
    GuillotineBlsfSas,
    GuillotineBlsfSlas,
    GuillotineBssfLas,
    GuillotineBssfLlas,
    GuillotineBssfMaxas,
    GuillotineBssfMinas,
    GuillotineBssfSas,
    GuillotineBssfSlas,
)

from cutnest.model import CutMethod
from cutnest.pack.base import Strategy
from cutnest.pack.cuts import RANK_VARIANTS, CutsStrategy
from cutnest.pack.waste import INPUT_ORDERS, RectpackStrategy, WasteStrategy

_IMPLEMENTED: dict[str, Callable[[], Strategy]] = {
    "cuts": CutsStrategy,
    "waste": WasteStrategy,
}


# Alternate beam terminals from the ``cuts`` packer -------------------------
#
# CutsStrategy(rank=k) returns the k-th best terminal in the final
# beam, letting the ranker compare a handful of diverse shelf
# layouts instead of only the global best. Ranks beyond what the
# beam produced collapse to rank 0 inside the strategy itself.

for _rank in range(1, RANK_VARIANTS):
    _name = f"cuts-{_rank + 1}"
    _IMPLEMENTED[_name] = partial(CutsStrategy, rank=_rank)


# Rectpack guillotine family ---------------------------------------------------
#
# The 18 guillotine variants in rectpack, in a stable enumeration
# order (placement outer, split inner). All 18 produce guillotinable
# layouts, so it's safe to feed them through ``count_operations``.
# MaxRects and Skyline are intentionally excluded -- their layouts
# are *not* guillotine-safe.

_RECTPACK_ALGOS: tuple[type[Any], ...] = (
    GuillotineBafLas,
    GuillotineBafLlas,
    GuillotineBafMaxas,
    GuillotineBafMinas,
    GuillotineBafSas,
    GuillotineBafSlas,
    GuillotineBlsfLas,
    GuillotineBlsfLlas,
    GuillotineBlsfMaxas,
    GuillotineBlsfMinas,
    GuillotineBlsfSas,
    GuillotineBlsfSlas,
    GuillotineBssfLas,
    GuillotineBssfLlas,
    GuillotineBssfMaxas,
    GuillotineBssfMinas,
    GuillotineBssfSas,
    GuillotineBssfSlas,
)

_PLACEMENT_TAGS = ("baf", "blsf", "bssf")
_SPLIT_TAGS = ("las", "llas", "maxas", "minas", "sas", "slas")


def _short_name(algo_class: type[Any]) -> str:
    """Convert ``GuillotineBssfSas`` -> ``bssf-sas``."""
    stripped = algo_class.__name__.removeprefix("Guillotine").lower()
    for placement in _PLACEMENT_TAGS:
        if stripped.startswith(placement):
            split = stripped.removeprefix(placement)
            if split in _SPLIT_TAGS:
                return f"{placement}-{split}"
            break
    raise ValueError(f"unrecognised rectpack class: {algo_class.__name__}")


def _register_rectpack_family() -> None:
    """Add all rect-<placement>-<split>-<order> factories to ``_IMPLEMENTED``.

    Skips ``rect-bssf-sas-native`` because it would be identical to
    the existing ``waste`` strategy; keeping both would only confuse
    rankings and double-count the same layout.
    """
    for algo in _RECTPACK_ALGOS:
        short = _short_name(algo)
        for order_name, order_fn in INPUT_ORDERS.items():
            name = f"rect-{short}-{order_name}"
            if short == "bssf-sas" and order_name == "native":
                # Equivalent to WasteStrategy(); skip to avoid duplicates.
                continue
            _IMPLEMENTED[name] = partial(RectpackStrategy, algo, order_fn, name)


_register_rectpack_family()


# Optional: the CP-SAT strategy registers only when ``ortools`` is
# importable (i.e. the ``cutnest[orsat]`` extra was installed). The
# default install stays lean; orsat is invisible unless the dep is
# present.
try:
    from cutnest.pack.orsat import OrsatStrategy
except ImportError:  # pragma: no cover - exercised by the optional-extra path
    pass
else:
    _IMPLEMENTED["orsat"] = OrsatStrategy

# Which strategies produce a valid layout for each cut method. Order
# is preserved when the orchestrator iterates candidates (insertion
# order survives the stable lex-rank sort on ties), so list the
# preferred-first option first for each method. ``orsat`` is
# deliberately NOT in this list -- it's opt-in via ``--orsat-budget``
# (or ``--force-strategy orsat``) because it can take seconds-to-
# minutes per stock, vs microseconds for the heuristics.
_GUILLOTINE_NAMES: tuple[str, ...] = tuple(
    name
    for name in _IMPLEMENTED
    if name == "cuts" or name == "waste" or name.startswith("rect-") or name.startswith("cuts-")
)

_BY_CUT_METHOD: dict[CutMethod, tuple[str, ...]] = {
    "guillotine": _GUILLOTINE_NAMES,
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


def benchmark_strategies() -> tuple[str, ...]:
    """Curated subset of strategies the bench harness times by default.

    The full ``implemented_strategies()`` list contains the entire
    rectpack family (>90 entries) which would balloon bench output
    without adding much signal -- they're useful as ranking-pool
    candidates, not as standalone benchmarks. This function returns
    the small "headline" set: the two hand-written strategies plus
    ``orsat`` when the optional dep is present.
    """
    names: list[str] = ["cuts", "waste"]
    if "orsat" in _IMPLEMENTED:
        names.append("orsat")
    return tuple(names)
