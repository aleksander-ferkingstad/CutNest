"""Parametric dimension optimization.

Grid-searches ``[param.*]`` dimensions over their declared bounds and picks the
combination that best meets the selected sheets or cost objective.
Each ``"param.<id>"`` string in a part dimension is substituted before packing;
all parts referencing the same param move together.

Exhaustive grid, deterministic, no third-party dependency. Grid is capped by
``max_trials``; exceeding it is a hard error, not a silent truncation.
"""

from __future__ import annotations

import itertools
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import ValidationError

from cutnest.expand import expand
from cutnest.model import Options, Param, Project
from cutnest.pack.base import Solution
from cutnest.pack.prototype import with_all_prototypes
from cutnest.pack.registry import pool_for, prepare_strategy

_PARAM_PREFIX = "param."


class ParamError(Exception):
    """Raised when a param reference cannot be resolved."""


def _nominal_values(raw: dict[str, Any]) -> dict[str, float]:
    """Read each declared param's nominal ``value`` from the raw project dict."""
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
                f'The "param.{name}" reference belongs in part dimensions, '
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
                f"unknown param reference {node!r}: no [param.{name}] block is defined"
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
    objective: Literal["sheets", "cost"]

    @property
    def sort_key(self) -> tuple[int, int, float, int, float]:
        shortage = sum(self.solution.extra_stock.values())
        if self.objective == "cost":
            cost = self.solution.total_cost(self.project.stock)
            if cost is None and self.sheets:
                raise ParamError("cannot rank a param trial with unpriced or unknown stock")
            return (
                self.unplaced,
                shortage,
                cost if cost is not None else 0.0,
                self.sheets,
                self.waste_area,
            )
        return (self.unplaced, shortage, float(self.sheets), self.sheets, self.waste_area)


def _evaluate(
    raw: dict[str, Any],
    values: dict[str, float],
    options: Options,
    *,
    prototype_first: bool | None,
    prototype_all: bool,
    prototype_fill: bool,
) -> Trial | None:
    """Resolve ``values`` into a project and pack it with the engine.

    Returns ``None`` when the combination is infeasible (a part no longer fits
    its stock) so the search can skip it.
    """
    try:
        project = resolve_project(raw, values)
    except ValidationError:
        return None

    if prototype_all:
        project = with_all_prototypes(project)
    plan = expand(project)
    pool = pool_for(options.cut_method)
    if not pool:
        return None
    strategy = prepare_strategy(
        pool[0],
        project,
        options,
        prototype_first=(
            prototype_first
            if prototype_first is not None
            else any(
                assembly.enabled and assembly.prototype for assembly in project.assembly.values()
            )
        ),
        prototype_fill=prototype_fill,
    )
    best = strategy.solve(plan, options)

    total_area = sum(s.total_area for s in best.sheets)
    used_area = sum(s.used_area for s in best.sheets)
    return Trial(
        values=values,
        project=project,
        solution=best,
        sheets=best.sheets_used,
        waste_area=total_area - used_area,
        unplaced=len(best.unplaced),
        objective=options.objective,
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
    prototype_first: bool | None = None,
    prototype_all: bool = False,
    prototype_fill: bool = True,
) -> OptimizeResult:
    """Grid-search ``params`` for the dimensions that best meet the selected objective.

    ``raw`` is the unresolved project dict (string param refs intact). ``params``
    is the validated ``[param.*]`` table. The nominal point (each param at its
    ``value``) is always evaluated so the result can report improvement vs the
    baseline even when the baseline wins.

    Raises :class:`ParamError` if the grid exceeds ``max_trials`` (widen ``step``,
    drop a param, or raise the cap) or if no param combination is feasible.
    """
    if not params:
        raise ParamError("no [param.*] blocks defined to optimize")

    # Validate the grid size first — it is a pure input check (independent of the
    # engine), so an over-cap grid reports the same error with or without a binary.
    total = grid_size(params)
    if total > max_trials:
        raise ParamError(
            f"param grid has {total} combinations, over the {max_trials} cap; "
            "widen a 'step', drop a param, or raise --param-trials"
        )

    # Surface an unusable engine directly rather than letting every trial
    # silently return None and reporting the baseline as "infeasible": either no
    # strategy serves the cut method, or its PackingSolver binary is missing.
    pool = pool_for(options.cut_method)
    if not pool:
        raise ParamError(f"no strategy implemented for cut_method {options.cut_method!r}")
    if not pool[0].available():
        raise ParamError(
            f"the PackingSolver binary for cut_method {options.cut_method!r} was not "
            "found; build and install it with `cutnest-install-packsolver`"
        )

    # Round to match the grid's representation so the nominal point is
    # recognized during the sweep and evaluated exactly once.
    nominal_values = {name: round(float(p.value), 6) for name, p in params.items()}
    prototype = {
        "prototype_first": prototype_first,
        "prototype_all": prototype_all,
        "prototype_fill": prototype_fill,
    }
    nominal = _evaluate(raw, nominal_values, options, **prototype)
    if nominal is None:
        raise ParamError("nominal (baseline) dimensions are infeasible")

    best = nominal
    run = 0
    for combo in grid_combinations(params):
        run += 1
        if on_trial is not None:
            on_trial(run, total)
        trial = nominal if combo == nominal_values else _evaluate(raw, combo, options, **prototype)
        if trial is None:
            continue
        if trial.sort_key < best.sort_key:
            best = trial

    return OptimizeResult(best=best, nominal=nominal, trials_run=run, grid_total=total)
