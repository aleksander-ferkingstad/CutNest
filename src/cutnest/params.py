"""Parametric dimension optimization.

Some dimensions in a project are soft targets: cutting a cabinet at 580 mm
depth instead of 600 may drop the job from 3 sheets to 2 with no practical
downside. This module sweeps such dimensions over their declared
``[param.<id>]`` bounds and picks the combination that packs into the fewest
sheets (ties broken by least waste area).

Reference syntax — a part dimension is the string ``"param.<id>"``::

    [param.depth]
    value = 600   # nominal (used when optimization is off)
    min   = 560
    max   = 620
    step  = 5

    [assembly.cabinet]
    parts = [
        { name = "side", length = 720, width = "param.depth", quantity = 2 },
        { name = "shelf", length = 564, width = "param.depth", quantity = 4 },
    ]

All parts referencing the same param move together, preserving structural
relationships automatically.

Engine: exhaustive grid search. For the realistic 1-3 param case this is
exact, deterministic (reproducible runs), and dependency-free. Each trial is
evaluated with the *heuristic* strategy pool only (no deep engine) so a trial
stays sub-second; the caller re-runs the full pool — including colgen if a
deep budget is configured — once on the winning dimensions. The grid size is
capped (``max_trials``); a larger grid is a hard error with guidance rather
than a silent truncation.
"""

from __future__ import annotations

import itertools
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from cutnest.expand import expand
from cutnest.model import Options, Param, Project
from cutnest.pack.base import Solution
from cutnest.pack.metrics import free_rank_key, rank_key_for
from cutnest.pack.registry import pool_for

_PARAM_PREFIX = "param."


class ParamError(Exception):
    """Raised when a param reference cannot be resolved."""


def _nominal_values(raw: dict[str, Any]) -> dict[str, float]:
    """Read each declared param's nominal ``value`` from the raw project dict.

    A param's ``value``/``min``/``max`` are plain numbers — params cannot
    reference other params. A non-numeric ``value`` (e.g. the ref string
    pasted into the block by mistake) is a :class:`ParamError`, not a crash.
    """
    declared = raw.get("param", {})
    if not isinstance(declared, dict):
        return {}
    out: dict[str, float] = {}
    for name, block in declared.items():
        if not (isinstance(block, dict) and "value" in block):
            continue
        v = block["value"]
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise ParamError(
                f"param {name!r}: 'value' must be a number, got {v!r}. "
                f"The \"param.{name}\" reference belongs in part dimensions, "
                f"not in the [param.{name}] block."
            )
        out[name] = float(v)
    return out


def _walk_substitute(node: Any, resolved: dict[str, float]) -> Any:
    """Recursively replace ``"param.<id>"`` strings in ``node`` with floats."""
    if isinstance(node, dict):
        return {k: _walk_substitute(v, resolved) for k, v in node.items()}
    if isinstance(node, list):
        return [_walk_substitute(v, resolved) for v in node]
    if isinstance(node, str) and node.startswith(_PARAM_PREFIX):
        name = node[len(_PARAM_PREFIX) :]
        if name not in resolved:
            raise ParamError(
                f"unknown param reference {node!r}: "
                f"no [param.{name}] block is defined"
            )
        return resolved[name]
    return node


def substitute_params(
    raw: dict[str, Any], values: dict[str, float] | None = None
) -> dict[str, Any]:
    """Return a deep copy of ``raw`` with every ``"param.<id>"`` string replaced
    by a concrete float.

    ``values`` overrides the dimension for each param id; any param not listed
    falls back to its declared nominal ``value``. An unknown ref (a string that
    starts with ``param.`` but names no declared param) raises :class:`ParamError`.
    """
    resolved = _nominal_values(raw)
    if values:
        resolved.update(values)
    return _walk_substitute(raw, resolved)


def resolve_project(raw: dict[str, Any], values: dict[str, float] | None = None) -> Project:
    """Substitute param refs in ``raw`` and validate into a :class:`Project`.

    Raises :class:`ParamError` on an unknown ref; :class:`pydantic.ValidationError`
    propagates for a structurally invalid result (e.g. a grown part no longer
    fits its stock) so callers can treat that combination as infeasible.
    """
    return Project.model_validate(substitute_params(raw, values))


def grid_size(params: dict[str, Param]) -> int:
    """Number of combinations in the full Cartesian sweep."""
    size = 1
    for p in params.values():
        size *= len(p.grid())
    return size


