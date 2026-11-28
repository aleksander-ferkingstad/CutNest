# CutNest benchmark suite

A small zoo of projects we run after every algorithm change so we don't
overfit the packer to one specific cut list.

The checked-in baseline currently contains results for retired strategies, not
`packsolver`. Current runs are therefore reported as **new**, not compared
against a solver baseline. Regenerate the baseline after verifying the
results before using it as a regression gate.

## Layout

```
benchmarks/
  README.md               # this file
  projects/               # one TOML per project (same schema as cutlist.toml)
  baseline.json           # checked in: expected results for every project x strategy
  output/                 # gitignored: PDFs + per-run JSON for inspection
```

Each project file is a regular CutNest `cutlist.toml`. The file stem
(e.g. `bookshelf-simple`) is the canonical project ID used in
`baseline.json` and in output filenames.

## Projects

| Project | What it stresses |
|---|---|
| `cutlistevo-comparison` | External benchmark from the cutlistevo screenshot: 96 panels, 6 unique sizes, single 2440x2000 stock at qty 5. Used as a head-to-head reference vs cutlist optimizer / cutlistevo. |
| `kitchen-cabinets` | Mirror of the top-level `cutlist.toml`. Real-world cabinet job. |
| `bookshelf-simple` | Three identical bookshelves from a single stock. Few part types, lots of duplication. |
| `multi-stock` | Cabinets with plywood carcasses + hardboard backs. Exercises per-stock partitioning. |
| `many-strips` | 200 thin strips from one stock. Many-small-parts stress test for the inner shelf-packing loop. |
| `grain-locked` | Shelf unit with per-part `grain` + `respect_grain=true`. Pins both packers' orientation logic. |
| `with-oversize` | Edge-banded cabinet doors mixed with un-banded sides. Exercises both `oversize` syntaxes (scalar uniform + per-axis dict). |
| `cost-weighted` | Drawer boxes with priced plywood + hardboard. Locks in `total_cost` aggregation across multiple priced stocks. |
| `tight-kerf-fit` | 4 parts sized to *exactly* tile a 1004x1004 sheet at kerf=4. Catches kerf rounding bugs. |
| `huge-job` | 1200 cabinet parts (150 base cabinets x 8 parts) on a single stock. Scaling smoke test. |

Add a new project by dropping `benchmarks/projects/<name>.toml`, then
running `uv run cutnest-bench --update` to record its baseline numbers.

## Usage

```bash
# Run everything, compare to baseline.json, fail on regression.
uv run cutnest-bench

# Filter to one project or one strategy.
uv run cutnest-bench --project kitchen-cabinets
uv run cutnest-bench --strategy packsolver

# Skip PDF rendering (faster).
uv run cutnest-bench --no-pdf

# After a verified algorithm change: rewrite the baseline.
uv run cutnest-bench --update
```

## Regression rules

A `(project, strategy)` pair fails if any of these is true vs the baseline:

- `sheets_used` went up
- `parts_unplaced` went up
- `total_yield` dropped by more than 0.5 percentage points

Improvements (fewer sheets, higher yield) are reported but not required.
After a green run with improvements, rerun with `--update` to lock the
new numbers in.

## Adding a project

1. Drop a TOML under `projects/`. Use a short, descriptive stem.
2. Run `uv run cutnest-bench --project <stem>` to sanity-check it.
3. Run `uv run cutnest-bench --update` to add it to `baseline.json`.
4. Commit the new TOML and the updated baseline together.

Prefer projects that test something the current set doesn't — a new
stock geometry, a grain restriction, an oversize part, a different kerf,
etc. Two near-identical projects don't add coverage.
