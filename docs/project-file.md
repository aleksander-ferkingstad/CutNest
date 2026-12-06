[← Back to README](../README.md)

# Project file (`cutlist.toml`)

A project is a single TOML file with three kinds of section: **stock**,
**assemblies**, and **options**.

```toml
[project]
name  = "kitchen-cabinets"
units = "mm"

[stock.plywood-18mm]
material  = "plywood"
length    = 2420
width     = 1200
thickness = 18
quantity  = 10
purchase  = true        # buy this sheet size when more plywood is needed

[assembly.60cm-cabinet]
quantity = 5           # how many of this cabinet to build
parts = [
    { name = "side panel",   length = 720, width = 600, quantity = 2, stock = "plywood", grain = "length" },
    { name = "bottom panel", length = 600, width = 574, quantity = 1, stock = "plywood" },
    # ...
]

[options]
kerf           = 2.2
cut_method     = "guillotine"
```

See [`cutlist.toml`](../cutlist.toml) for a full annotated example.

## Sections

| Section            | Purpose                                                              |
| ------------------ | -------------------------------------------------------------------- |
| `[project]`        | Project name and units (`"mm"` or `"inch"`). |
| `[stock.<id>]`     | One block per kind of sheet stock available. Holds dimensions, material, optional grain/cost, how many sheets are on hand (`quantity`), and optional `purchase = true`. |
| `[assembly.<id>]`  | A named group of parts that belong together, plus `quantity` (how many of this assembly to build), optional `prototype = true`, and optional `enabled = false` to exclude it from the plan without deleting it (see [Assemblies](assemblies.md)). Each part has `name`, `length`, `width`, `quantity` (per assembly), `stock` (the *material* it is cut from, e.g. a 6 mm hardboard back on an 18 mm plywood carcass), and optional `id`, `grain`, `banding`, and `oversize`. |
| `[options]`        | Solver settings: `kerf`, `part_spacing`, `cut_method` (`"guillotine"` or `"free"`), `objective` (`"sheets"` or `"cost"`), `prefer_fewer_cuts`, optional `trim_edge` / `min_reusable_side` / `max_reusable_side` / `deep_budget`. Cost optimization requires prices for every full stock type. |

Stock and reclaimed offcuts with the same exact `material` form a group from
which parts with that material can be cut. All entries in a group must have the
same thickness; use distinct material names for different thicknesses. For
different full-sheet sizes, the sheets objective favors fewer sheets, while
the cost objective can choose more sheets when they cost less.

When inventory is insufficient, the plan includes additional full sheets and
reports the shortage by stock type. Mark at most one full-stock entry per
material with `purchase = true` to choose their size. If none is marked, the
first full-stock entry is used for compatibility; there is no assumed standard
sheet size. Set its `quantity = 0` if none is on hand. Available inventory is
preferred before additional sheets; reclaimed offcuts are limited to the
declared quantity. Parts that cannot fit available stock or the chosen purchase
sheet may remain unplaced.

You can also declare `[param.*]` blocks to let the solver tune soft dimensions —
see [Parametric dimensions](plan-parametric-dimensions.md).

`kerf + part_spacing` is the minimum separation between parts in either cutting
mode. Solver dimensions use a 0.1 mm grid: parts and clearance are rounded up
and usable stock down. This conservative rounding can make a near-exact fit
unavailable, but avoids plans with insufficient clearance.

When `deep_budget` is omitted or `0`, a free-cut material group that places no
parts retries once with a longer, capped budget. A positive explicit budget is
not increased.

Set `prefer_fewer_cuts = true` to compare several guillotine layouts and prefer
the one with the fewest distinct repeat-stop settings, then the fewest saw
passes, after the placement, objective and sheet-count criteria. It is off by
default and has no effect in free-cut mode. For compatible jobs with an
unrestricted first-cut direction, it also compares experimental repeat-first
strip layouts. Those are limited to three-stage guillotine jobs with one fresh
stock size per material. Each strip candidate has a two-stage structure: cut
the sheet into equal-width rows, then crosscut parts within each row. Tail
filling is not used. This does not create an executable cut sequence.