def grid_combinations(params: dict[str, Param]) -> Iterator[dict[str, float]]:
    """Yield every ``{param_id: value}`` combination in the Cartesian sweep."""
    names = list(params)
    value_lists = [params[n].grid() for n in names]
    for combo in itertools.product(*value_lists):
        yield dict(zip(names, combo, strict=True))


@dataclass(frozen=True)
class Trial:
    """One evaluated point in the param space."""

    values: dict[str, float]
    project: Project
    solution: Solution
    sheets: int
    waste_area: float
    unplaced: int

    @property
    def sort_key(self) -> tuple[int, int, float]:
        # Place every part first, then fewest sheets, then least waste.
        return (self.unplaced, self.sheets, self.waste_area)


def _evaluate(raw: dict[str, Any], values: dict[str, float], options: Options) -> Trial | None:
    """Resolve ``values`` into a project and pack it with the heuristic pool.

    Returns ``None`` when the combination is infeasible (a part no longer fits
    its stock) so the search can skip it.
    """
    try:
        project = resolve_project(raw, values)
    except ValidationError:
        return None

    plan = expand(project)
    pool = pool_for(options.cut_method, options.objective)
    if not pool:
        return None
    key_fn = (
        rank_key_for(options.objective)
        if options.cut_method == "guillotine"
        else free_rank_key
    )
    solutions = [s.solve(plan, options) for s in pool]
    # Prefer a fully-placed layout: the sheet-count rank key alone would rank
    # an empty (0-sheet, all-unplaced) solution as "best", which some rectpack
    # variants emit on boundary geometry. Placement first, then the objective.
    solutions.sort(key=lambda sol: (len(sol.unplaced), key_fn(sol, project, options)))
    best = solutions[0]

    total_area = sum(s.total_area for s in best.sheets)
    used_area = sum(s.used_area for s in best.sheets)
    return Trial(
        values=values,
        project=project,
        solution=best,
        sheets=best.sheets_used,
        waste_area=total_area - used_area,
        unplaced=len(best.unplaced),
    )


@dataclass(frozen=True)
class OptimizeResult:
    """Outcome of a param sweep."""

    best: Trial
    nominal: Trial
    trials_run: int
    grid_total: int

    @property
    def improved(self) -> bool:
        return self.best.sort_key < self.nominal.sort_key


def optimize_params(
    raw: dict[str, Any],
    params: dict[str, Param],
    options: Options,
    *,
    max_trials: int,
    on_trial: Callable[[int, int], None] | None = None,
) -> OptimizeResult:
    """Grid-search ``params`` for the dimensions that pack into the fewest sheets.

    ``raw`` is the unresolved project dict (string param refs intact). ``params``
    is the validated ``[param.*]`` table. The nominal point (each param at its
    ``value``) is always evaluated so the result can report improvement vs the
    baseline even when the baseline wins.

    Raises :class:`ParamError` if the grid exceeds ``max_trials`` (widen ``step``,
    drop a param, or raise the cap) or if no param combination is feasible.
    """
    if not params:
        raise ParamError("no [param.*] blocks defined to optimize")

    # Surface an unsupported objective/cut-method cell directly rather than
    # letting every trial silently return None and reporting the baseline as
    # "infeasible" (e.g. objective='sequential' with cut_method='free').
    if not pool_for(options.cut_method, options.objective):
        raise ParamError(
            f"objective {options.objective!r} has no strategy for "
            f"cut_method {options.cut_method!r}"
        )

    total = grid_size(params)
    if total > max_trials:
        raise ParamError(
            f"param grid has {total} combinations, over the {max_trials} cap; "
            "widen a 'step', drop a param, or raise --param-trials"
        )

    # Round to match the grid's representation so the nominal point is
    # recognized during the sweep and evaluated exactly once.
    nominal_values = {name: round(float(p.value), 6) for name, p in params.items()}
    nominal = _evaluate(raw, nominal_values, options)
    if nominal is None:
        raise ParamError("nominal (baseline) dimensions are infeasible")

    best = nominal
    run = 0
    for combo in grid_combinations(params):
        run += 1
        if on_trial is not None:
            on_trial(run, total)
        trial = nominal if combo == nominal_values else _evaluate(raw, combo, options)
        if trial is None:
            continue
        if trial.sort_key < best.sort_key:
            best = trial

    return OptimizeResult(best=best, nominal=nominal, trials_run=run, grid_total=total)
