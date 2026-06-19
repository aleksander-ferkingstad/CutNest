"""Load and validate a `cutlist.toml` project file."""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from cutnest.model import Project
from cutnest.params import ParamError, substitute_params
from cutnest.units import to_mm


class ProjectError(Exception):
    """Raised when a project file cannot be loaded or fails validation."""


def load_raw(path: str | Path) -> dict[str, Any]:
    """Read `path` as TOML and return the raw dict (param refs unresolved).

    The parametric optimizer needs the unresolved dict so it can re-substitute
    each candidate dimension set; normal callers should use `load_project`.

    Dimensions are normalised to mm here (when ``units = "inch"``) so every
    downstream consumer — validation and the param sweep alike — works in mm.
    """
    p = Path(path)
    try:
        with p.open("rb") as f:
            raw = tomllib.load(f)
    except FileNotFoundError as e:
        raise ProjectError(f"project file not found: {p}") from e
    except OSError as e:
        raise ProjectError(f"cannot read project file {p}: {e}") from e
    except tomllib.TOMLDecodeError as e:
        raise ProjectError(f"invalid TOML in {p}: {e}") from e
    try:
        return to_mm(raw)
    except (ValueError, ZeroDivisionError, TypeError) as e:
        raise ProjectError(f"invalid measurement in {p}: {e}") from e


def load_project(path: str | Path) -> Project:
    """Read `path` as TOML and return a validated `Project`.

    String dimensions of the form ``"param.<id>"`` are resolved to each param's
    nominal ``value`` before validation; the `[param.*]` definitions are retained
    on the project for `--optimize-params`.
    """
    p = Path(path)
    raw = load_raw(p)
    try:
        resolved = substitute_params(raw)
    except ParamError as e:
        raise ProjectError(f"invalid project file {p}:\n  - {e}") from e
    try:
        return Project.model_validate(resolved)
    except ValidationError as e:
        raise ProjectError(_format_validation_error(p, e)) from e


def _format_validation_error(path: str | Path, err: ValidationError) -> str:
    lines = [f"invalid project file {path}:"]
    for issue in err.errors():
        loc = ".".join(str(part) for part in issue["loc"]) or "<root>"
        lines.append(f"  - {loc}: {issue['msg']}")
    return "\n".join(lines)
