"""Load and validate a `cutlist.toml` project file."""

from __future__ import annotations

import tomllib
from pathlib import Path

from pydantic import ValidationError

from cutnest.model import Project


class ProjectError(Exception):
    """Raised when a project file cannot be loaded or fails validation."""


def load_project(path: str | Path) -> Project:
    """Read `path` as TOML and return a validated `Project`."""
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
        return Project.model_validate(raw)
    except ValidationError as e:
        raise ProjectError(_format_validation_error(p, e)) from e


def _format_validation_error(path: Path, err: ValidationError) -> str:
    lines = [f"invalid project file {path}:"]
    for issue in err.errors():
        loc = ".".join(str(part) for part in issue["loc"]) or "<root>"
        lines.append(f"  - {loc}: {issue['msg']}")
    return "\n".join(lines)
