"""Input units: accept inch / fractional dimensions, normalise to millimetres.

CutNest computes entirely in mm. A project may declare ``units = "inch"`` in
``[project]`` and give dimensions as plain numbers or fractional strings
("23", "23.5", "23 1/2", "23-1/2", "1/2"); :func:`to_mm` rewrites the raw TOML
dict to mm before validation, so the model and solver never see inches. Output
is currently always mm (inch-formatted output is a follow-up).
"""

from __future__ import annotations

from typing import Any

MM_PER_INCH = 25.4

# Keys whose values are physical lengths (converted on an inch project). Counts
# (quantity), money (cost), and enums/bools are deliberately excluded.
_DIMENSION_KEYS = frozenset(
    {
        "length", "width", "thickness", "kerf", "trim_edge", "oversize",
        "min_reusable_side", "max_reusable_side", "part_spacing",
        "value", "min", "max", "step",  # [param.*] dimension bounds
    }
)


def parse_measure(value: Any) -> float:
    """Parse a dimension in the source unit: a number, or a fractional string
    like "23 1/2", "23-1/2", "1/2", "23.5". Raises ``ValueError`` otherwise."""
    if isinstance(value, bool):
        raise ValueError(f"expected a measurement, got boolean {value!r}")
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str):
        raise ValueError(f"expected a measurement, got {value!r}")
    text = value.strip().rstrip('"').replace("-", " ").strip()
    if not text:
        raise ValueError(f"empty measurement {value!r}")
    total = 0.0
    for token in text.split():
        if "/" in token:
            num, _, den = token.partition("/")
            total += float(num) / float(den)
        else:
            total += float(token)
    return total


def _is_scalar_measure(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        return True
    # Strings are measures unless they're a "param.<id>" reference (resolved
    # later; the param block's own bounds carry the convertible numbers).
    return isinstance(value, str) and not value.startswith("param.")


def _convert(node: Any) -> Any:
    if isinstance(node, dict):
        return {
            k: (parse_measure(v) * MM_PER_INCH if k in _DIMENSION_KEYS and _is_scalar_measure(v)
                else _convert(v))
            for k, v in node.items()
        }
    if isinstance(node, list):
        return [_convert(x) for x in node]
    return node


def to_mm(raw: dict[str, Any]) -> dict[str, Any]:
    """Return ``raw`` with every dimension converted to mm when the project
    declares ``units = "inch"``; a millimetre project is returned unchanged."""
    units = raw.get("project", {}).get("units", "mm") if isinstance(raw, dict) else "mm"
    if units != "inch":
        return raw
    return _convert(raw)
