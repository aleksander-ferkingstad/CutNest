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

CutNest plans how to cut parts out of sheet stock for two machine classes:

- **track saw / table saw → `cut_method = "guillotine"`** — every cut is a full
  edge-to-edge pass.
- **CNC router / water jet / laser → `cut_method = "free"`** — parts may be
  nested arbitrarily; no guillotine requirement.

The objective is to **minimize sheets used** (PackingSolver's `bin-packing`
objective). When stock is priced, the CLI also reports total and
offcut-adjusted cost. CutNest does **not** optimize a user-chosen secondary
objective; instead it *reports* descriptive metrics (yield, reusable offcuts,
cut count) for the layout PackingSolver returns.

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
3. `expand(project, test_fit)` → a [`Plan`](../src/cutnest/expand.py) of
   `PartInstance`s grouped by material (`--test-fit` clamps each assembly to one
   copy).
4. `pool_for(options.cut_method)` → the one strategy for that constraint; exit
   with a clear error if its binary is unavailable (`strategy.available()`).
5. If `--prototype`, wrap the strategy in `PrototypeFirstStrategy` ([§4](#4-prototype-first-packing)).
6. `strategy.solve(plan, options)` → a `Solution`.
7. Render the PDF (+ CSV/DXF if requested) and print the report.

## 3. The packing engine

### 3.1 One PackingSolver binary per cut method

[`registry.py`](../src/cutnest/pack/registry.py) maps each cut method to a single
strategy:

| `cut_method` | strategy | binary | use |
| --- | --- | --- | --- |
| `"guillotine"` | `PackSolverStrategy` (name `packsolver`) | `packingsolver_rectangleguillotine` | track / table / panel saw |
| `"free"` | `PackSolverFreeStrategy` (name `packsolver-free`) | `packingsolver_rectangle` | CNC / water jet / laser |

`pool_for(cut_method)` returns a one-element tuple of a fresh strategy instance.
There is no candidate pool and no ranking — a single engine solves each job.

Both strategies live in [`packsolver.py`](../src/cutnest/pack/packsolver.py).
Each solves **per material**: it buckets instances by shape (`_bucket`, which
groups identical `(length, width)` parts and tracks copies), writes
PackingSolver `items.csv` / `bins.csv`, shells out to the binary with a
certificate path, and parses the certificate back into validated `Sheet`
geometry.

### 3.2 Shared solution model

[`base.py`](../src/cutnest/pack/base.py) defines the types every strategy
produces — unchanged across the pivot, and general enough for both guillotine
and free layouts:

- `Placement(instance, x, y, length, width, rotated)` — one part on one sheet
  (dimensions are the placed orientation, never inflated by kerf).
- `Sheet(stock_id, index, length, width, placements, trim_edge)` — usable area
  is nominal minus `2·trim_edge`; exposes `used_area` / `yield_fraction`.
- `Solution(strategy, sheets, unplaced, lower_bound=None)`.
- `Strategy` (Protocol): `name`, `solve(plan, options) -> Solution`, and
  `available() -> bool` (whether the strategy's binary resolves).

`Solution.lower_bound` is a vestigial field for a proven-optimal certificate; no
current engine sets it (PackingSolver is an anytime tree search, not an LP
method, so it provides no lower bound), so it is always `None` today.

### 3.3 Kerf handling differs by binary

- **Guillotine** passes kerf to the binary via `--cut-thickness`, in scaled
  integer form (`_to_i`, `_SCALE = 10` → 0.1 mm resolution). The solver accounts
  for the blade width between cuts.
- **Free** has no cut-thickness option, so kerf is **reserved by inflation**:
  every item and every bin is grown by `kerf` before solving, then
  `_placement_free` un-inflates each placement back to the part's true extent.
  Packed parts therefore keep a ≥ `kerf` gap. With `kerf = 0` (e.g. a laser),
  parts may abut.

PackingSolver runs with `_DEFAULT_STAGES = 3` guillotine stages and a per-call
time limit from `resolve_time_limit(options)` (`deep_budget`, default 1.0 s,
clamped to a 10.0 s hard max).

### 3.3a Rotation and grain (the `ORIENTED` column)

Rotation is controlled **per item** via PackingSolver's `ORIENTED` column
(`ORIENTED = 1` forbids the solver from rotating that item), so a single
mechanism covers three cases:

- **Free rotation** (`allow_rotation = true`, no grain lock) → `ORIENTED = 0`.
- **Global no-rotation** (`allow_rotation = false`) → `ORIENTED = 1` on every
  item, in its natural orientation.
- **Grain lock** (`respect_grain = true`) → for each grained part,
  `lock_rotation(inst, stock_grain)` decides the required orientation; the item
  is pre-rotated to it (`_oriented_dims`) and marked `ORIENTED = 1`. Ungrained
  parts stay rotatable. PackingSolver's x-axis is the stock-length axis, so a
  part keeps its natural orientation when its grain matches the stock grain and
  is rotated 90° when it doesn't. `_bucket` splits same-shape parts with
  different required orientations into distinct item types. The feasibility
  oracle's **grain** check (`validate._check_grain`) independently verifies every
  grained, non-square placement landed in the orientation its grain requires.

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
- **kerf clearance** — adjacent parts keep a blade gap (gated on
  `cut_method == "guillotine"`).
- **accounting** — placements + unplaced reconcile with the plan by identity.
- **inventory** — no stock is used beyond `quantity`.
- **guillotine decomposability** — the layout is a valid guillotine cut tree
  (gated on `cut_method == "guillotine"`).
- **grain** — every grained part sits in its required orientation (gated on
  `respect_grain`).
- **lower bound** — placed-part area does not exceed available sheet area.

## 4. Prototype-first packing

`--prototype` packs one full copy of each assembly marked `prototype = true`
onto the **front** sheets, so the shop can cut and assemble a single unit before
committing the full run. [`PrototypeFirstStrategy`](../src/cutnest/pack/prototype.py)
wraps the inner strategy and splits instances into *prototype*
(`assembly_index == 0` of a prototype assembly) and *bulk*:

- **Guillotine inner** (`PackSolverStrategy`) → `_knapsack_solve`: solve the
  prototype set alone to learn how many front sheets `N` it needs, then
  `knapsack_front` densely co-packs the prototype set (profit `_HIGH_PROFIT =
  10¹²`, so a full set is guaranteed on the front) with as much bulk as fits
  (profit = area, so the solver fills the leftover space) onto those `N` sheets
  using PackingSolver's `knapsack` objective. Leftover bulk then bin-packs onto
  fresh sheets on reduced inventory. `knapsack_front` honours grain lock via the
  same per-item `ORIENTED` mechanism ([§3.3a](#33a-rotation-and-grain-the-oriented-column)).
- **Any other inner** (the free strategy, or the test-only `NaiveStrategy`) →
  `_fallback`: a plain two-phase pack (prototype set, then bulk) with no joint
  fill. `knapsack_front` is guillotine-only, so **free + prototype currently
  uses this looser two-phase path** (see [§6](#6-known-limitations)).

## 5. Parametric optimization

`--optimize-params` grid-searches soft `[param.*]` dimensions for the layout
that uses the fewest sheets, then solves once more at the winning values.
[`params.py`](../src/cutnest/params.py) `optimize_params`:

- Builds the full grid (product of each param's `min..max` by `step`) and
  rejects it if it exceeds `--param-trials` (default 2000) — coverage is never
  silently truncated.
- Each trial substitutes dimensions into the raw project and solves through the
  **same** `pool_for` engine, passing the full `options` (so a configured
  `deep_budget` applies to trials too). There is no separate solver for trials
  and no warm-up phase; the final solve at the winning dimensions runs the
  normal pipeline.
- Surfaces a clear `ParamError` when no `[param.*]` block is defined, the
  cut method has no engine, or the engine's binary is missing.
- Ranking: placement-first (drop nothing), then fewest sheets, then least waste.
  Deterministic; pure Python, no third-party dependency.

## 6. Known limitations

- **Free + prototype is loose.** The dense knapsack-front co-pack is
  guillotine-only; `cut_method = "free"` with `--prototype` falls back to a
  plain two-phase pack, which leaves more waste on the front sheets.
- **No proven-optimal certificate.** PackingSolver is an anytime tree search, so
  CutNest reports a sheet count but no LP lower bound / optimality proof
  (`Solution.lower_bound` is always `None`).
- **Binaries are not bundled.** Users must build them once via
  `cutnest-install-packsolver`. Per-platform prebuilt wheels (cibuildwheel) are
  the live packaging follow-up, so `uv tool install cutnest` would ship them.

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

### Provenance

The retired design was synthesized from a research + design +
adversarial-verification workflow (June 2026): a method survey (column
generation / branch-and-price, exact guillotine DP, monolithic MIP/CP,
metaheuristics), four independent architecture proposals, and four verified
claims. Key external anchors: Gilmore–Gomory set-cover CSP;
Mrad/Meftahi/Haouari two-stage guillotine branch-and-price; Côté–Iori
normal-point DP; and `fontanf/PackingSolver`, which the Phase-0 benchmark
ultimately selected as the engine.
