# CutNest

> **⚠️ Work in progress.** This project is in early design. The file format,
> CLI, and internals **will** change without notice until a first tagged
> release. Don't build anything on top of it yet.

CutNest is a cut-list optimizer for plywood (and other sheet goods). You
describe the sheets you have, the parts you need, and the assemblies they
belong to — CutNest figures out how to lay everything out on as few sheets
as possible, with options that favour either material savings, easier
cutting, or assembly-by-assembly workflows.

## Why assemblies?

Most cut-list optimizers treat every part as independent and pack them all
together to minimize waste. That's optimal on paper, but in a small shop it
means you have to cut every sheet before you can assemble anything — and if
you got a dimension wrong, you've wasted a lot of material.

CutNest groups parts into **assemblies** (e.g. one cabinet carcass). You
then declare how many of each assembly you want to build. This unlocks a
few less common workflows aimed at prototyping and incremental builds:

- **`--test-fit`** (CLI flag, not an optimizer) — lays out exactly *one* of
  each target assembly so you can cut and assemble a single prototype to
  validate the design before committing the full run. Pairs with any
  optimizer. Example use case: you're planning 8 kitchen cabinets but want
  to build one first and make sure your design is good before cutting the
  rest.
- **`waste`** — pure material-efficiency: a guillotine packer (`rectpack`)
  tries to fit parts into the smallest number of sheets, even if that means
  awkward, non-aligned cuts.
- **`cuts`** — track-saw-friendly shelf layout: parts are grouped into
  horizontal strips of similar height, so the whole job decomposes into a
  few long cross-cuts followed by short rip-cuts within each strip. Uses a
  bit more material than `waste` but is dramatically faster and safer to
  actually cut by hand.

## Project file (`cutlist.toml`)

A project is a single TOML file with four sections: **stock**,
**assemblies**, **targets**, and **options**.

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
stock = "plywood-18mm"
parts = [
    { name = "side panel",   length = 720, width = 600, quantity = 2 },
    { name = "bottom panel", length = 600, width = 574, quantity = 1 },
    # ...
]

[[targets]]
assembly = "60cm-cabinet"
quantity = 5

[options]
optimizer      = "waste"
kerf           = 2.2
cut_method     = "guillotine"
allow_rotation = true
```

See [cutlist.toml](https://github.com/aleksander-ferkingstad/CutNest/blob/main/cutlist.toml)
for a full annotated example.

### Sections

| Section            | Purpose                                                              |
| ------------------ | -------------------------------------------------------------------- |
| `[project]`        | Project name and units. `units = "mm"` is the only supported value for now. |
| `[stock.<id>]`     | One block per kind of sheet stock available. Holds dimensions, optional material/grain/cost, and how many sheets are on hand (`quantity`). |
| `[assembly.<id>]`  | A named group of parts that belong together. `stock` is the default stock for its parts; individual parts may override it (e.g. a 6 mm hardboard back on an 18 mm plywood carcass). Each part has `name`, `length`, `width`, `quantity` (per assembly), and optional `id`, `grain`, `stock`, and `oversize`. |
| `[[targets]]`      | What to actually produce: an `assembly` name and a `quantity`. |
| `[options]`        | Solver settings: `optimizer`, `kerf`, `cut_method` (`"guillotine"` or `"free"`), `allow_rotation`, `respect_grain`, and optional `trim_edge`. |

### Validation rules

The project file is validated before the solver runs. A project is
rejected if any of the following hold:

- A `[[targets]]` block references an `assembly` that isn't defined.
- An `[assembly.<id>]` (or any of its parts) references a `stock` that
  isn't defined.
- An `[assembly.<id>]` block has no top-level `stock` *and* at least one
  of its parts omits `stock` (no default + no override = ambiguous).
- A part's `length` or `width` exceeds the usable area of its chosen
  stock (after `kerf` and `trim_edge` are accounted for) and either
  `allow_rotation = false` or both axes still don't fit.
- `quantity` on stock, parts, or targets is zero or negative.

### Precedence

When a value can be set in more than one place, the most specific value
wins:

- **Stock for a part**: per-part `stock` > assembly-level `stock`.
- **Oversize for a part**: per-part `oversize` > any future project-level
  default. Specifying `oversize = N` is equivalent to
  `oversize = { length = N, width = N }`.
- **`test_fit`**: only set via the `--test-fit` CLI flag; it is not a
  field in the project file.

## CLI

CutNest ships a single `cutnest` command (built on [click]). The exact
surface is still being designed; the planned shape is:

```text
cutnest [OPTIONS] PROJECT_FILE

  Solve the cut list described in PROJECT_FILE (a TOML file, default
  ./cutlist.toml).

