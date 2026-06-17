"""Lookup table for packing strategies.

This is the single place where strategy names map to factory thunks.
The shipped pool is deliberately small: the ``cuts`` beam-search shelf
packer (the default and usual winner), ``waste`` (one rectpack
guillotine variant kept as a yield-oriented baseline), and a few
curated ``rect-*`` guillotine variants that occasionally beat both on
sheet count -- ``with-oversize`` in the bench suite is the canonical
case. The curated set was chosen so that (a) it ties the best
achievable sheet count of the full rectpack family on every bench
project, and (b) every variant produces a layout the guillotine cut
tree can always reconstruct, so ranking never hits
``NonGuillotinableError``. The split rules that *can* defeat the cut
tree (``minas``/``maxas``) are intentionally excluded.

The orchestrator iterates registered strategies in insertion order
and Python's sort is stable, so the order here doubles as the
preferred-on-ties order. ``cuts`` and ``waste`` come first so they
win ties against the rect-* siblings.
"""

from __future__ import annotations

from collections.abc import Callable
from functools import partial
from typing import Any

from rectpack import (  # type: ignore[import-untyped]
    GuillotineBafLas,
    GuillotineBssfLas,
)

from cutnest.model import CutMethod, Objective
from cutnest.pack.base import Strategy
from cutnest.pack.cuts import CutsStrategy
from cutnest.pack.nest import NestStrategy
from cutnest.pack.sequential import SequentialStrategy
from cutnest.pack.waste import INPUT_ORDERS, RectpackStrategy, WasteStrategy

_IMPLEMENTED: dict[str, Callable[[], Strategy]] = {
    "cuts": CutsStrategy,
    "waste": WasteStrategy,
    "sequential": SequentialStrategy,
}


# Curated rectpack guillotine variants -----------------------------------------
#
# Two guillotine-safe algorithms (best-area-fit and best-short-side-fit,
# both with the longest-axis-split rule) x two input orders. This small
# set covers every sheet-count win the full ~89-variant family produced
# across the bench suite (verified) without the variants whose layouts
# the cut tree can't always reconstruct. ``rect-bssf-las-native`` etc.

_CURATED_RECTPACK: tuple[tuple[type[Any], str], ...] = (
    (GuillotineBssfLas, "bssf-las"),
    (GuillotineBafLas, "baf-las"),
)

for _algo, _short in _CURATED_RECTPACK:
    for _order_name, _order_fn in INPUT_ORDERS.items():
        _variant_name = f"rect-{_short}-{_order_name}"
        _IMPLEMENTED[_variant_name] = partial(RectpackStrategy, _algo, _order_fn, _variant_name)


# Free / nesting solver (cut_method="free": CNC, water jet, laser) -------------
#
# ``nest`` is a sheet-count-minimizing wrapper over rectpack's non-guillotine
# (MaxRects/Skyline) packers -- see cutnest.pack.nest. It's the right packer
# when the machine cuts arbitrary outlines, so there's no full-pass constraint.
_IMPLEMENTED["nest"] = NestStrategy


# Optional: the deep engine registers only when ``ortools`` is importable
# (the ``cutnest[colgen]`` extra). The default install stays lean; ``colgen``
# is invisible unless the dep is present.
#
# ``colgen`` is the (guillotine, yield) deep engine -- two-stage column
# generation with an LP lower-bound certificate (see
# docs/optimizer-architecture.md). It superseded a monolithic CP-SAT model
# (``orsat``), now retired.
try:
    from cutnest.pack.colgen import ColgenStrategy
except ImportError:  # pragma: no cover - exercised by the optional-extra path
    pass
else:
    _IMPLEMENTED["colgen"] = ColgenStrategy

# The optimizer is organized around two axes (see
# docs/optimizer-architecture.md): the CUT CONSTRAINT (cut_method:
# guillotine = track/table saw, free = CNC/water/laser) decides which
# solvers may run; the secondary OBJECTIVE (ease | yield) decides only
# how sheet-count ties are broken (the rank key, in metrics.py), not the
# pool. So the candidate pool is keyed by constraint here; the objective
# is threaded through for forward-compatibility (when a yield-only engine
# or a free nester arrives it can filter on it).
#
# Order is preserved when the orchestrator iterates candidates (insertion
# order survives the stable rank sort on ties), so list the preferred
# option first. ``colgen`` is deliberately NOT in this list -- it's opt-in
# via ``--deep-budget`` (or ``--force-strategy colgen``) because it can
# take seconds-to-minutes vs microseconds for the heuristics.
_GUILLOTINE_NAMES: tuple[str, ...] = tuple(
    name for name in _IMPLEMENTED if name == "cuts" or name == "waste" or name.startswith("rect-")
)
_FREE_NAMES: tuple[str, ...] = tuple(name for name in _IMPLEMENTED if name == "nest")

_BY_CUT_METHOD: dict[CutMethod, tuple[str, ...]] = {
    "guillotine": _GUILLOTINE_NAMES,
    "free": _FREE_NAMES,  # CNC / water jet / laser: tight non-guillotine nests.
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


def pool_for(cut_method: CutMethod, objective: Objective = "ease") -> tuple[Strategy, ...]:
    """Candidate solvers for one cell of the (constraint x objective) matrix.

    The pool is selected by ``cut_method`` (the cut constraint); the
    ``objective`` is accepted for forward-compatibility and currently
    does not filter the pool, because every guillotine solver produces a
    valid layout for both objectives and the objective only selects the
    rank key (see :func:`cutnest.pack.metrics.rank_key_for`). Returns
    fresh instances. ``cut_method="guillotine"`` yields the shelf/rectpack
    pool; ``cut_method="free"`` yields the MaxRects/Skyline nester
    (:class:`~cutnest.pack.nest.NestStrategy`). An empty tuple means no
    solver serves the cell -- which the caller surfaces as a user-facing
    error rather than silently substituting.

    Exception: ``objective="sequential"`` returns only
    :class:`~cutnest.pack.sequential.SequentialStrategy` for guillotine
    layouts (empty for free, where sequential is unsupported).
    """
    if objective == "sequential":
        return (get_strategy("sequential"),) if cut_method == "guillotine" else ()
    del objective  # reserved for cell-level filtering (Phase 2/3)
    return tuple(get_strategy(n) for n in _BY_CUT_METHOD.get(cut_method, ()))


def strategies_for(cut_method: CutMethod) -> tuple[Strategy, ...]:
    """Back-compat alias for :func:`pool_for` keyed on cut method only."""
    return pool_for(cut_method)


def benchmark_strategies() -> tuple[str, ...]:
    """Headline strategies the bench harness times by default.

    The ``rect-*`` curated variants are ranking-pool candidates rather than
    standalone headline benchmarks, and ``colgen`` is opt-in (needs a time
    budget), so the bench reports the two hand-written strategies (``cuts``,
    ``waste``) by default.
    """
    return ("cuts", "waste")
