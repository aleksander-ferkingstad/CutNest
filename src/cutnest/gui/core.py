"""Streamlit-free helpers for the GUI: TOML round-tripping and solving.

Kept import-light (no `streamlit`) so it can be unit-tested without a browser
session. The Streamlit layer in `app.py` builds a raw dict, hands it here for
validation/solving, and renders whatever comes back.
"""

from __future__ import annotations

import json
from collections.abc import MutableMapping, MutableSequence
from difflib import SequenceMatcher
from typing import Any

import tomli_w
import tomlkit
from pydantic import ValidationError

from cutnest.expand import expand
from cutnest.loader import ProjectError, _format_validation_error
from cutnest.model import Options, Project
from cutnest.pack.base import Solution
from cutnest.pack.registry import pool_for, prepare_strategy
from cutnest.params import ParamError, substitute_params
from cutnest.units import to_mm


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
            else any(assembly.prototype for assembly in project.assembly.values())
        ),
        prototype_fill=prototype_fill,
    )
    return strategy.solve(plan, options)