Options:
  --test-fit              Lay out one of each target assembly only.
                          Useful for prototyping a single build before
                          committing the full run.
  --optimizer STRATEGY    Override [options].optimizer for this run.
                          One of: waste, cuts.
  -o, --output PATH       Write the solved layout to PATH (svg/pdf/json).
  --format FORMAT         Output format when --output is a directory or -.
  -v, --verbose           Show solver progress and per-sheet statistics.
  --version               Show version and exit.
  --help                  Show this message and exit.
```

[click]: https://click.palletsprojects.com/

## Status

A working v0 end-to-end pipeline is in place: parse → expand → pack →
render to a multi-page A4-landscape PDF. Two optimizer strategies are
implemented:

- **`cuts`** (recommended default) — a first-fit decreasing-height shelf
  packer that produces clean horizontal strips, ideal for cutting with a
  track saw.
- **`waste`** — a guillotine packer built on `rectpack` that minimises the
  number of sheets used, at the cost of more complex cut sequences.

Future multi-metric optimization (weighted cut-count / recoverable-scrap /
cost objectives) will land as `feat/optimization-profile`; the
assembly-first workflows that earlier versions sketched as separate
optimizers will be reintroduced through that profile system once the
metric layer lands.

### Quickstart

```sh
uv sync                       # install runtime + dev deps
uv run cutnest                # reads ./cutlist.toml, writes ./cutlist.pdf
uv run cutnest --test-fit     # lay out one of each assembly only
uv run cutnest --csv cuts.csv # also dump a per-part CSV cut list
uv run cutnest --dxf dxf/     # also dump one DXF per sheet for CAM/CNC
uv run cutnest --help         # full CLI surface
```

### Per-part CSV

`--csv PATH` writes a row-per-placement CSV alongside the PDF. Schema:

```
sheet,stock,assembly,copy,part_id,part_name,x_mm,y_mm,length_mm,width_mm,rotated,native_length_mm,native_width_mm,grain
1,plywood-18mm,80cm-cabinet,1,4,side panel,10,10,720,800,FALSE,720,800,
1,plywood-18mm,80cm-cabinet,1,4,side panel,732,10,800,720,TRUE,720,800,
...
```

Coordinates include the trim-edge offset so x/y are absolute on the
nominal sheet (matching what the PDF prints). Rows are ordered
`(stock, sheet, y, x)` for natural reading. Unplaced parts (if any)
get tail rows with `sheet=unplaced` and empty position columns.

### Per-sheet DXF

`--dxf PATH` writes one DXF file per sheet, ready to load into a CAM
package (Carbide Create, Fusion 360, LightBurn, VCarve, etc.) and
turn straight into toolpaths. PATH is treated as a directory by
default and populated with `sheet-<N>-<stock>.dxf`; passing a
`*.dxf` path instead uses its stem as a per-job filename prefix
(e.g. `out/job.dxf` writes `out/job-sheet-1-plywood-18mm.dxf` and
friends).

Layer convention (stable; one operation per layer for CAM mapping):

| Layer    | Geometry                                                  |
| -------- | --------------------------------------------------------- |
| `SHEET`  | Nominal stock outline (raw sheet edge).                   |
| `TRIM`   | Usable area after the squaring trim cuts.                 |
| `PARTS`  | One closed polyline per placed part — cut these.          |
| `LABELS` | Part name + copy number, centred inside each part.        |

Units are mm (`$INSUNITS = 4`). Unplaced parts are omitted — they
have no position to write, and the CSV / PDF outputs already record
them.

### Comparing two runs

When tuning algorithms or fiddling with options, snapshot a
`baseline.json` aside, make your change, regenerate, and diff:

```sh
cp benchmarks/baseline.json /tmp/before.json
# ...make a change to the packer / options...
uv run cutnest-bench --update --no-pdf            # rewrites benchmarks/baseline.json
uv run cutnest-diff /tmp/before.json benchmarks/baseline.json --only-changes
```

`cutnest-diff` prints per-project per-strategy deltas for sheets,
cuts, yield, largest offcut, offcut ratio, and unplaced parts.
Improvements are green ✓, regressions red ✗, and the exit code is
`1` when any metric regressed (handy as a CI gate).

### Development

```sh
uv run pytest                 # tests (incl. hypothesis property tests)
uv run ruff check             # lint
uv run ruff format            # format
uv run pyright                # static type check
```