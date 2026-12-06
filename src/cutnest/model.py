"""Typed project model parsed from a `cutlist.toml` file."""

from __future__ import annotations

import warnings
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

CutMethod = Literal["guillotine", "free"]
Grain = Literal["length", "width"]
# Part edges, in the part's own frame (length horizontal, width vertical).
# `left`/`right` band the length axis; `top`/`bottom` band the width axis.
Edge = Literal["top", "bottom", "left", "right"]
_LENGTH_EDGES = frozenset({"left", "right"})

PositiveFloat = Annotated[float, Field(gt=0)]
NonNegativeFloat = Annotated[float, Field(ge=0)]
PositiveInt = Annotated[int, Field(gt=0)]
NonNegativeInt = Annotated[int, Field(ge=0)]


class Oversize(BaseModel):
    """Extra material added to a part on each axis (trimmed off later)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    length: NonNegativeFloat = 0.0
    width: NonNegativeFloat = 0.0


class Banding(BaseModel):
    """An edge-banding tape/strip applied to part edges.

    ``thickness`` (mm) is glued onto a banded edge, so the part is *cut* that
    much smaller on that edge to hit its finished dimension. ``cost`` is per
    linear meter of band (surfaced in the banding BOM)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    thickness: PositiveFloat
    cost: NonNegativeFloat | None = None
    name: str | None = None


class ProjectMeta(BaseModel):
    """`[project]` block."""

    model_config = ConfigDict(extra="forbid")

    name: str
    # Input units. Dimensions are normalised to mm at load (see cutnest.units);
    # "inch" also accepts fractional strings like "23 1/2". Output is in mm.
    units: Literal["mm", "inch"] = "mm"


