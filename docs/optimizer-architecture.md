# CutNest optimizer architecture (long-term anchor)

> **Update — CutNest is now PackingSolver-native.** After the Phase-0 oracle
> benchmark (PackingSolver matched or beat the in-tree pool on every project and
> was faster at scale), the in-tree packing layer was retired in favour of
> wrapping [fontanf/PackingSolver](https://github.com/fontanf/packingsolver)
> (MIT) as the single guillotine engine ([`pack/packsolver.py`](../src/cutnest/pack/packsolver.py)).
> **Removed:** the `cuts` beam, the `rectpack` `waste`/`rect-*` pool, the `nest`
> free packer, the `colgen` column-generation engine + LP certificate, the
> `orsat` CP-SAT model, and the `ease`/`sequential` objective axis (CutNest no
> longer ranks a pool — it solves once with PackingSolver and validates the
> result). **Kept:** the TOML model, `--prototype`, parametric `--optimize-params`,
> the `validate.py` feasibility oracle, and the offcut/reuse reporting metrics.
> The multi-engine, two-axis design described below is **historical context**
> for how we got here; it no longer reflects the code. `cut_method="free"` is
> now wired too: it routes to PackingSolver's `rectangle` solver
> ([`PackSolverFreeStrategy`](../src/cutnest/pack/packsolver.py); kerf reserved
> by inflating each part since that solver has no cut-thickness option). The
> remaining live follow-up is bundling both binaries into per-platform wheels
> (cibuildwheel) so `uv tool install cutnest` ships them.

> Status (historical): **living plan** — the design we built toward before the
> PackingSolver pivot above.

## 1. The product goal

CutNest plans how to cut parts out of sheet stock. The long-term tool must support:

- **Machines / cut constraint**
  - **track saw / table saw → `guillotine`** (every cut is a full edge-to-edge pass)
  - **CNC / water jet / laser → `free`** (arbitrary nesting; no guillotine requirement)
- **Primary objective (always):** minimize **sheets used → cost**.
- **Secondary objective (user-chosen):** **`ease`** (fast, few-setup, hard-to-mis-cut)
  or **`yield`** (maximum material utilization).

A user picks a cell of the matrix, e.g. *track saw + ease*, *track saw + yield*,
*CNC + yield*. **The priority right now is `guillotine` + `ease`.**

## 2. The two axes (the anchor model)

The optimizer is organized around **two orthogonal axes plus a constant primary
objective**. Everything else (which algorithm runs, how cuts are scored) is a
consequence of where you are in this matrix.

| | objective = **ease** | objective = **yield** |
| --- | --- | --- |
| constraint = **guillotine** | `cuts` beam search **(today)** | column-generation engine *(Phase 2)*; rectpack family interim |
| constraint = **free** | (ease ≈ minor for CNC) *(Phase 3)* | free nester *(Phase 3)* |

- **Primary** key is identical in every cell: `(sheets)`, or `(cost)` when stock
  is priced. We never trade a sheet for a secondary gain.
- **Secondary** key leads with **consolidation** in *both* objectives, because
  at equal sheet count the total waste area is fixed, so the only economic lever
  is the *shape* of the leftover: a near-full recovered piece (≈ a sheet you
  didn't cut, ~4K NOK for birch) beats the same area scattered as confetti. The
  lead key is `-reuse_value` — each offcut's area weighted by a reusability
  factor `f ∈ [0,1]` (0 below `min_reusable_side`, → 1 for big square-ish
  pieces; see `metrics.reusable_value`). Summing *weighted* area neither
  over-rewards marginal strips nor ignores total area for one photogenic big
  piece. `-largest_reusable` is the next key (a deterministic tiebreaker). The
  objectives then differ only in the tail:
  - `ease`  → `(-reuse_value, -largest, operations, cuts, saw_travel)` —
    guillotine cut tree; saw-effort terms break consolidation ties.
  - `yield` → `(-reuse_value, -largest, -part_fit)` — `part_fit` is the
    *lowest* key on purpose: it counts (template × offcut) pairs, so it rewards
    fragmentation and must never outrank the weighted-value signal.
  - The reusability factor `f` is a deliberately simple, demand-free heuristic
    (tunable curve constants). The principled upgrade path is to replace `f`
    with a **job-history demand estimate** — the deferred demand-profile feature
    — which is the only way to make "usable" workshop-correct rather than
    assumed.
- **Constraint** decides which layouts are legal and which solvers may run.

This keeps three concerns separate that today are tangled inside each "strategy":
**algorithm** (how we search), **constraint** (what's legal), **objective**
(what we optimize after sheets). Untangling them is what makes the matrix
expandable without an N×M strategy explosion.

## 3. Research-backed engine decisions

Findings from the literature + software survey + adversarial verification
(June 2026). Provenance: see §8.

1. **The monolithic CP-SAT `orsat` is the wrong engine — retire it.** Reproduced:
   on the 96-part bench it returns `FEASIBLE`, incumbent 5 (= the `cuts`
   warm-start, never improved), lower bound stuck at 3 — the position-based LP
   relaxation is hopeless and the gap never closes. It also can only express the
   two-stage shelf layouts `cuts` already searches, and its objective is
   sheets-only so it can never move the ease tie-break. Where it *does* beat
   `cuts` (grain-locked 5→4, with-oversize 4→3) the shipped `waste`/`rect-*`
   heuristics already match it. Net: it adds nothing today.

2. **The strongest engine for the `yield` column is per-stock two-stage
   Gilmore–Gomory column generation.** One variable per *cutting pattern* (a full
   two-stage shelf layout of one sheet); a GLOP restricted master minimizes
   `Σ cost_p · x_p`; patterns are generated on demand by a **nested-knapsack DP
   pricer** (inner = best strip for a given strip-height, outer = best set of
   strips for the sheet). The set-cover LP bound is provably tight (LP–IP gap
   < 2, ~< 1 in practice), so it **proves** optimal sheet/cost in seconds on
   hundreds of parts, and it **scales by distinct part TYPE, not part count** —
   the 1200-part stress case (few types, high demand) is the *easy* regime.
   Every column is two-stage **by construction**, so the track-saw property
   can't be violated.

3. **No drop-in Python library does this.** `opcut` is greedy-only; `pyvpsolver`
   (arc-flow, CBC-bound) is research-grade; `PyGCGOpt`/GCG and Coluna.jl aren't
   Python-native turnkey. The actual SOTA is **`fontanf/PackingSolver`**
   (C++ anytime tree search, Python wrapper `(py)packingsolver`) — a candidate to
   **vendor/wrap** for the yield/free cells rather than build. We must build the
   master + pricer ourselves for full control over cut-ease and our data model.

4. **Cut-ease is not free in any exact method** — published CG/B&P optimize
   sheets/yield only. We make ease first-class in two places: **(a)** bias the
   pricer toward few-strip / full-rip / shared-height patterns, and **(b)** after
   proving the optimal sheet count, a **second master pass** minimizes an ease
   cost over equal-sheet pattern sets. This is what `orsat` structurally can't do.

5. **For real instance sizes, a metaheuristic (LNS / SA over slicing trees) plus
   the fast heuristic delivers more value sooner than from-scratch
   branch-and-price** — because our objective is multi-criteria (ease/cost) and
   exact methods optimize sheets/yield only. The pragmatic path is **LNS now +
   an LP/pattern lower bound for the "proven optimal" certificate**, with full
   branch-and-price (Ryan–Foster branching that survives pricing) explicitly
   **out of scope** until a yield user demands certified integer optimality.

6. **For `guillotine + ease` (today's priority), `cuts` is already near-optimal**
   and effectively instant. The cheap, high-value addition there is a
   **column-generation lower bound** that lets the CLI report *"5 sheets — proven
   optimal"* (or the gap), without replacing the heuristic. CP-SAT is demoted to
   an optional single-sheet pricing oracle (the regime where it is strong).

## 4. Target architecture

### 4.1 Shared solution model (unchanged)
`Placement` / `Sheet` / `Solution` (`pack/base.py`) already generalize: a CNC
nest is still a set of placements. Keep them. `cut_tree.py` (guillotine cut tree)
is constraint-specific and only used for `guillotine` ease metrics.

### 4.2 Solver capability (the key refactor)
A solver declares **which cells it serves** instead of hardcoding one behavior:

```python
class Strategy(Protocol):
    name: str
    cut_method: CutMethod                 # "guillotine" | "free"
    objective: Objective | None           # "ease" | "yield" | None (constraint-neutral)
    def solve(self, plan: Plan, options: Options) -> Solution: ...
```

All guillotine solvers produce *valid guillotine layouts*; the `objective` only
selects the **rank key**, not legality. So the candidate pool is keyed by
**constraint**, and the **objective** selects scoring. (A future free nester is
the first solver with `cut_method="free"`.)

### 4.3 Objective lives in the optimizer, not as a post-hoc CLI tweak
`Options.objective` (project-level) + `--objective` (CLI override), default
`ease`. The orchestrator selects the rank key from the objective; eventually the
CG engine takes the ease/yield objective *into* its master/pricer rather than
ranking after the fact.

### 4.4 Metrics organized by tier (`pack/metrics.py`)
- **Primary:** `sheets_used`, or `total_cost` when every used stock is priced.
- **Secondary lead (both objectives):** `reuse_value` — reusability-weighted
  offcut area (`Σ area·f`, `f ∈ [0,1]`; see §4.1), then `largest_reusable_offcut`
  as a tiebreaker. `min_reusable_side` defaults to **100 mm** so kerf slivers
  score `f = 0` instead of masquerading as reusable scrap. `total_reusable_offcut`
  (unweighted binary total) and `largest_reusable_offcut` remain available
  metrics — `reuse_value` is the generalisation (binary total = `f` as a step,
  largest = single best piece).
- **Secondary — ease tail (guillotine):** `operations`, `cuts`, `saw_travel`
  from the cut tree. (Free/CNC ease — toolpath length, pierces — is a future
  metric.)
- **Secondary — yield tail:** reusable-scrap `part_fit` (lowest priority —
  fragmentation-biased, see §4.1).
- Rank keys: `ease_rank_key`, `yield_rank_key`; both crash-safe (a
  non-reconstructable layout sorts last).

### 4.5 Module layout (target)
```
pack/
  base.py        # Placement/Sheet/Solution + Strategy protocol (+ capabilities)
  metrics.py     # primary + ease + yield rank keys; objective -> key selector
  registry.py    # capability matrix: pool_for(cut_method, objective)
  cuts.py        # (guillotine, ease) beam — the default, near-optimal
  waste.py       # (guillotine, yield) rectpack variants — interim yield pool
  cut_tree.py    # guillotine cut-tree reconstruction + ease metrics
  # Phase 2:
  types.py       # collapse instances -> part TYPES with demand (scale lever)
  pricer.py      # nested two-stage guillotine knapsack DP (+ optional CP-SAT)
  colgen.py      # GLOP restricted master + column loop + integer recovery
  bound.py       # LP lower-bound certificate ("proven optimal" / gap)
  # Phase 3:
  nest.py        # (free) CNC/water/laser nester
  # Phase 4:
  polish.py      # slicing-tree LNS/SA deep-optimize (multi-objective)
```

## 5. Phased roadmap

### Phase 1 — the two-axis skeleton (NOW; mostly plumbing, no new algorithm)
Make the axes first-class and serve `guillotine + ease` cleanly.
- `Options.objective: "ease" | "yield"` (default `ease`); CLI `--objective`
  replaces `--tiebreak`; `reuse_rank_key` → `yield_rank_key`.
- Metrics expose `ease_rank_key` / `yield_rank_key` + an `objective → key`
  selector.
- Registry documents the capability matrix; `pool_for(cut_method, objective)`;
  `free` returns an empty pool and the CLI errors gracefully (solver arrives in
  Phase 3).
- `orsat` stays opt-in but is documented as a placeholder to be replaced by the
  Phase-2 CG engine (do not invest further in the monolithic model).
- **Outcome:** track-saw + ease works cleanly; architecture shaped for the rest.

### Phase 2 — the `guillotine + yield` engine + the certificate ✅ shipped
- [`types.py`](../src/cutnest/pack/types.py) — bucket instances into part
  types with demand (the scale lever).
- [`pricer.py`](../src/cutnest/pack/pricer.py) — nested two-stage knapsack DP
  (outer over strips, inner over rips); kerf reserved as in `cuts`; rotation +
  grain folded into the orientation set. 1 mm resolution.
- [`colgen.py`](../src/cutnest/pack/colgen.py) — `ColgenStrategy`: GLOP
  restricted master, **column pool seeded from every shipped guillotine
  heuristic** (`cuts`, `waste`, curated `rect-*`) plus per-type singletons, CG
  loop driven by the pricer's duals, lexicographic integer recovery via CP-SAT
  (min sheets, then operations). Carries `Solution.lower_bound`.
- Columns store **absolute placed slots** (`_PlacedSlot`), so n-stage seed
  layouts decode back to their exact valid geometry — no re-flow. This is what
  lets the seeds come from any packer safely.
- Registered as the opt-in `colgen` engine (gated on the `ortools` extra);
  `--deep-budget SECONDS` adds **colgen** to the ranking (`--orsat-budget`
  remains as a deprecated alias). The monolithic CP-SAT `orsat` engine has
  since been **removed** outright — colgen supersedes it.
- CLI prints the certificate: *"optimality: proven optimal (N sheets)"* or
  *"lower bound M (gap …)"*.
- **Verified** (all 11 bench projects, valid guillotine geometry, all parts
  placed): colgen is **≥ the best of the whole guillotine pool everywhere**,
  **beats it on huge-job (96 vs 97, proven optimal)**, and matches the pool's
  n-stage wins (with-oversize 3, grain-locked 4) that two-stage colgen alone
  missed — because those layouts are now seed columns.

The lower bound is **only reported when column generation converges** (the
pricer proved no improving column); a deadline cutoff withholds it (`None`)
rather than claim unproven optimality.

Ranking interaction (added with the consolidation-first keys, §4.1): colgen
minimizes operations in its integer recovery, which **spreads** waste across all
sheets — so at equal sheet count it scores *worse* on `largest_reusable_offcut`
than a shelf packer like `cuts`, which leaves a near-full recovered sheet.
Result: colgen now wins the rank only when it actually **saves a sheet** (e.g.
huge-job 96 < 97), not when it merely shaves saw setups at the cost of
fragmenting a 4K-NOK panel. On the cutlistevo demo (5 sheets either way) `cuts`
correctly wins both objectives. The `--deep-budget` run shows a timed
elapsed/total progress bar while colgen runs in a background thread; colgen
usually converges well inside its budget on real jobs.

Deferred from Phase 2: the pricer is **two-stage**, so colgen only *generates*
two-stage columns (it uses n-stage seeds but can't search deeper itself).

> **Attempted and reverted: a homogeneous 3-stage pricer** (vertical stacks of
> identical parts). It produced valid layouts but gave **zero sheet-count
> improvement on any benchmark** — column-seeding from the n-stage `rect`
> packers already captures the stacking gains — while being ~4× slower on big
> jobs and producing an **unsound lower bound** (its LP came out *above* the
> two-stage bound, impossible for a correct superset pricer → the stacked
> pricer is inexact). Not worth shipping. A correct n-stage pricer (general
> guillotine DP, exact) remains the pure-Python path to beat the pool on
> deep-guillotine jobs, but it's a larger, careful build.

Also deferred: full branch-and-price (a ≤1-sheet integrality gap can remain);
per-sheet **cost** as the master objective. On the hardest adversarial jobs
(the cutlistevo demo's 4-at-4mm-kerf) matching a commercial nester needs that
stronger search — see Phase 4.

### Phase 3 — the `free` constraint (CNC / water / laser) ✅ MVP shipped
- `cut_method="free"` now routes to a MaxRects (non-guillotine) nest pool:
  `nest-{bssf,baf}-{native,area}`, registered in
  [`registry.py`](../src/cutnest/pack/registry.py) via the generic
  `RectpackStrategy` (algorithm-agnostic), so no separate module was needed.
- Constraint-aware ranking: [`metrics.free_rank_key`](../src/cutnest/pack/metrics.py)
  ranks free layouts on **sheets only** (the guillotine cut-tree ease/yield
  metrics don't apply); the CLI selects it when `cut_method="free"`.
- Free-safe output: the CLI summary omits the cut-tree lines (cuts, offcut,
  reusable scrap, part-fit) for free layouts, and `render_pdf`
  ([render/pdf.py](../src/cutnest/render/pdf.py)) skips cut-strip drawing /
  offcut analysis when a layout isn't guillotine-decomposable. PDF/CSV/DXF all
  render a free nest cleanly.
- **MVP caveat**: the free packer is greedy MaxRects, so on some jobs it uses
  *more* sheets than the guillotine beam `cuts` (e.g. the kitchen sample: 23
  free vs 22 guillotine). A stronger free nester (better MaxRects ordering /
  LNS / wrapping `PackingSolver`) is the natural follow-up.

Still open: a free-specific secondary objective (largest maximal empty
rectangle for `(free, yield)`; toolpath/pierce count for `(free, ease)`);
machine presets that map a machine name → `cut_method` (+ per-machine cost
params: laser kerf ≈ 0, saw kerf, etc.).

### Phase 4 — high-yield engine + deep-optimize (optional, deferred)
The current pure-Python packers are not yet commercial-grade on the tightest
jobs: `nest` (free) is greedy, and `colgen` is two-stage so it can't reach the
3+-stage guillotine layouts a panel-saw optimizer (e.g. CutListEvo) uses.

> **Measured gap (Phase-0 oracle benchmark, `scripts/yield_gap.py`).** The
> in-tree guillotine pool was benchmarked against PackingSolver and gdrr-2bp
> over the 11 bench projects. **7 of 10 measurable jobs already tie the SOTA
> oracle on sheet count** (including the 31-sheet kitchen). Three lose exactly
> one sheet: `bookshelf-simple` and `huge-job` need **3-stage** layouts;
> `cutlistevo-comparison` is a **2-stage search-quality** gap (5 vs 4). Timing:
> PackingSolver reaches its best in <0.1 s on every job (incl. ~1200 parts),
> where the Python pool takes 15 s and `colgen` 25 s on `huge-job`. So the
> stronger engine is also the faster one at scale.

- **Wrap [`fontanf/PackingSolver`](https://github.com/fontanf/packingsolver)** ✅
  **shipped** as the opt-in `packsolver` strategy
  ([pack/packsolver.py](../src/cutnest/pack/packsolver.py), MIT). SOTA anytime
  tree search; its `rectangleguillotine` solver (configurable stages) closes
  all three measured gaps. CutNest shells out to the external binary (resolved
  from `$CUTNEST_PACKINGSOLVER_BIN`, `~/.local/share/cutnest/bin/` (where the
  `cutnest-install-packsolver` helper writes by default), or `cutnest/_bin/`
  inside the installed package),
  parses the placement certificate back into validated `Sheet` geometry, and
  self-checks with `validate_solution` (degrades to all-unplaced on any
  failure, so the ranker never ships a bad layout). Guillotine only; its
  `rectangle` solver for the *free* cell is the natural follow-up. Install
  flow today: `cutnest-install-packsolver` runs the upstream CMake build and
  drops the binary into `cutnest/_bin/`. Per-platform prebuilt wheels in CI
  are a future packaging step.
- **Extend the colgen pricer to n-stage** (guillotine) — pure-Python, no new
  dep; the targeted fix for the two-stage ceiling, and the only path that keeps
  the LP "proven optimal" certificate (which PackingSolver's tree search does
  not provide). Cheaper near-term win: the `cutlistevo` gap is *2-stage*, so
  strengthening colgen's pricer/column pool may close it with no new engine.
- **LNS / compaction nester** (free) — pure-Python; the targeted fix for the
  greedy free gap.
- `polish.py`: slicing-tree LNS/SA "spend N minutes" pass, multi-objective.
- Full branch-and-price (Ryan–Foster) only if a yield user needs *certified*
  integer optimality rather than LP-bound + good incumbent.
- Demand-profile reuse: rank `yield`/reuse against a directory of past
  `name.toml` projects (frequency-weighted by build quantity, keyed by
  material+thickness) — the offcut-usefulness feature.

## 6. Where each existing piece lands

| Piece | Disposition |
| --- | --- |
| `cuts.py` (beam shelf) | **Keep.** The `(guillotine, ease)` default and the CG warm-start/column seed. |
| `waste.py` + curated `rect-*` | Keep as the interim `(guillotine, yield)` pool until Phase 2; then warm-start/fallback for CG. |
| `orsat.py` (monolithic CP-SAT) | **Removed.** colgen superseded it; the budget flag is now `--deep-budget` (`--orsat-budget` kept as a deprecated alias). |
| `metrics.py` ease/reuse keys | Reframed as the `ease` / `yield` secondary keys; primary switches to **total cost** when every stock is priced. |
| `cut_tree.py` | Keep; the guillotine ease-metric + (later) pattern-ease source. Kerf-sliver discount is boundary-aware (a thin offcut at a sheet edge still counts as a cut). |
| `--tiebreak` flag | Renamed `--objective` (ease\|yield). |

> **Soundness note (post-review hardening).** colgen now: respects
> `stock.quantity` (spills overflow to the next stock, never emits more sheets
> than owned); never silently drops a part (uncovered/over-capacity parts are
> returned unplaced); checks the CP-SAT status before reading the integer
> recovery (a deadline cutoff falls back to a feasible singleton cover instead
> of garbage); and reports the LP lower bound **only** for single-stock-size
> materials with integer-mm geometry that were fully placed — so the *"proven
> optimal"* certificate can no longer be spuriously claimed. A
> `pack/validate.py` oracle enforces all of these (geometry, accounting,
> inventory, guillotine, bound) over every strategy in the test suite + a fuzzer.

## 7. Risks & open decisions

- **Pricer correctness is the whole ballgame** (Phase 2): kerf, `trim_edge`,
  `oversize`, rotation (two orientations), grain-lock (`lock_rotation`) must fold
  into the DP capacities exactly as `cuts._place` does, or columns are infeasible.
- **Raster DP table size**: clamp `_SCALE` to 1 mm; use Côté–Iori normal points;
  keep a CP-SAT single-sheet oracle + size guard as fallback.
- **Integer gap at the root** may not always close; round-up + dive gives a
  near-optimal incumbent and the LP bound gives the certificate. Full B&P is
  out of scope for the prototype.
- **Ease-weight consistency**: pattern ease cost in the master must track
  `metrics.ease_rank_key` weights, or the engine can win its internal ease
  objective yet lose the orchestrator rank.
- **Vendor vs build** for `PackingSolver` (Phase 3 free/yield): decide when we
  get there.

## 8. Provenance

Design synthesized from a research + design + adversarial-verification workflow
(method survey: column generation / branch-and-price, exact guillotine DP,
monolithic MIP/CP, metaheuristics/ML; four independent architecture proposals;
four verified claims). Key external anchors: Gilmore–Gomory set-cover CSP;
Mrad/Meftahi/Haouari two-stage guillotine branch-and-price (≈809 items optimal,
avg ~14 s); Côté–Iori normal-point DP; `fontanf/PackingSolver`. Empirical
anchor: the 96-part `cutlistevo` reproduction (CP-SAT `FEASIBLE`, bound 3 vs
incumbent 5).
