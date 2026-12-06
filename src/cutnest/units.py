"""Input units: accept inch / fractional dimensions, normalise to millimetres.

CutNest computes entirely in mm. A project may declare ``units = "inch"`` in
``[project]`` and give dimensions as plain numbers or fractional strings
("23", "23.5", "23 1/2", "23-1/2", "1/2"); :func:`to_mm` rewrites the raw TOML
dict to mm before validation, so the model and solver never see inches. Output
is displayed in the project's chosen units.
"""

from __future__ import annotations

from typing import Any

MM_PER_INCH = 25.4

# Keys whose values are physical lengths (converted on an inch project). Counts
# (quantity), money (cost), and enums/bools are deliberately excluded.
_DIMENSION_KEYS = frozenset(
    {
        "length",
        "width",
        "thickness",
        "kerf",
        "trim_edge",
        "oversize",
        "min_reusable_side",
        "max_reusable_side",
        "part_spacing",
        "value",
        "min",
        "max",
        "step",  # [param.*] dimension bounds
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
            k: (
                parse_measure(v) * MM_PER_INCH
                if k in _DIMENSION_KEYS and _is_scalar_measure(v)
                else _convert(v)
            )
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


# --- output formatting: render internal mm in the project's units ---

_MM2_PER_SQ_FT = 304.8 * 304.8  # 1 ft^2 in mm^2
FEET_PER_METER = 3.280839895


def from_mm(mm: float, units: str) -> float:
    """Convert an internal mm length to the project's display unit."""
    return mm / MM_PER_INCH if units == "inch" else mm


def length_suffix(units: str) -> str:
    return "in" if units == "inch" else "mm"


def fmt_length(mm: float, units: str) -> str:
    """Format a length value (no unit suffix): integer mm, or 3-dp inches."""
    return f"{mm / MM_PER_INCH:.3f}" if units == "inch" else f"{mm:.0f}"


def fmt_precise_length(mm: float, units: str) -> str:
    """Format a cutting dimension with up to six decimal places."""
    text = f"{from_mm(mm, units):.6f}".rstrip("0").rstrip(".")
    return "0" if text == "-0" else text


def fmt_dims(length_mm: float, width_mm: float, units: str) -> str:
    """``"596 x 298 mm"`` / ``"23.500 x 11.750 in"``."""
    return f"{fmt_length(length_mm, units)} x {fmt_length(width_mm, units)} {length_suffix(units)}"


def fmt_area(mm2: float, units: str) -> str:
    """Area in the project's unit system: m^2 (mm) or ft^2 (inch)."""
    if units == "inch":
        return f"{mm2 / _MM2_PER_SQ_FT:.2f} ft^2"
    return f"{mm2 / 1e6:.2f} m^2"


def fmt_run_meters(meters: float, units: str) -> str:
    """A linear run already in metres (e.g. banding BOM): m (mm) or ft (inch)."""
    if units == "inch":
        return f"{meters * FEET_PER_METER:.2f} ft"
    return f"{meters:.2f} m"
