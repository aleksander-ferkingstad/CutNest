[← Back to README](../README.md)

# CLI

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
  --csv FILE              Also write a per-part CSV cut list.
  --dxf PATH              Also write one DXF per sheet (file or dir).
  --time-budget SECONDS   Solver time budget for PackingSolver (anytime;
                          it reaches its best in well under a second on
                          most jobs). (--deep-budget is a deprecated alias.)
  --prototype             Compatibility flag; marked assemblies already go first.
  --prototype-all         Prototype every assembly (implies --prototype).
  --prototype-fill / --no-prototype-fill
                          Fill gaps on the prototype sheets with other parts,
                          or keep them to prototype parts only (default: fill).
  --optimize-params       Grid-search [param.*] dimensions for the selected objective.
  --param-trials INTEGER  Max param combinations to evaluate (default 2000).
  -v, --verbose           Show solver warnings and per-sheet statistics.
  --version               Show version and exit.
  --help                  Show this message and exit.
```

For free cutting, or a material group containing grained parts and stock with
differing grain directions, prototype sheets currently remain prototype-only
even when `--prototype-fill` is selected.

[click]: https://click.palletsprojects.com/

## Common invocations

```sh
cutnest -p demo.toml                 # solve, write demo.pdf next to it
cutnest -p demo.toml --prototype-all --no-prototype-fill
                                     # one of each assembly on its own first sheets
cutnest -p demo.toml --csv cuts.csv  # also dump a per-part CSV cut list
cutnest -p demo.toml --dxf dxf/      # also dump one DXF per sheet for CAM/CNC
cutnest --help                       # full CLI surface
```

Marked assemblies automatically go first; the prototype options are
assembly-aware workflows — see
[Assemblies](assemblies.md).

If inventory is insufficient, the plan includes additional full sheets and
prints the shortage per stock type, including used / available counts. Reclaimed
offcuts are limited to the quantity on hand.

Parameter sweeps rank fewer unplaced parts first, then fewer additional sheets
needed, then the selected `objective` (`sheets` or `cost`), sheet count and
waste as tie-breakers. The search
reports the trial result and solves again at the selected dimensions.
Trials use the same prototype-first behavior as the final solve.

## Per-part CSV

`--csv PATH` writes a row-per-placement CSV alongside the PDF. Schema:

```
sheet,stock,assembly,copy,part_id,part_name,x_mm,y_mm,length_mm,width_mm,rotated,native_length_mm,native_width_mm,grain,plan_sheet
1,plywood-18mm,80cm-cabinet,1,4,side panel,10,10,720,800,FALSE,720,800,,1
1,plywood-18mm,80cm-cabinet,1,4,side panel,732.2,10,800,720,TRUE,720,800,,1
...
```

Coordinates include the trim-edge offset so x/y are absolute on the nominal
sheet (matching the PDF drawing). Rows are ordered `(stock, sheet, y, x)` for
natural reading. Unplaced parts (if any) get tail rows with `sheet=unplaced` and
empty position columns.
Coordinates and dimensions retain fractional values in the project's units
(`_mm` or `_in` columns); PDF cutting dimensions are displayed to up to six
decimal places.
The appended `plan_sheet` is the job-wide number matching GUI drawings, PDF
pages, repeat references and DXF filenames. The existing `sheet` column retains
its per-stock number for compatibility; use `plan_sheet` when locating a
physical sheet in the plan. Both columns say `unplaced` for unplaced parts.

## Per-sheet DXF

`--dxf PATH` writes one DXF file per sheet, ready to load into a CAM package
(Carbide Create, Fusion 360, LightBurn, VCarve, etc.) and turn straight into
toolpaths. PATH is treated as a directory by default and populated with
`sheet-<N>-<stock>.dxf`; passing a `*.dxf` path instead uses its stem as a
per-job filename prefix (e.g. `out/job.dxf` writes
`out/job-sheet-1-plywood-18mm.dxf` and friends).
`N` is the job-wide plan number, not a counter restarted for each stock.

Layer convention (stable; one operation per layer for CAM mapping):

| Layer    | Geometry                                                  |
| -------- | --------------------------------------------------------- |
| `SHEET`  | Nominal stock outline (raw sheet edge).                   |
| `TRIM`   | Usable area after the squaring trim cuts.                 |
| `PARTS`  | One closed polyline per placed part — cut these.          |
| `LABELS` | Part name + copy number, centred inside each part.        |

Units are mm (`$INSUNITS = 4`). Unplaced parts are omitted — they have no
position to write, and the CSV / PDF outputs already record them.

## Comparing two runs

When tuning algorithms or fiddling with options, snapshot a `baseline.json`
aside, make your change, regenerate, and diff:

```sh
cp benchmarks/baseline.json /tmp/before.json
# ...make a change to the packer / options...
uv run cutnest-bench --update --no-pdf            # rewrites benchmarks/baseline.json
uv run cutnest-diff /tmp/before.json benchmarks/baseline.json --only-changes
```

`cutnest-diff` prints per-project per-strategy deltas for sheets, cuts, yield,
largest offcut, offcut ratio, and unplaced parts. Improvements are green ✓,
regressions red ✗, and the exit code is `1` when any metric regressed (handy as
a CI gate).
