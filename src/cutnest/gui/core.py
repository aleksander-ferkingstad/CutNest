"""Streamlit-free helpers for the GUI: TOML round-tripping and solving.

Kept import-light (no `streamlit`) so it can be unit-tested without a browser
session. The Streamlit layer in `app.py` builds a raw dict, hands it here for
validation/solving, and renders whatever comes back.
"""

from __future__ import annotations

import json
import logging
from collections.abc import MutableMapping, MutableSequence
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Any

import tomli_w
import tomlkit
from pydantic import ValidationError

from cutnest.expand import expand
from cutnest.loader import ProjectError, _format_validation_error
from cutnest.model import Options, Project
from cutnest.pack.base import Solution
from cutnest.pack.cut_metrics import estimate_manual_cut_metrics
from cutnest.pack.refine import leftovers, supports_stages
from cutnest.pack.registry import pool_for, prepare_strategy
from cutnest.pack.validate import validate_solution
from cutnest.params import ParamError, substitute_params
from cutnest.units import to_mm

logger = logging.getLogger(__name__)


class EngineUnavailable(RuntimeError):
    """The PackingSolver binary needed for `cut_method` is not installed."""


def coerce_dim(value: Any) -> float | str:
    """Coerce a dimension cell to a float, leaving ``"param.<id>"`` refs as-is.

    The grid editors store dimensions as text so a part can reference a tunable
    ``param.*`` dimension; plain numbers still round-trip to floats.
    """
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip()
    try:
        return float(s)
    except ValueError:
        return s


def project_from_raw(raw: dict[str, Any]) -> Project:
    """Validate a TOML-shaped dict into a `Project`, resolving ``param.*`` refs.

    Mirrors `loader.load_project` but starts from an in-memory dict (the GUI's
    form state): normalise inch dimensions to mm (`to_mm`, keyed off
    ``[project].units``), resolve params, then validate. Raises `ProjectError`
    with the same human-readable formatting the CLI uses.
    """
    try:
        normalised = to_mm(raw)
    except (ValueError, ZeroDivisionError, TypeError) as e:
        raise ProjectError(f"invalid measurement: {e}") from e
    try:
        resolved = substitute_params(normalised)
    except ParamError as e:
        raise ProjectError(f"invalid project:\n  - {e}") from e
    try:
        return Project.model_validate(resolved)
    except ValidationError as e:
        # `_format_validation_error` takes a path purely for its header line.
        raise ProjectError(_format_validation_error("project", e)) from e


def raw_to_toml(raw: dict[str, Any]) -> str:
    """Serialize a TOML-shaped dict to a TOML string for download/round-trip."""
    return tomli_w.dumps(_strip_none(raw))


def update_project_toml(source: str, previous: dict[str, Any], current: dict[str, Any]) -> str:
    """Apply GUI edits to a TOML document without discarding unrelated content."""
    document = tomlkit.parse(source)

    def update(target: Any, old: Any, new: Any) -> None:
        if isinstance(target, MutableMapping) and isinstance(old, dict) and isinstance(new, dict):
            for key in old.keys() - new.keys():
                if key in target:
                    del target[key]
            for key, value in new.items():
                if key in old and old[key] == value:
                    continue
                if key in old and key in target:
                    existing = target[key]
                    if (
                        isinstance(existing, MutableMapping)
                        and isinstance(old[key], dict)
                        and isinstance(value, dict)
                    ) or (
                        isinstance(existing, MutableSequence)
                        and isinstance(old[key], list)
                        and isinstance(value, list)
                    ):
                        update(existing, old[key], value)
                        continue
                target[key] = value
        elif (
            isinstance(target, MutableSequence) and isinstance(old, list) and isinstance(new, list)
        ):
            before = [json.dumps(item, sort_keys=True) for item in old]
            after = [json.dumps(item, sort_keys=True) for item in new]
            changes = SequenceMatcher(None, before, after, autojunk=False).get_opcodes()
            for tag, i1, i2, j1, j2 in reversed(changes):
                if tag == "equal":
                    continue
                if tag == "replace" and i2 - i1 == j2 - j1:
                    for index, replacement in zip(range(i1, i2), new[j1:j2], strict=True):
                        if isinstance(target[index], MutableMapping) and isinstance(
                            replacement, dict
                        ):
                            update(target[index], old[index], replacement)
                        else:
                            target[index] = replacement
                else:
                    for index in reversed(range(i1, i2)):
                        del target[index]
                    for index, item in enumerate(new[j1:j2], start=i1):
                        target.insert(index, item)

    update(document, previous, current)
    return tomlkit.dumps(document)


def rows_to_table(rows: list[dict[str, Any]], build: Any) -> dict[str, Any]:
    """Turn a list of editor rows into an id-keyed TOML table.

    Rows with a blank/missing ``id`` are dropped (the trailing empty row a
    dynamic editor always leaves). ``build(row)`` returns the value dict for
    each kept id.
    """
    table: dict[str, Any] = {}
    for row in rows:
        rid = (row.get("id") or "").strip()
        if rid:
            table[rid] = build(row)
    return table


def _strip_none(obj: Any) -> Any:
    """Recursively drop ``None`` values; TOML has no null and the model
    treats a missing optional key the same as an explicit null."""
    if isinstance(obj, dict):
        return {k: _strip_none(v) for k, v in obj.items() if v is not None}
    if isinstance(obj, list):
        return [_strip_none(v) for v in obj]
    return obj


