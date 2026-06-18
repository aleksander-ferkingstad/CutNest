# CutNest

> **⚠️ Work in progress.** This project is in early design. The file format,
> CLI, and internals **will** change without notice until a first tagged
> release. Don't build anything on top of it yet.

CutNest is a cut-list optimizer for plywood (and other sheet goods). You
describe the sheets you have, the parts you need, and the assemblies they
belong to — CutNest figures out how to lay everything out on as few sheets
as possible, with options that favour either material savings, easier
cutting, or assembly-by-assembly workflows.

## Install

```sh
uv tool install git+https://github.com/aleksander-ferkingstad/CutNest.git
```

That installs the `cutnest` CLI on your `PATH`. CutNest isn't on PyPI yet —
use a Git URL for now. For a hackable checkout instead, see
[Development](#development).

## Minimal example

A project is a single TOML file. The smallest one that actually solves:

```toml
[project]
name  = "demo"
units = "mm"

[stock.plywood]
material  = "plywood"
length    = 2440
width     = 1220
thickness = 18
quantity  = 5

[assembly.box]
stock    = "plywood"   # references the material above
quantity = 3           # how many of this assembly to build
parts = [
    { name = "side", length = 600, width = 400, quantity = 2 },
    { name = "back", length = 600, width = 400, quantity = 1 },
]
```

Solve it:

```sh
cutnest -p demo.toml -o demo.pdf
```

CutNest writes a multi-page PDF cut list and prints a one-screen summary:

```text
wrote demo.pdf

result
  strategy:       packsolver
  sheets used:    1
  parts placed:   9
  parts unplaced: 0
  overall yield:  72.6%
  total cuts:     11
  largest offcut: 1800 x 400 mm (ratio 4.50, sheet 1, plywood)
  reusable scrap: 1 piece(s), 0.72 m^2 total (short side >= 100 mm)
  part fit count: 1  (templates x recoverable offcuts)
```

The runner sends the job to PackingSolver — its `rectangleguillotine` solver
for `cut_method = "guillotine"`, its `rectangle` solver for `cut_method =
"free"` — which minimizes sheet count directly. The summary reports yield,
reusable offcuts, and cut count for the resulting layout.

For the full file format see [Project file](#project-file-cutlisttoml);
for extra exports (CSV, DXF) and the test-fit workflow see
[CLI](#cli) and [Quickstart](#quickstart).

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
- **`--prototype`** — packs one full copy of each prototype assembly onto the
  front sheets so the shop can cut and assemble a single unit before committing
  the full run, then densely fills the rest after it.

## Project file (`cutlist.toml`)

A project is a single TOML file with three sections: **stock**,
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

See [cutlist.toml](https://github.com/aleksander-ferkingstad/CutNest/blob/main/cutlist.toml)
for a full annotated example.

### Sections

| Section            | Purpose                                                              |
| ------------------ | -------------------------------------------------------------------- |
| `[project]`        | Project name and units. `units = "mm"` is the only supported value for now. |
| `[stock.<id>]`     | One block per kind of sheet stock available. Holds dimensions, optional material/grain/cost, and how many sheets are on hand (`quantity`). |
| `[assembly.<id>]`  | A named group of parts that belong together, plus `quantity` (how many of this assembly to build) and optional `prototype = true` (see `--prototype`). `stock` names the default *material* for its parts; individual parts may override it (e.g. a 6 mm hardboard back on an 18 mm plywood carcass). Each part has `name`, `length`, `width`, `quantity` (per assembly), and optional `id`, `grain`, `stock`, and `oversize`. |
| `[options]`        | Solver settings: `kerf`, `cut_method` (`"guillotine"` or `"free"`), `allow_rotation`, `respect_grain`, and optional `trim_edge` / `min_reusable_side` / `max_reusable_side` / `deep_budget`. The runner picks the matching PackingSolver engine automatically and minimizes sheet count. |

### A note on `length`, `width`, and `grain`

`length` and `width` are **named axes, not sorted by size** — nothing
forces `length` to be the longer side. By convention `length` is the long
edge of a sheet or part, but the solver does not enforce it.

This convention only matters when `respect_grain = true`. With grain off
(the default) the two dimensions are interchangeable and the packer rotates
parts freely for the best yield.

When grain is on, `grain = "length"` / `"width"` names the axis the grain
runs along — for both stock and parts. A stock with no declared grain
defaults to grain along its `length` axis. A part is rotated 90° only when
its grain axis differs from the stock's. So if you mis-author dimensions
(e.g. put the long edge in `width`), the grain ends up running along the
wrong physical edge — the model trusts you to keep `length` = long edge.

### Validation rules

The project file is validated before the solver runs. A project is
rejected if any of the following hold:

- An `[assembly.<id>]` (or any of its parts) references a material that
  no `[stock.<id>]` block provides.
- An `[assembly.<id>]` block has no top-level `stock` *and* at least one
  of its parts omits `stock` (no default + no override = ambiguous).
- A part's `length` or `width` exceeds the usable area of its chosen
  stock (after `kerf` and `trim_edge` are accounted for) and either
  `allow_rotation = false` or both axes still don't fit.
- `quantity` on a stock, assembly, or part is zero or negative.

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

CutNest ships a single `cutnest` command (built on [click]). It loads the
project, optionally sweeps `[param.*]` dimensions, solves with the packing
engine, validates the result, and writes the plan (PDF, plus optional CSV/DXF).

```text
cutnest [OPTIONS]

  Solve the cut list described by --project.

Options:
  -p, --project FILE      Project file to solve.  [required]
  -o, --output FILE       Write the cutting plan PDF to PATH
                          (default: <project>.pdf next to the project).
  --test-fit              Lay out exactly one of each assembly (prototype run).
  --csv FILE              Also write a per-part CSV cut list.
  --dxf PATH              Also write one DXF per sheet (file or dir).
  --time-budget SECONDS   Solver time budget for PackingSolver (anytime;
                          it reaches its best in well under a second on
                          most jobs). (--deep-budget is a deprecated alias.)
  --prototype             Pack one copy of each prototype assembly first.
  --optimize-params       Grid-search [param.*] dimensions for fewest sheets.
  --param-trials INTEGER  Max param combinations to evaluate (default 2000).
  -v, --verbose           Show solver warnings and per-sheet statistics.
  --version               Show version and exit.
  --help                  Show this message and exit.
```

[click]: https://click.palletsprojects.com/

## Status

A working end-to-end pipeline is in place: parse → expand → pack → render to a
multi-page A4-landscape PDF (plus CSV / DXF). The packing **engine** is
[fontanf/PackingSolver](https://github.com/fontanf/packingsolver) (MIT) — an
anytime tree-search solver that won the 2018 ROADEF/EURO glass-cutting
challenge. CutNest is a TOML-driven front-end + workflow layer around it:

- The `cut_method` picks the binary: `packingsolver_rectangleguillotine` for
  `"guillotine"` (track / table / panel saw, where every cut runs edge to
  edge) and `packingsolver_rectangle` for `"free"` (CNC router / water jet /
  laser, where parts may be nested arbitrarily).
- It shells out to that binary, parses the placement certificate back into
  validated geometry, and runs the feasibility oracle
  ([`pack/validate.py`](src/cutnest/pack/validate.py)) on the result —
  degrading to all-unplaced (never a bad plan) if anything fails.
- Both binaries are resolved from `$CUTNEST_PACKINGSOLVER_BIN` (a directory
  holding them), from `~/.local/share/cutnest/bin/` (venv-independent; where
  `cutnest-install-packsolver` writes by default), or from `cutnest/_bin/`
  inside the installed package. Build and install them locally with
  `cutnest-install-packsolver` (a thin wrapper around the upstream CMake
  build; requires `git`, `cmake`, and a C++ toolchain).
- **`--prototype`** (assemble one of each before the full cut) and
  **`--optimize-params`** (sweep soft `[param.*]` dimensions for fewest sheets)
  are the workflow features layered on top.

The PackingSolver `rectangle` solver has no cut-thickness option, so for `free`
the kerf is reserved by inflating every part (and the sheet) by `kerf` before
solving; with `kerf = 0` (e.g. a laser) parts may abut.

### Quickstart

```sh
uv sync                                  # install runtime + dev deps
uv run cutnest -p demo.toml              # solve, write demo.pdf next to it
uv run cutnest -p demo.toml --test-fit   # lay out one of each assembly only
uv run cutnest -p demo.toml --csv cuts.csv  # also dump a per-part CSV cut list
uv run cutnest -p demo.toml --dxf dxf/   # also dump one DXF per sheet for CAM/CNC
uv run cutnest --help                    # full CLI surface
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