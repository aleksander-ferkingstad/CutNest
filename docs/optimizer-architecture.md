[← Back to README](../README.md)

# CutNest optimizer architecture

CutNest is a TOML-driven front-end and workflow layer around
[fontanf/PackingSolver](https://github.com/fontanf/packingsolver) (MIT), a SOTA
anytime tree-search solver that won the 2018 ROADEF/EURO glass-cutting
challenge. CutNest parses a project, expands it into part instances, sends each
material to the matching PackingSolver binary, validates the result, and renders
a cutting plan (PDF + optional CSV/DXF).

This document describes the architecture **as it is today**. A condensed history
of the earlier multi-engine design — and why it was retired — is in
[§7 Historical context](#7-historical-context).

## 1. Product goal

CutNest supports two cutting modes:

- **Manual power tools → `cut_method = "guillotine"`** — every cut is a full
  edge-to-edge pass. The optional ease-of-cut ranking assumes repeat stops and
  parallel guides; it does not model individual tools.
- **CNC / laser → `cut_method = "free"`** — parts may be nested arbitrarily;
  no guillotine requirement. This mode has a different optimization objective.

The objective is to minimize **sheets used** or **stock cost**, selected by
`[options].objective`. When stock is priced, the CLI also reports total and
offcut-adjusted cost. Yield and reusable offcuts are descriptive metrics.
The optional `prefer_fewer_cuts` setting uses distinct job-wide inferred
dimensions, then inferred cut counts, as tie-breakers. These are comparison
proxies, not verified tool adjustments or a cutting sequence. See
[manual cutting metrics](project-file.md#manual-cutting-metrics).

## 2. Pipeline

```
loader.load_project ─▶ expand.expand ─▶ pool_for(cut_method) ─▶ strategy.solve
   (TOML → Project)     (→ PartInstance      (→ Strategy)         (→ Solution)
                          list, per material)                         │
                                                                      ▼
                          report ◀── render_pdf / write_csv / write_dxf
```

[`cli.py`](../src/cutnest/cli.py) `main()`:

1. Load the project; resolve the time budget (`--time-budget` →
   `Options.deep_budget`).
2. If `--optimize-params`, run the parametric grid search ([§5](#5-parametric-optimization)).
3. `expand(project)` → a [`Plan`](../src/cutnest/expand.py) of
   `PartInstance`s grouped by material (`--prototype-all` first marks every
   assembly as a prototype).
4. `pool_for(options.cut_method)` → the one strategy for that constraint; exit
   with a clear error if its binary is unavailable (`strategy.available()`).
5. Apply prototype-first for marked assemblies, optional fewer-cuts, and
   shortage wrappers.
6. `strategy.solve(plan, options)` → a `Solution`, with conservative
   within-sheet consolidation for guillotine results.
7. Render the PDF (+ CSV/DXF if requested) and print the report.

If the inventory-constrained solve leaves parts unplaced, the shortage wrapper
tries again with additional copies of the designated purchase sheet for each
material (or its first full sheet if none is designated). It prioritizes
available inventory before purchase sheets and penalizes purchase copies.
Offcuts are not duplicated. The wrapper maps resulting sheets back to the real
stock IDs and records the shortfall in `Solution.extra_stock`.

The outer consolidation wrapper closes gaps in independent rows/columns and
regroups aligned parts around stationary obstacles. It also compares bounded
repeat-width strip layouts for each existing sheet, including material pools
and offcuts. Unconstrained parts may rotate; grain locks remain enforced.
Geometry and exact instance accounting are validated against the original
plan, and requested non-exact staging is checked independently. Neither
job-wide estimated settings nor cuts may increase. Parts stay on their
original sheets, preserving inventory and prototype-front membership. Squared
recovered-leftover area breaks effort ties; utilization remains unchanged.
Cut-tree recovery uses a bounded 128-entry cache to share work between
validation, effort metrics and leftover extraction. Cache keys retain the
current placements' identities, not just equal-looking geometry from another
plan.

The GUI's separate settings comparison runs at most 48 trials (eight per
two/three-stage and permitted first-direction combination). It avoids nested
settings sweeps while retaining opted-in repeat-first candidates and prototype
constraints. Ranking is unplaced parts, extra stock, selected material
objective, sheets, consumed usable area, settings, cuts, negative leftover
concentration, then main stages. Consumed area preserves yield for multi-size
stock. Same-material alternatives are Pareto-filtered on settings and cuts;
the GUI offers the fewest-settings and fewest-cuts trade-offs explicitly.
The recommendation is not silently saved, and rejected staging checks retain
the baseline with a visible warning.

## 3. The packing engine

### 3.1 One PackingSolver binary per cut method

[`registry.py`](../src/cutnest/pack/registry.py) maps each cut method to a single
strategy:

| `cut_method` | strategy | binary | use |
| --- | --- | --- | --- |
| `"guillotine"` | `PackSolverStrategy` (name `packsolver`) | `packingsolver_rectangleguillotine` | track / table / panel saw |
| `"free"` | `PackSolverFreeStrategy` (name `packsolver-free`) | `packingsolver_rectangle` | CNC / water jet / laser |

`pool_for(cut_method)` returns a one-element tuple of a fresh strategy instance.
There is a single engine per cut method. The opt-in fewer-cuts wrapper compares
multiple layouts from that engine and, for compatible manual jobs, layouts
from an experimental repeat-first strip generator.

Both strategies live in [`packsolver.py`](../src/cutnest/pack/packsolver.py).
Each solves **per material**: it buckets instances by shape (`_bucket`, which
groups identical `(length, width)` parts and tracks copies), writes
PackingSolver `items.csv` / `bins.csv`, shells out to the binary with a
certificate path, and parses the certificate back into validated `Sheet`
geometry. Pools with different sheet sizes use variable-sized bin packing even
for the sheets objective, with equal weights for full sheets. The cost
objective uses prices, and offcuts retain their preference in either objective.

### 3.2 Shared solution model

[`base.py`](../src/cutnest/pack/base.py) defines the types every strategy
produces — unchanged across the pivot, and general enough for both guillotine
and free layouts:

- `Placement(instance, x, y, length, width, rotated)` — one part on one sheet
  (dimensions are the placed orientation, never inflated by kerf).
- `Sheet(stock_id, index, length, width, placements, trim_edge)` — usable area
  is nominal minus `2·trim_edge`; exposes `used_area` / `yield_fraction`.
- `Solution(strategy, sheets, unplaced, lower_bound=None, extra_stock={})`.
- `Strategy` (Protocol): `name`, `solve(plan, options) -> Solution`, and
  `available() -> bool` (whether the strategy's binary resolves).

`Solution.lower_bound` is a vestigial field for a proven-optimal certificate; no
current engine sets it (PackingSolver is an anytime tree search, not an LP
method, so it provides no lower bound), so it is always `None` today.

### 3.3 Kerf handling differs by binary

- **Guillotine** passes `kerf + part_spacing` to the binary via
  `--cut-thickness` in scaled integer form (`_SCALE = 10` → 0.1 mm resolution).
- **Free** has no cut-thickness option, so the same clearance is **reserved by
  inflation**: every item and every bin is grown by it before solving, then
  `_placement_free` un-inflates each placement back to the part's true extent.
  Packed parts therefore keep the requested gap. With both values at zero,
  parts may abut.

For both binaries, item dimensions and clearance round upward to the grid and
usable stock dimensions round downward. This favors safe clearance over
near-exact fractional-millimetre fits.

PackingSolver uses the requested guillotine stage limit (default three) and a per-call
time limit from `resolve_time_limit(options)` (`deep_budget`, default 1.0 s,
clamped to a 10.0 s hard max). With an automatic budget, a free-cut material
group that places no parts retries once at the 10.0 s cap; an explicit budget is
not raised.
Initial orientation is always passed explicitly, including `any`; omitting it
would inherit the engine's vertical default. NonExact staging permits final
isolated-part trims beyond the main alternating subdivisions.

### 3.3a Rotation and grain (the `ORIENTED` column)

Rotation is controlled **per item** via PackingSolver's `ORIENTED` column
(`ORIENTED = 1` forbids the solver from rotating that item), so a single
mechanism covers two cases:

- **Free rotation** (no grain lock) → `ORIENTED = 0`.
- **Grain lock** (always on for parts with `grain`) → for each grained part,
  `lock_rotation(inst, stock_grain)` decides the required orientation; the item
  is pre-rotated to it (`_oriented_dims`) and marked `ORIENTED = 1`. Ungrained
  parts stay rotatable. PackingSolver's x-axis is the stock-length axis, so a
  part keeps its natural orientation when its grain matches the stock grain and
  is rotated 90° when it doesn't. `_bucket` splits same-shape parts with
  different required orientations into distinct item types. The feasibility
  oracle's **grain** check (`validate._check_grain`) independently verifies every
  grained, non-square placement landed in the orientation its grain requires.

When a material has stock with both grain directions, one item orientation
cannot describe both kinds of bin. CutNest separates the stocks by grain,
uses partial knapsack solves to allocate parts, trying both group orders and
variants prioritizing parts that fit only one grain group.
It selects the candidate with fewest unplaced parts, then the selected
objective. This is a heuristic, not a globally optimal allocation; it can
require additional solver calls. Prototype-first uses its two-phase fallback
for the entire job when any material group has mixed-grain stock.

### 3.4 Binary resolution

`_binary(name)` resolves a PackingSolver binary in order:

1. `$CUTNEST_PACKINGSOLVER_BIN` — a directory holding the binaries (given one
   binary's path, the sibling is resolved by name from the same directory).
2. `user_bin_dir()` — `$XDG_DATA_HOME/cutnest/bin` (typically
   `~/.local/share/cutnest/bin`), where `cutnest-install-packsolver` writes by
   default; venv-independent so any entry point on the machine finds it.
3. `cutnest/_bin/` inside the installed package.

`available()` / `available_free()` report whether the guillotine / free binary
resolves. [`install_packsolver.py`](../src/cutnest/install_packsolver.py)
(`cutnest-install-packsolver`) builds both binaries from upstream via CMake and
installs them into `user_bin_dir()`.

### 3.5 Self-validation (never ship a bad layout)

After solving, each strategy runs the feasibility oracle
([`validate.py`](../src/cutnest/pack/validate.py)) on its own result; on any
violation it **degrades to all-unplaced** (`sheets=()`, every part `unplaced`)
and logs a warning, rather than emit an infeasible plan. The oracle checks:

- **bounds / geometry / overlap** — every part fits its sheet and no two parts
  overlap (always).
- **clearance** — parts have at least `kerf + part_spacing` separation in
  either cutting mode, including diagonally adjacent parts.
- **accounting** — placements + unplaced reconcile with the plan by identity.
- **inventory** — any full sheets beyond `quantity` are explicitly recorded in
  `extra_stock`; offcuts cannot exceed the declared quantity.
- **guillotine decomposability** — the layout is a valid guillotine cut tree
  (gated on `cut_method == "guillotine"`).
- **grain** — every grained part sits in its required orientation.
- **lower bound** — placed-part area does not exceed available sheet area.

## 4. Prototype-first packing

One full copy of each assembly marked `prototype = true` is packed automatically
onto the **front** sheets, so the shop can cut and assemble a single unit before
committing the full run. [`PrototypeFirstStrategy`](../src/cutnest/pack/prototype.py)
wraps the inner strategy and splits instances into *prototype*
(`assembly_index == 0` of a prototype assembly) and *bulk*:

- **Guillotine inner without mixed-grain stock** (`PackSolverStrategy`) →
  `_knapsack_solve`: solve the prototype set alone to learn how many front
  sheets `N` it needs, then
  `knapsack_front` co-packs the prototype set with bulk onto those `N` sheets
  using PackingSolver's `knapsack` objective. Each prototype's profit exceeds
  the combined area-profit of all bulk parts, preserving priority
  without relying solely on an unnecessarily large fixed profit. The search also
  samples the previous higher profit scale when distinct, because its different
  layout can yield a better whole-job result. A failed fill trial is logged and
  skipped. Each candidate packs its remaining bulk onto reduced inventory.
  The prototype-only front remains a candidate even if all fill trials fail.

  CutNest also tries a normal pack of all instances of the material. It skips
  this extra solve for a single stock type when a complete candidate meets both
  area lower bounds (total sheets and prototype sheets) and no cutting effort
  comparison is requested. Only a complete, validated normal pack competes.
  `_front_load` looks for a smaller set of sheets covering the prototype
  quantities. It considers smaller sets first and caps the search at 4,096
  sheet visits per material. If the budget runs out it retains the original
  prototype locations. It can swap instance assignments between blanks with
  identical material, dimensions, grain and edge banding. Geometry stays fixed.
  All prototype sheets precede bulk sheets, with indices reassigned per stock.

  Candidates rank by missing parts, selected material objective, sheet count
  and prototype sheet count, in that order. With repeatable settings enabled,
  ties then use consumed area, inferred settings and cuts across the materials
  selected so far. The search is bounded and cannot guarantee a global optimum.
  `knapsack_front` honours grain lock via the same per-item `ORIENTED`
  mechanism ([§3.3a](#33a-rotation-and-grain-the-oriented-column)).
- **Any other inner** (the free strategy, or the test-only `NaiveStrategy`) or
  any mixed-grain material group → `_fallback`: a plain two-phase pack
  (prototype set, then bulk) with no joint fill. `knapsack_front` is
  guillotine-only, so **free + prototype currently uses this looser two-phase
  path** (see [§6](#6-known-limitations)).

`--no-prototype-fill` (`fill_gaps=False`) always uses `_fallback`, so the front
sheets hold prototype parts only.

## 5. Parametric optimization

`--optimize-params` grid-searches soft `[param.*]` dimensions for the selected
sheet-count or cost objective, then solves once more at the winning values.
[`params.py`](../src/cutnest/params.py) `optimize_params`:

- Builds the full grid (product of each param's `min..max` by `step`) and
  rejects it if it exceeds `--param-trials` (default 2000) — coverage is never
  silently truncated.
- Each trial substitutes dimensions into the raw project and solves through the
  **same** `pool_for` engine, passing the full `options` (so a configured
  `deep_budget` applies to trials too) and the same prototype-first,
  and fewer-cuts settings as the final solve.
- Surfaces a clear `ParamError` when no `[param.*]` block is defined, the
  cut method has no engine, or the engine's binary is missing.
- Ranking: placement-first (drop nothing), then the selected objective, then
  sheet count and waste as tie-breakers.
  Deterministic; pure Python, no third-party dependency.

For guillotine jobs, `prefer_fewer_cuts` compares the original layout with
permitted first-cut directions and two-stage alternatives, including each
permitted first-cut direction, when three stages are allowed. It ranks valid
layouts by unplaced parts, primary objective, sheet count, job-wide repeat-stop
settings, then saw-pass count (`cutnest.pack.cut_metrics`). A setting is the
rounded slice width plus its cut direction; equal widths can share a repeat
stop across sheets only in the same direction. The metric derives slice widths
from reconstructed cut trees, so it is a heuristic, not strip identification
or an executable cut sequence. The PDF includes an additional setting-batch
index referencing the sheet diagrams.

The wrapper also evaluates a bounded experimental strip generator. It groups
parts by repeated widths, packs them into lengthwise strips, tries common
strip-width choices and row orders, without filling strip ends. Each candidate
has a two-stage cutting structure: rip the sheet into equal-width rows, then
crosscut parts within each row. It is limited to three-stage jobs with one fresh
stock size per material; candidates must pass geometry, inventory and grain
checks. It is skipped for fixed first-cut directions and prototype-first runs.
It is a heuristic and can increase solve time; benchmark results are recorded
in the optimizer worklog.

## 6. Known limitations

- **Free + prototype is loose.** The dense knapsack-front co-pack is
  guillotine-only; `cut_method = "free"` with prototypes falls back to a
  plain two-phase pack, which leaves more waste on the front sheets.
- **No proven-optimal certificate.** PackingSolver is an anytime tree search, so
  CutNest reports a sheet count but no LP lower bound / optimality proof
  (`Solution.lower_bound` is always `None`).
- **Source installs need binaries.** Prebuilt platform wheels bundle the
  binaries; source installs may need `cutnest-install-packsolver`. See
  [packaging](packaging-wheels.md) for wheel availability.

## 7. Historical context

CutNest originally pursued a **multi-engine, two-axis design**: a matrix indexed
by `cut_method × objective` (`ease` vs `yield`), with several in-tree packers
(`cuts` beam search, a `rectpack` `waste`/`rect-*` pool, a `nest` free packer),
a two-stage Gilmore–Gomory **column-generation** engine (`colgen`) that emitted
an LP "proven optimal" certificate, an `orsat` CP-SAT model, and a multi-tier
ranking layer that picked a winner from a candidate pool.

A **Phase-0 oracle benchmark** measured the in-tree guillotine pool against
PackingSolver and gdrr-2bp over the bench projects. PackingSolver matched or beat
the pool on every job — including closing the three one-sheet gaps the pool lost
(two needing 3-stage layouts, one a 2-stage search-quality gap) — and reached
its best in < 0.1 s even on ~1200-part jobs, where the Python pool took ~15 s and
`colgen` ~25 s. So the stronger engine was also the faster one at scale.

Given that, the entire in-tree packing layer, the objective axis, and the
ranking pool were **retired** in favour of wrapping PackingSolver as the single
engine per cut method. `Placement` / `Sheet` / `Solution`, the `validate.py`
oracle, `cut_tree.py` (guillotine cut-tree reconstruction, used now only for
reporting cut counts and offcuts on guillotine layouts), the offcut/reuse
reporting metrics, `--prototype`, and `--optimize-params` were kept.

