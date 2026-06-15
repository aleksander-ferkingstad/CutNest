# CutNest optimizer architecture (long-term anchor)

> Status: **living plan**. This is the design we build toward. It supersedes the
> ad-hoc "pool of strategies ranked by the CLI" shape. Implement incrementally,
> phase by phase, but never in a way that contradicts the two-axis model below.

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
- **Secondary** key is selected by `objective`:
  - `ease`  → `(operations, cuts, saw_travel, …)` — guillotine-aware (cut tree).
  - `yield` → `(reusable-scrap fit, largest reusable offcut, …)`.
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
- **Secondary — ease (guillotine):** `operations`, `cuts`, `saw_travel` from the
  cut tree. (Free/CNC ease — toolpath length, pierces — is a future metric.)
- **Secondary — yield:** reusable-scrap `part_fit`, `largest_reusable_offcut`.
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
  restricted master, warm-started from `cuts` columns + per-type singletons,
  CG loop driven by the pricer's duals, integer recovery via CP-SAT over the
  generated columns. Carries `Solution.lower_bound` (ceil of the LP value).
- Registered as the opt-in `colgen` engine (gated on the `ortools` extra);
  `--orsat-budget SECONDS` now adds **colgen** to the ranking. `orsat`
  (monolithic CP-SAT) stays reachable via `--force-strategy orsat` for
  comparison but is no longer the auto-added engine.
- CLI prints the certificate: *"optimality: proven optimal (N sheets)"* or
  *"lower bound M (gap …)"*.
- **Verified**: colgen is never worse than `cuts` on any bench project, places
  all parts with valid guillotine geometry, and **beats `cuts` on huge-job
  (96 vs 97, proven optimal)**.

Deferred from Phase 2 (documented, not built): full branch-and-price (the
integer recovery is over generated columns only, so a ≤1-sheet integrality gap
can remain — seen on `with-oversize`/`grain-locked`, where the `rect-*`/`waste`
n-stage layouts in the pool still win); per-sheet **cost** as the master
objective (currently minimizes sheet count); the cut-ease secondary master pass.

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
The current packers are not yet commercial-grade on the tightest jobs: `nest`
(free) is greedy, and `colgen` is two-stage so it can't reach the 3+-stage
guillotine layouts a panel-saw optimizer (e.g. CutListEvo) uses. Closing both:
- **Wrap [`fontanf/PackingSolver`](https://github.com/fontanf/packingsolver)** —
  SOTA anytime tree search. Crucially it serves **both** cells: its
  `rectangleguillotine` solver (configurable stages) lifts the *guillotine*
  yield, and its `rectangle` solver lifts the *free* nest. Cost: a heavy C++
  dependency to build/vendor.
- **Extend the colgen pricer to n-stage** (guillotine) — pure-Python, no new
  dep; the targeted fix for the two-stage ceiling.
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
| `orsat.py` (monolithic CP-SAT) | **Retire the engine** in Phase 2; CP-SAT survives only as an optional single-sheet pricer. Opt-in placeholder until then. |
| `metrics.py` ease/reuse keys | Reframed as the `ease` / `yield` secondary keys. |
| `cut_tree.py` | Keep; the guillotine ease-metric + (later) pattern-ease source. |
| `--tiebreak` flag | Renamed `--objective` (ease\|yield). |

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