class Param(BaseModel):
    """A tunable dimension referenced from parts as ``"param.<id>"``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    value: PositiveFloat  # nominal dimension used when optimization is off
    min: PositiveFloat
    max: PositiveFloat
    step: PositiveFloat = 5.0

    @model_validator(mode="after")
    def _check_bounds(self) -> Param:
        if self.min > self.max:
            raise ValueError(f"param {self.id!r}: min ({self.min}) must be <= max ({self.max})")
        if not (self.min <= self.value <= self.max):
            raise ValueError(
                f"param {self.id!r}: value ({self.value}) must lie in [{self.min}, {self.max}]"
            )
        return self

    def grid(self) -> list[float]:
        """Discrete sweep values: ``min..max`` by ``step``, nominal and max guaranteed, sorted."""
        out: list[float] = []
        n = int((self.max - self.min) / self.step + 1e-9)
        for i in range(n + 1):
            out.append(round(self.min + i * self.step, 6))
        for extra in (self.max, self.value):
            if not any(abs(extra - v) < 1e-6 for v in out):
                out.append(round(extra, 6))
        return sorted(out)


class Stock(BaseModel):
    """One kind of sheet stock the cutter can draw from."""

    model_config = ConfigDict(extra="forbid")

    id: str
    material: str = "unknown"
    length: PositiveFloat
    width: PositiveFloat
    thickness: PositiveFloat
    quantity: NonNegativeInt
    grain: Grain | None = None
    cost: NonNegativeFloat | None = None
    purchase: bool = False
    # True for reclaimed scrap fed back as input (declared in [offcut.<id>],
    # merged into the stock pool): a free, limited bin the solver consumes
    # before opening fresh stock.
    is_offcut: bool = False


class Part(BaseModel):
    """One rectangular piece that needs to be cut from a sheet."""

    model_config = ConfigDict(extra="forbid")

    id: int | None = None
    name: str
    length: PositiveFloat
    width: PositiveFloat
    quantity: PositiveInt
    # Material name (matches a stock `material`); "a|b" lists compatible
    # alternatives, of which only the first drives packing.
    stock: str
    # Face-grain direction. Set it to lock the part's orientation to the
    # sheet's grain; leave unset to let the part rotate freely.
    grain: Grain | None = None
    oversize: Oversize | None = None
    # Edge -> banding id. left/right band the length axis; top/bottom the width.
    banding: dict[Edge, str] | None = None

    @model_validator(mode="before")
    @classmethod
    def _require_material(cls, data: Any) -> Any:
        if isinstance(data, dict) and not data.get("stock"):
            raise ValueError(
                f"part {data.get('name')!r} has no material; set `stock` to one of the "
                "stock materials"
            )
        return data

    @field_validator("oversize", mode="before")
    @classmethod
    def _normalize_oversize(cls, v: Any) -> Any:
        if v is None or isinstance(v, Oversize):
            return v
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return {"length": float(v), "width": float(v)}
        return v

    @property
    def primary_material(self) -> str:
        return self.stock.split("|")[0].strip()

    @property
    def compatible_materials(self) -> list[str]:
        return [m.strip() for m in self.stock.split("|") if m.strip()]


class Assembly(BaseModel):
    """A logical group of parts that belong together (e.g. one cabinet)."""

    model_config = ConfigDict(extra="forbid")

    id: str
    parts: list[Part]
    quantity: PositiveInt = 1
    prototype: bool = False
    enabled: bool = True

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

    kerf: NonNegativeFloat = 0.0
    # Extra clearance reserved between parts on top of the kerf (mm). For CNC /
    # free nesting this covers tabs and tool radius; the gap parts are spaced by
    # is kerf + part_spacing.
    part_spacing: NonNegativeFloat = 0.0
    cut_method: CutMethod = "guillotine"
    # What to minimize: "sheets" (fewest sheets) or "cost" (cheapest total stock
    # spend, using each stock's `cost`). "cost" needs every stock priced.
    objective: Literal["sheets", "cost"] = "sheets"
    # Guillotine cut stages: 2 (head-saw: one rip pass then one crosscut pass)
    # or 3 (panel saw, the richer default). Ignored for cut_method="free".
    cut_stages: Literal[2, 3] = 3
    # Direction of the first guillotine cut (PackingSolver's first-stage
    # orientation): "any" lets the solver choose, "horizontal"/"vertical" force
    # it -- pick the one matching your saw's rip-vs-crosscut-first workflow.
    # Ignored for cut_method="free".
    first_cut: Literal["any", "horizontal", "vertical"] = "any"
    # Opt-in: compare guillotine layouts and prefer fewer distinct repeat-stop
    # settings, then fewer saw passes, after the primary objective.
    prefer_fewer_cuts: bool = False
    trim_edge: NonNegativeFloat = 0.0
    # Offcut short-edge bounds (mm) for recoverable-scrap accounting.
    # Pieces below min are too narrow to reuse; pieces above max are re-stocked
    # as sheet material rather than tracked as scrap (None = no upper bound).
    min_reusable_side: NonNegativeFloat = 100.0
    max_reusable_side: PositiveFloat | None = None
    # PackingSolver time budget in seconds. 0 starts at 1 s; an empty free-cut
    # material group retries at the 10 s cap. Positive values override the
    # default up to that cap (see resolve_time_limit).
    deep_budget: NonNegativeFloat = 0.0

    @model_validator(mode="before")
    @classmethod
    def _migrate_legacy_keys(cls, data: Any) -> Any:
        """Migrate old option names and ignore obsolete work-time settings."""
        if not isinstance(data, dict):
            return data
        data = dict(data)
        if "allow_rotation" in data:
            if not data["allow_rotation"]:
                warnings.warn(
                    "[options].allow_rotation is obsolete and ignored; "
                    "ungrained parts can rotate, while grained parts follow the stock grain",
                    UserWarning,
                    stacklevel=2,
                )
            data.pop("allow_rotation")
        for old, new in (("min_offcut_to_track", "min_reusable_side"),):
            if old not in data:
                continue
            if new in data:
                raise ValueError(f"set either {new!r} or the deprecated {old!r}, not both")
            warnings.warn(
                f"[options].{old} is deprecated; rename it to {new!r}",
                DeprecationWarning,
                stacklevel=2,
            )
            data = {**data, new: data[old]}
            data.pop(old)
        if "work" in data:
            warnings.warn(
                "[options].work is obsolete and ignored; manual work is now counted "
                "as repeat-stop settings and cuts",
                UserWarning,
                stacklevel=2,
            )
            data.pop("work")
        if "respect_grain" in data:
            warnings.warn(
                "[options].respect_grain is obsolete and ignored; a part's `grain` now "
                "always locks its orientation, and parts without `grain` rotate freely",
                UserWarning,
                stacklevel=2,
            )
            data.pop("respect_grain")
        return data

    @model_validator(mode="after")
    def _validate_reusable_bounds(self) -> Options:
        if self.max_reusable_side is not None and self.max_reusable_side < self.min_reusable_side:
            raise ValueError(
                f"max_reusable_side ({self.max_reusable_side}) must be >= "
                f"min_reusable_side ({self.min_reusable_side})"
            )
        return self


def banding_shrink(part: Part, catalog: dict[str, Banding]) -> tuple[float, float]:
    """Thickness ``(length_shrink, width_shrink)`` subtracted from a part's cut
    size: a banded edge gets material glued back on, so the part is cut smaller
    to finish at its declared dimension. ``left``/``right`` shrink the length,
    ``top``/``bottom`` shrink the width. Assumes band ids are validated."""
    dl = dw = 0.0
    for edge, bid in (part.banding or {}).items():
        thickness = catalog[bid].thickness
        if edge in _LENGTH_EDGES:
            dl += thickness
        else:
            dw += thickness
    return dl, dw


def _validate_part_fits(
    p: Part,
    aid: str,
    primary: str,
    stocks: dict[str, Stock],
    trim: float,
    options: Options,
    banding: dict[str, Banding],
) -> None:
    pool = [s for s in stocks.values() if s.material == primary and not s.is_offcut]
    shrink_l, shrink_w = banding_shrink(p, banding)
    final_l = p.length + (p.oversize.length * 2 if p.oversize else 0.0) - shrink_l
    final_w = p.width + (p.oversize.width * 2 if p.oversize else 0.0) - shrink_w

    def fits_stock(stk: Stock) -> bool:
        if p.grain is not None:
            orientations = (p.grain != (stk.grain or "length"),)
        else:
            orientations = (False, True)
        return any(
            (final_w if rotated else final_l) <= stk.length - 2 * trim
            and (final_l if rotated else final_w) <= stk.width - 2 * trim
            for rotated in orientations
        )

    fits = any(fits_stock(stk) for stk in pool)
    if not fits:
        best = max(pool, key=lambda s: s.length * s.width, default=None)
        if best is None:
            raise ValueError(
                f"part {p.name!r} in assembly {aid!r} references unknown material {primary!r}"
            )
        usable_l = best.length - 2 * trim
        usable_w = best.width - 2 * trim
        raise ValueError(
            f"part {p.name!r} in assembly {aid!r} "
            f"({final_l}x{final_w}) does not fit on stock "
            f"with material {primary!r} "
            f"(largest: {best.length}x{best.width}, "
            f"usable {usable_l}x{usable_w} after trim_edge={trim})"
        )


def migrate_assembly_stock(raw: dict[str, Any]) -> None:
    """Move a legacy assembly-level ``stock`` default onto every part of that
    assembly lacking its own ``stock`` (in place), warning once per assembly.
    Materials are now chosen explicitly per part."""
    assemblies = raw.get("assembly")
    if not isinstance(assemblies, dict):
        return
    for aid, asm in assemblies.items():
        if not isinstance(asm, dict) or "stock" not in asm:
            continue
        default = asm.pop("stock")
        warnings.warn(
            f"[assembly.{aid}].stock is obsolete; copied {default!r} to each of its parts "
            "without a `stock` (set the material on every part instead)",
            UserWarning,
            stacklevel=2,
        )
        for part in asm.get("parts") or []:
            if isinstance(part, dict) and not part.get("stock"):
                part["stock"] = default


class Project(BaseModel):
    """Full parsed `cutlist.toml`."""

    model_config = ConfigDict(extra="forbid")

    project: ProjectMeta
    stock: dict[str, Stock]
    assembly: dict[str, Assembly]
    banding: dict[str, Banding] = Field(default_factory=dict)
    param: dict[str, Param] = Field(default_factory=dict)
    options: Options = Field(default_factory=Options)

    @property
    def offcut_ids(self) -> frozenset[str]:
        """Ids of the reclaimed-offcut bins merged into the stock pool."""
        return frozenset(sid for sid, stk in self.stock.items() if stk.is_offcut)

    @model_validator(mode="before")
    @classmethod
    def _inject_table_ids(cls, data: Any) -> Any:
        """Copy the `[stock.<id>]` / `[assembly.<id>]` / `[param.<id>]` /
        `[banding.<id>]` keys into the values, and fold `[offcut.<id>]` blocks
        into the stock pool as free, offcut-flagged bins so one stock universe
        serves the solver, validation, reporting, and rendering."""
        if not isinstance(data, dict):
            return data
        migrate_assembly_stock(data)
        for section in ("stock", "assembly", "param", "banding"):
            table = data.get(section)
            if isinstance(table, dict):
                for key, value in table.items():
                    if isinstance(value, dict):
                        value.setdefault("id", key)
        offcuts = data.get("offcut")
        if isinstance(offcuts, dict):
            stock = data.setdefault("stock", {})
            if isinstance(stock, dict):
                for key, value in offcuts.items():
                    if not isinstance(value, dict):
                        continue
                    if key in stock:
                        raise ValueError(
                            f"offcut id {key!r} collides with a stock id; give offcuts distinct ids"
                        )
                    stock[key] = {
                        **value,
                        "id": key,
                        "is_offcut": True,
                        "cost": 0.0,
                        "quantity": value.get("quantity", 1),
                    }
            data = {k: v for k, v in data.items() if k != "offcut"}
        return data

    @model_validator(mode="after")
    def _cross_references(self) -> Project:
        if not self.stock:
            raise ValueError("project must define at least one [stock.<id>] block")
        if not self.assembly:
            raise ValueError("project must define at least one [assembly.<id>] block")
        if not any(asm.enabled for asm in self.assembly.values()):
            raise ValueError("include at least one assembly in the plan")
        trim = self.options.trim_edge
        for sid, stk in self.stock.items():
            if 2 * trim >= stk.length or 2 * trim >= stk.width:
                raise ValueError(
                    f"trim_edge={trim} leaves no usable area on stock {sid!r} "
                    f"({stk.length}x{stk.width})"
                )

        if self.options.objective == "cost":
            unpriced = [sid for sid, stk in self.stock.items() if stk.cost is None]
            if unpriced:
                raise ValueError(
                    f"objective='cost' needs every stock priced; missing cost on stock {unpriced!r}"
                )

        known_materials = {s.material for s in self.stock.values()}
        for material in known_materials:
            stocks = [s for s in self.stock.values() if s.material == material]
            if len({s.thickness for s in stocks}) > 1:
                raise ValueError(
                    f"material {material!r} contains different thicknesses; "
                    "give each thickness a distinct material name"
                )
            purchase = [s for s in stocks if s.purchase and not s.is_offcut]
            if len(purchase) > 1:
                raise ValueError(f"material {material!r} has more than one purchase sheet")
            if any(s.purchase and s.is_offcut for s in stocks):
                raise ValueError(f"material {material!r}: an offcut cannot be a purchase sheet")
        for aid, asm in self.assembly.items():
            if not asm.enabled:
                continue
            for p in asm.parts:
                primary = p.primary_material
                if not primary:
                    raise ValueError(f"part {p.name!r} in assembly {aid!r} has no material")
                for mat in p.compatible_materials:
                    if mat not in known_materials:
                        raise ValueError(
                            f"part {p.name!r} in assembly {aid!r} references "
                            f"unknown material {mat!r}"
                        )
                self._validate_banding(p, aid)
                _validate_part_fits(p, aid, primary, self.stock, trim, self.options, self.banding)
        return self

    def _validate_banding(self, p: Part, aid: str) -> None:
        """Every banded edge must reference a defined [banding.<id>], and the
        band thickness must not consume the whole part dimension."""
        if not p.banding:
            return
        for edge, bid in p.banding.items():
            if bid not in self.banding:
                raise ValueError(
                    f"part {p.name!r} in assembly {aid!r} bands edge {edge!r} with "
                    f"unknown banding {bid!r} (no [banding.{bid}] block)"
                )
        shrink_l, shrink_w = banding_shrink(p, self.banding)
        if shrink_l >= p.length or shrink_w >= p.width:
            raise ValueError(
                f"part {p.name!r} in assembly {aid!r}: banding "
                f"({shrink_l} off length, {shrink_w} off width) leaves no material "
                f"(part is {p.length}x{p.width})"
            )

    def stocks_for_material(self, material: str) -> list[Stock]:
        """All stock entries whose `material` field equals `material`."""
        return [s for s in self.stock.values() if s.material == material]

    def stocks_for(self, assembly_id: str, part: Part) -> list[Stock]:
        """Stock pool for a part (all entries sharing the part's primary material)."""
        return self.stocks_for_material(part.primary_material)

    def resolved_stock_for(self, assembly_id: str, part: Part) -> Stock:
        """Return the first stock in the material pool for this part."""
        return self.stocks_for(assembly_id, part)[0]

    @property
    def targets(self) -> list[Target]:
        """Assembly quantities as Target objects (used by expand and tests)."""
        return [
            Target(assembly=aid, quantity=asm.quantity)
            for aid, asm in self.assembly.items()
            if asm.enabled
        ]
