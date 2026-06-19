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

[assembly.60cm-cabinet]
stock    = "plywood"   # default material for its parts
quantity = 5           # how many of this cabinet to build
parts = [
    { name = "side panel",   length = 720, width = 600, quantity = 2 },
    { name = "bottom panel", length = 600, width = 574, quantity = 1 },
    # ...
]

[options]
kerf           = 2.2
cut_method     = "guillotine"
allow_rotation = true
```

See [`cutlist.toml`](../cutlist.toml) for a full annotated example.

## Sections

| Section            | Purpose                                                              |
| ------------------ | -------------------------------------------------------------------- |
| `[project]`        | Project name and units. `units = "mm"` is the only supported value for now. |
| `[stock.<id>]`     | One block per kind of sheet stock available. Holds dimensions, optional material/grain/cost, and how many sheets are on hand (`quantity`). |
| `[assembly.<id>]`  | A named group of parts that belong together, plus `quantity` (how many of this assembly to build) and optional `prototype = true` (see [Assemblies](assemblies.md)). `stock` names the default *material* for its parts; individual parts may override it (e.g. a 6 mm hardboard back on an 18 mm plywood carcass). Each part has `name`, `length`, `width`, `quantity` (per assembly), and optional `id`, `grain`, `stock`, and `oversize`. |
| `[options]`        | Solver settings: `kerf`, `cut_method` (`"guillotine"` or `"free"`), `allow_rotation`, `respect_grain`, and optional `trim_edge` / `min_reusable_side` / `max_reusable_side` / `deep_budget`. The runner picks the matching PackingSolver engine automatically and minimizes sheet count. |

You can also declare `[param.*]` blocks to let the solver tune soft dimensions —
see [Parametric dimensions](plan-parametric-dimensions.md).

## A note on `length`, `width`, and `grain`

`length` and `width` are **named axes, not sorted by size** — nothing forces
`length` to be the longer side. By convention `length` is the long edge of a
sheet or part, but the solver does not enforce it.

This convention only matters when `respect_grain = true`. With grain off (the
default) the two dimensions are interchangeable and the packer rotates parts
freely for the best yield.

When grain is on, `grain = "length"` / `"width"` names the axis the grain runs
along — for both stock and parts. A stock with no declared grain defaults to
grain along its `length` axis. A part is rotated 90° only when its grain axis
differs from the stock's. So if you mis-author dimensions (e.g. put the long edge
in `width`), the grain ends up running along the wrong physical edge — the model
trusts you to keep `length` = long edge.

## Validation rules

The project file is validated before the solver runs. A project is rejected if
any of the following hold:

- An `[assembly.<id>]` (or any of its parts) references a material that no
  `[stock.<id>]` block provides.
- An `[assembly.<id>]` block has no top-level `stock` *and* at least one of its
  parts omits `stock` (no default + no override = ambiguous).
- A part's `length` or `width` exceeds the usable area of its chosen stock (after
  `kerf` and `trim_edge` are accounted for) and either `allow_rotation = false`
  or both axes still don't fit.
- `quantity` on a stock, assembly, or part is zero or negative.

## Precedence

When a value can be set in more than one place, the most specific value wins:

- **Stock for a part**: per-part `stock` > assembly-level `stock`.
- **Oversize for a part**: per-part `oversize` > any future project-level default.
  Specifying `oversize = N` is equivalent to `oversize = { length = N, width = N }`.
- **`test_fit`**: only set via the `--test-fit` CLI flag; it is not a field in the
  project file.