`cut_stages` selects two or three main alternating subdivisions. PackingSolver's
non-exact staging may additionally trim an isolated part: two stages is not a
promise of only two physical cut directions. `first_cut = "any"` explicitly
permits either initial direction; `"horizontal"` or `"vertical"` restricts it.
The GUI's settings comparison keeps the selected sheets/cost objective and only
saves the recommended stage limit/direction when you press **Apply these settings**.

Guillotine results also receive conservative within-sheet gap consolidation.
It retains part orientation, stock, sheet order, clearances and supported stages,
and cannot increase job-wide settings or cuts. At otherwise equal effort,
concentrated rectangular leftovers are preferred. This cannot improve area
yield: the same parts still consume the same sheets.

`min_reusable_side` and `max_reusable_side` filter optional offcut-cost accounting,
not the layout optimizer. The GUI separately counts substantial leftovers using
an explicit positive minimum or a 100 mm short-side default when it is zero.
Recovered rectangles and cutting-gap estimates are descriptive, not a guarantee
of reusable inventory or precise kerf consumption.

## Manual cutting metrics

For guillotine layouts, the CLI and PDF report saw passes and manual settings.
Settings use a repeat-stop assumption: parallel cuts in a region are cut as
slices from one edge; identical slice widths in the same cut direction share a
setting across sheets.
When all slices contain parts, either end can be the final slice that falls
away without a cut. Only floating-point noise is rounded away; nearby but
different dimensions need separate settings. The count assumes dimensions can
be batched across sheets, not that this many actual adjustments suffice. This is a
layout-comparison metric, not a verified cut sequence or safety plan.
The PDF also includes a reference index grouping settings by cut direction and
the sheet diagrams where they occur. Prepare prerequisite blanks before
batching: the reference index can include parts inside an intermediate blank.
The index includes inferred slice-cut counts to distinguish repeated dimensions
from one-offs. One-off measurements count too; minimizing repeated settings
alone would reward replacing repetitions with many different measurements.
Printed plans also include readable dimension references for parts narrower
than 100 mm.
Inferred slice spans can include kerf, gaps and intermediate blanks; they are
not finished part sizes or settings to apply directly to a stop. References
include actual part cut sizes in native orientation, with the sheet drawings
and small-part pages showing rotation. A span of 83 mm may describe an 80 mm
part plus 3 mm kerf; subtracting kerf from every span would be incorrect for
multi-part blanks or spans with other gaps.

Existing project files may still contain `[options.work]` or
`[options].respect_grain`. Both are ignored with a warning; remove them when
convenient. An older assembly-level `stock` default is copied to each of that
assembly's parts that lack their own `stock`, also with a warning. The GUI saves
the converted form. The obsolete `allow_rotation` option is ignored;
`allow_rotation = false` produces a warning because ungrained parts can now rotate.

## A note on `length`, `width`, and `grain`

`length` and `width` are **named axes, not sorted by size** — nothing forces
`length` to be the longer side. By convention `length` is the long edge of a
sheet or part, but the solver does not enforce it.

Grain is set per part. A part without `grain` may be rotated freely for the
best yield, so its two dimensions are interchangeable.

A part with `grain = "length"` / `"width"` is locked to the sheet grain. The
value names the axis the grain runs along — for both stock and parts. A stock
with no declared grain defaults to grain along its `length` axis. A grained part
is rotated 90° exactly when its grain axis differs from the stock's.
So if you mis-author dimensions (e.g. put the long edge
in `width`), the grain ends up running along the wrong physical edge — the model
trusts you to keep `length` = long edge.

## Validation rules

The project file is validated before the solver runs. A project is rejected if
any of the following hold:

- A part has no `stock`, or names a material that no `[stock.<id>]` block
  provides.
- A part cannot fit any full sheet of its material, accounting for grain,
  banding, oversize and edge trim.
- Stock or offcuts in a material group have different thicknesses, or more than
  one full sheet in a group is marked for purchase.
- A stock `quantity` is negative, or an assembly or part `quantity` is zero or negative.

## Precedence

When a value can be set in more than one place, the most specific value wins:

- **Oversize for a part**: per-part `oversize` > any future project-level default.
  Specifying `oversize = N` is equivalent to `oversize = { length = N, width = N }`.
- **Prototype assemblies**: marked assemblies are automatically prototyped;
  CLI `--prototype-all` overrides each assembly's `prototype` flag for that run.
