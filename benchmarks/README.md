# CutNest benchmark suite

A small zoo of projects we run after every algorithm change so we don't
overfit the packer to one specific cut list.

The checked-in baseline records current `packsolver` results. Normal runs
fail when a selected project and strategy is missing from the baseline.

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
| `kitchen` | Earlier kitchen with 8 base cabinets and 4 pantries; drawer assemblies are commented out. |
| `kitchen-v2` | Domino kitchen: 7 base carcasses, 12 drawer boxes and a modular tall wall, 170 parts across 18/15/12 mm plywood. |
| `bookshelf-simple` | Three identical bookshelves from a single stock. Few part types, lots of duplication. |
| `multi-stock` | Cabinets with plywood carcasses + hardboard backs. Exercises per-stock partitioning. |
| `many-strips` | 200 thin strips from one stock. Many-small-parts stress test for the inner shelf-packing loop. |
| `grain-locked` | Shelf unit with per-part `grain` + `respect_grain=true`. Pins both packers' orientation logic. |
| `with-oversize` | Edge-banded cabinet doors mixed with un-banded sides. Exercises both `oversize` syntaxes (scalar uniform + per-axis dict). |
| `cost-weighted` | Drawer boxes with priced plywood + hardboard. Locks in `total_cost` aggregation across multiple priced stocks. |
| `cost-objective` | Priced stock where the cheapest choice uses more sheets. |
| `mixed-grain` | Mixed-grain stock and parts restricted to one stock group. |
| `workshop` | Repeated drawer parts with the fewer-cuts preference enabled. |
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
- `total_cost` went up when both runs report a cost
- `total_yield` dropped by more than 0.5 percentage points
- a solver errors or the baseline entry is missing

Changes over 5% in largest reusable offcut area are reported but do not fail
the run: equally good solver layouts can produce different offcuts.

Improvements (fewer sheets, higher yield) are reported but not required.
After a green run with improvements, rerun with `--update` to lock the
new numbers in.

## Adding a project

1. Drop a TOML under `projects/`. Use a short, descriptive stem.
2. Run `uv run cutnest-bench --project <stem> --update` and inspect the
   reported placement, yield and cost before accepting the baseline.
3. Run `uv run cutnest-bench --project <stem>` to check the new entry.
4. Commit the new TOML and the updated baseline together.

Prefer projects that test something the current set doesn't — a new
stock geometry, a grain restriction, an oversize part, a different kerf,
etc. Two near-identical projects don't add coverage.

## Kitchen v2

`kitchen-v2.toml` has four 600 mm base carcasses, three 800 mm storage
carcasses, 12 drawer boxes, and a modular tall wall. The 170 parts comprise
95 in 18 mm plywood, 48 in 15 mm, and 27 in 12 mm.

- Base carcass sides are 800 x 560 mm. Bottoms and front/rear stretchers span
  564 or 764 mm, with both stretchers 80 mm wide. All have 12 mm rebated backs.
- The drawer list contains six 600 mm and two 800 mm deep main drawers, two
  600 mm upper main drawers beneath trays, and two 600 mm hidden trays. Each
  has 15 mm sides, structural front and back, and a 12 mm bottom. Decorative
  fronts and appliance-specific drawer blanks are not included.
- The tall wall includes fridge and oven towers, a coffee base, counter and
  upper unit, plus separate plinth frames and fascias. Counter and shelf
  laminates are net sizes; allow for final trimming if needed.
- Stock remains 2500 x 1250 mm plywood, with a 3 mm kerf and 10 mm edge trim.

Measure the plywood, fit widths and check appliance manuals first. Appliance
clearances, ventilation, scribing, pipe/duct cutouts and joinery machining are
not modelled by rectangular nesting; this is a material-planning benchmark,
not a verified appliance-fit cut list.
