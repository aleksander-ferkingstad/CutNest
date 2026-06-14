"""Typed project model parsed from a `cutlist.toml` file."""

from __future__ import annotations

import warnings
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

Optimizer = Literal["waste", "cuts"]
CutMethod = Literal["guillotine", "free"]
Grain = Literal["length", "width"]

PositiveFloat = Annotated[float, Field(gt=0)]
NonNegativeFloat = Annotated[float, Field(ge=0)]
PositiveInt = Annotated[int, Field(gt=0)]


class Oversize(BaseModel):
    """Extra material added to a part on each axis (trimmed off later)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    length: NonNegativeFloat = 0.0
    width: NonNegativeFloat = 0.0


class ProjectMeta(BaseModel):
    """`[project]` block."""

    model_config = ConfigDict(extra="forbid")

    name: str
    units: Literal["mm"] = "mm"


class Stock(BaseModel):
    """One kind of sheet stock the cutter can draw from."""

    model_config = ConfigDict(extra="forbid")

    id: str
    material: str = "unknown"
    length: PositiveFloat
    width: PositiveFloat
    thickness: PositiveFloat
    quantity: PositiveInt
    grain: Grain | None = None
    cost: NonNegativeFloat | None = None


class Part(BaseModel):
    """One rectangular piece that needs to be cut from a sheet."""

    model_config = ConfigDict(extra="forbid")

    id: int | None = None
    name: str
    length: PositiveFloat
    width: PositiveFloat
    quantity: PositiveInt
    stock: str | None = None
    grain: Grain | None = None
    oversize: Oversize | None = None

    @field_validator("oversize", mode="before")
    @classmethod
    def _normalize_oversize(cls, v: Any) -> Any:
        if v is None or isinstance(v, Oversize):
            return v
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return {"length": float(v), "width": float(v)}
        return v


class Assembly(BaseModel):
    """A logical group of parts that belong together (e.g. one cabinet)."""

    model_config = ConfigDict(extra="forbid")

    id: str
    stock: str | None = None
    parts: list[Part]

    @field_validator("parts")
    @classmethod
    def _at_least_one_part(cls, v: list[Part]) -> list[Part]:
        if not v:
            raise ValueError("assembly must contain at least one part")
        return v


class Target(BaseModel):
    """One entry in `[[targets]]` — how many of an assembly to produce."""

    model_config = ConfigDict(extra="forbid")

    assembly: str
    quantity: PositiveInt


class Options(BaseModel):
    """`[options]` block — solver settings."""

    model_config = ConfigDict(extra="forbid")

    # Deprecated. The runner now ranks all strategies implemented for
    # the chosen ``cut_method`` by
    # ``(sheets, part_fit_count, largest_reusable_offcut_area)``.
    # Setting this pins the run to a single strategy and skips the
    # rank, matching the pre-rank behaviour; it will be removed next
    # release. Pass ``--force-strategy`` on the CLI for the same
    # benchmarking-only pin without touching the TOML.
    optimizer: Optimizer | None = None
    kerf: NonNegativeFloat = 0.0
    cut_method: CutMethod = "guillotine"
    allow_rotation: bool = True
    respect_grain: bool = False
    trim_edge: NonNegativeFloat = 0.0
    # An offcut counts as recoverable scrap only when its shorter edge
    # falls inside [min_reusable_side, max_reusable_side] (mm).
    # - min: raise it to the smallest part width your shop will actually
    #   reuse (e.g. 50-100 mm for cabinet offcuts); the default 0
    #   disables the lower bound and lets kerf slivers count.
    # - max: pieces whose short edge exceeds this are big enough to be
    #   re-stocked as sheet material, not tracked as scrap. Default None
    #   = no upper bound.
    min_reusable_side: NonNegativeFloat = 0.0
    max_reusable_side: PositiveFloat | None = None
    # CP-SAT (orsat) time budget in seconds, per stock. Default 0 means
    # orsat doesn't run at all; the lex-rank then ranks only the
    # heuristic strategies (cuts, waste). Set a positive value to add
    # orsat to the candidate list with that solver budget; orsat is
    # warm-started from cuts by default and can only tie or improve on
    # the warm-start. Requires the ``cutnest[orsat]`` extra to be
    # installed (i.e. the ``ortools`` package).
    orsat_budget: NonNegativeFloat = 0.0

    @model_validator(mode="before")
    @classmethod
    def _migrate_legacy_keys(cls, data: Any) -> Any:
        """Accept the deprecated ``min_offcut_to_track`` alias for one release.

        Translates the old key to ``min_reusable_side`` before pydantic's
        ``extra="forbid"`` rejects it. Errors out if both are set so
        config drift can't sneak through silently. Also warns on the
        deprecated ``optimizer`` field, which is still parsed but no
        longer the recommended way to choose a strategy.
        """
        if isinstance(data, dict) and "min_offcut_to_track" in data:
            if "min_reusable_side" in data:
                raise ValueError(
                    "set either 'min_reusable_side' or the deprecated "
                    "'min_offcut_to_track', not both"
                )
            warnings.warn(
                "[options].min_offcut_to_track is deprecated; rename it to 'min_reusable_side'",
                DeprecationWarning,
                stacklevel=2,
            )
            data = {**data, "min_reusable_side": data["min_offcut_to_track"]}
            data.pop("min_offcut_to_track")
        if isinstance(data, dict) and data.get("optimizer") is not None:
            warnings.warn(
                "[options].optimizer is deprecated; the runner now ranks all "
                "strategies implemented for the chosen cut_method by "
                "(sheets, part_fit_count, largest_reusable_offcut_area). "
                "Remove the key to opt into auto-ranking, or pass "
                "--force-strategy on the CLI to pin one for benchmarking.",
                DeprecationWarning,
                stacklevel=2,
            )
        return data

    @model_validator(mode="after")
    def _validate_reusable_bounds(self) -> Options:
        if self.max_reusable_side is not None and self.max_reusable_side < self.min_reusable_side:
            raise ValueError(
                f"max_reusable_side ({self.max_reusable_side}) must be >= "
                f"min_reusable_side ({self.min_reusable_side})"
            )
        return self


class Project(BaseModel):
    """Full parsed `cutlist.toml`."""

    model_config = ConfigDict(extra="forbid")

    project: ProjectMeta
    stock: dict[str, Stock]
    assembly: dict[str, Assembly]
    targets: list[Target]
    options: Options = Field(default_factory=Options)

    @model_validator(mode="before")
    @classmethod
    def _inject_table_ids(cls, data: Any) -> Any:
        """Copy the `[stock.<id>]` / `[assembly.<id>]` keys into the values."""
        if not isinstance(data, dict):
            return data
        for section in ("stock", "assembly"):
            table = data.get(section)
            if isinstance(table, dict):
                for key, value in table.items():
                    if isinstance(value, dict):
                        value.setdefault("id", key)
        return data

    @model_validator(mode="after")
    def _cross_references(self) -> Project:
        if not self.stock:
            raise ValueError("project must define at least one [stock.<id>] block")
        if not self.assembly:
            raise ValueError("project must define at least one [assembly.<id>] block")
        if not self.targets:
            raise ValueError("project must define at least one [[targets]] entry")

        for t in self.targets:
            if t.assembly not in self.assembly:
                raise ValueError(f"target references unknown assembly: {t.assembly!r}")

        trim = self.options.trim_edge
        for sid, stk in self.stock.items():
            if 2 * trim >= stk.length or 2 * trim >= stk.width:
                raise ValueError(
                    f"trim_edge={trim} leaves no usable area on stock {sid!r} "
                    f"({stk.length}x{stk.width})"
                )

        for aid, asm in self.assembly.items():
            for p in asm.parts:
                stock_id = p.stock or asm.stock
                if stock_id is None:
                    raise ValueError(
                        f"part {p.name!r} in assembly {aid!r} has no stock "
                        f"(no per-part stock and no assembly default)"
                    )
                if stock_id not in self.stock:
                    raise ValueError(
                        f"part {p.name!r} in assembly {aid!r} references unknown stock {stock_id!r}"
                    )
                stk = self.stock[stock_id]
                usable_l = stk.length - 2 * trim
                usable_w = stk.width - 2 * trim
                final_l = p.length + (p.oversize.length * 2 if p.oversize else 0.0)
                final_w = p.width + (p.oversize.width * 2 if p.oversize else 0.0)
                fits = (final_l <= usable_l and final_w <= usable_w) or (
                    self.options.allow_rotation and final_l <= usable_w and final_w <= usable_l
                )
                if not fits:
                    raise ValueError(
                        f"part {p.name!r} in assembly {aid!r} "
                        f"({final_l}x{final_w}) does not fit on stock "
                        f"{stock_id!r} ({stk.length}x{stk.width}, "
                        f"usable {usable_l}x{usable_w} after trim_edge={trim})"
                    )
        return self

    def resolved_stock_for(self, assembly_id: str, part: Part) -> Stock:
        """Return the `Stock` a part will actually be cut from."""
        asm = self.assembly[assembly_id]
        stock_id = part.stock or asm.stock
        assert stock_id is not None, "guaranteed by validator"
        return self.stock[stock_id]