def solve(
    project: Project,
    options: Options,
    *,
    prototype_first: bool | None = None,
    prototype_fill: bool = True,
) -> Solution:
    """Run the full pack pipeline (expand -> strategy.solve) and return the
    solution. Raises `EngineUnavailable` if the engine binary is missing."""
    plan = expand(project)
    pool = pool_for(options.cut_method)
    if not pool:
        raise EngineUnavailable(f"no packing engine for cut_method {options.cut_method!r}")
    strategy = pool[0]
    if not strategy.available():
        raise EngineUnavailable(
            "the PackingSolver binary was not found. Build it with "
            "`cutnest-install-packsolver`, or point $CUTNEST_PACKINGSOLVER_BIN "
            "at an existing PackingSolver binary directory."
        )
    strategy = prepare_strategy(
        strategy,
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
    return strategy.solve(plan, options)


@dataclass(frozen=True)
class SettingsTrial:
    options: Options
    solution: Solution
    searched_stages: int


@dataclass(frozen=True)
class SettingsChoice:
    label: str
    trial: SettingsTrial


@dataclass(frozen=True)
class SettingsResult:
    selected: SettingsTrial
    trials: tuple[SettingsTrial, ...]
    warnings: tuple[str, ...] = ()
    baseline: SettingsTrial | None = None
    choices: tuple[SettingsChoice, ...] = ()


def optimize_settings(
    project: Project, options: Options, *, prototype_fill: bool = True
) -> SettingsResult:
    """Compare stage limits/directions, preserving the chosen material objective."""
    if options.cut_method != "guillotine":
        raise ProjectError("Settings comparison is available for guillotine cutting only.")
    pool = pool_for(options.cut_method)
    if not pool or not pool[0].available():
        raise EngineUnavailable("The PackingSolver binary is required to compare settings.")
    plan = expand(project)
    prototypes = any(asm.enabled and asm.prototype for asm in project.assembly.values())
    trials: list[SettingsTrial] = []
    fallback: SettingsTrial | None = None
    current_trials: list[SettingsTrial] = []
    directions = (
        ("any", "horizontal", "vertical") if options.first_cut == "any" else (options.first_cut,)
    )
    candidates = [options]
    candidates.extend(
        options.model_copy(update={"cut_stages": stages, "first_cut": direction})
        for stages in (2, 3)
        for direction in directions
        if (stages, direction) != (options.cut_stages, options.first_cut)
    )
    for requested in candidates:
        for _ in range(8):
            candidate = requested
            strategy = prepare_strategy(
                pool_for(options.cut_method)[0],
                project,
                candidate,
                prototype_first=prototypes,
                prototype_fill=prototype_fill,
                compare_settings=False,
            )
            solution = strategy.solve(plan, candidate)
            violations = validate_solution(solution, plan, candidate)
            if violations:
                logger.warning("settings candidate rejected: %s", violations[0])
                continue
            trial = SettingsTrial(candidate, solution, requested.cut_stages)
            if requested is options and fallback is None:
                fallback = trial
            if all(supports_stages(sheet, candidate) for sheet in solution.sheets):
                simpler = candidate.model_copy(update={"cut_stages": 2})
                if all(supports_stages(sheet, simpler) for sheet in solution.sheets):
                    candidate = simpler
                trial = SettingsTrial(candidate, solution, requested.cut_stages)
                trials.append(trial)
                if requested is options:
                    current_trials.append(trial)

    if not current_trials:
        if fallback is None:
            raise ProjectError("The current settings produced no valid cutting plan.")
        return SettingsResult(
            fallback,
            (fallback,),
            ("Could not independently verify the current staging; kept the current plan.",),
        )

    def rank(trial: SettingsTrial) -> tuple[int, int, float, int, float, int, int, float, int]:
        solution = trial.solution
        primary = (
            solution.total_cost(plan.stocks)
            if options.objective == "cost"
            else float(solution.sheets_used)
        )
        if primary is None and solution.sheets:
            raise ProjectError("Cost optimization requires priced stock.")
        work = estimate_manual_cut_metrics(solution.sheets, kerf=options.kerf)
        return (
            len(solution.unplaced),
            sum(solution.extra_stock.values()),
            primary or 0.0,
            solution.sheets_used,
            sum(sheet.total_area for sheet in solution.sheets),
            work.job_settings,
            work.cuts,
            -leftovers(solution.sheets, options).concentration,
            trial.options.cut_stages,
        )

    eligible = [(rank(trial), trial) for trial in trials]
    baseline = min(current_trials, key=rank)
    baseline_rank = rank(baseline)
    material_rank = min(key[:5] for key, _ in eligible)
    same_material = [(key, trial) for key, trial in eligible if key[:5] == material_rank]
    frontier = [
        (key, trial)
        for key, trial in same_material
        if not any(
            other[5] <= key[5] and other[6] <= key[6] and (other[5] < key[5] or other[6] < key[6])
            for other, _ in same_material
        )
    ]
    selected = min(frontier, key=lambda item: item[0])[1]
    fewest_cuts = min(frontier, key=lambda item: (item[0][6], item[0][5], item[0][7], item[0][8]))[
        1
    ]
    named = [
        ("Fewest estimated settings", selected),
        ("Fewest cuts", fewest_cuts),
    ]
    if baseline_rank[:5] == material_rank:
        named.append(("Current-setting baseline", baseline))
    choices: list[SettingsChoice] = []
    for label, trial in named:
        for index, choice in enumerate(choices):
            if choice.trial.options == trial.options and choice.trial.solution == trial.solution:
                choices[index] = SettingsChoice(f"{choice.label} / {label}", choice.trial)
                break
        else:
            choices.append(SettingsChoice(label, trial))
    return SettingsResult(selected, tuple(trials), baseline=baseline, choices=tuple(choices))
