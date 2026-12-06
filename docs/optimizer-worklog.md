[← Back to README](../README.md)

# Optimizer worklog — "less work" for manual cutting

A fuzzy-front-end development log for the manual-cutting work.
It is written in the style taught at NTNU / TrollLABS. We probe an unclear problem
with cheap prototypes, test each one against reality, and write down what we
learned. Each entry is a decision about the next step, not a finished spec. Each
experiment ends in **persevere**, **pivot**, or **kill**.

Entry format: *Question → Prototype → Test → Result → Insight → Decision*.
Prototype IDs (`P-nn`) are permanent so later entries can refer back to them.

## Problem framing (living)

**Need:** a hobby or small-shop user cuts sheet goods by hand, mostly with a
track saw and sometimes a mitre saw. They want a plan that wastes little
material *and* is quick and easy to cut.

**Granularity (decided in P-06):** two cutting modes only, *manual* (hand-held
power tools) and *CNC/laser*. We do not model individual tools or time.
For manual cutting, the cost that matters is **how often you re-measure and
re-set the tool**. A new setup takes time and is also where most accuracy
errors start. Repeating a cut at a setting that is already in place (parallel
guides, a track square with a repeat stop) is nearly free. Saw travel time is
negligible.

**Workshop assumption (decided in P-07, refined in P-12):** the user has
parallel guides and repeat stops, so the optimizer should favour repeated cuts
over changed settings. A setting is a slice width in a particular cut
direction; it counts once per job, not once per sheet.

**What we don't know yet:**

- ~~What counts as one setup?~~ *Initial answer in P-07, refined in P-12:*
  each distinct slice width per cut direction, counted once per job (see the
  slice rule in P-07).
- How much material is a user willing to give up for less work? *(P-07: at
  most one extra sheet for "maximum efficiency", since many users use the
  scrap anyway. A slider only makes sense once layouts actually differ.)*
- Can the optimizer produce layouts that differ meaningfully in work? *(P-07:
  not at the best sheet count with today's solver. We need a generator that
  aims for repeated settings.)*

**Out of scope for now:** CNC and laser cutting. Those need a different
objective (free placement, machine time) and get their own track later.

## Hypotheses tracker

| ID | Hypothesis | Status | Evidence |
|---|---|---|---|
| H1 | Fewer cuts means less manual work. | Partly true. Among current candidates it agrees with setup count, but it overstates repeated cuts (for example 203 cuts and only 5 distinct settings on `many-strips`). | P-03, P-05, P-06 |
| H2 | A time-based work metric chooses better layouts than cut count does. | Killed. Too detailed, and its biggest "gain" (`many-strips`, −28%) came from travel and handling, which the user calls negligible. | P-05, P-06 |
| H3 | Modelling more tools (such as a table saw) improves the result. | Killed. The granularity is manual versus CNC. | P-04, P-06 |
| H4 | The solver already gives enough different layouts for the work metric to choose from. | False. At the best sheet count, ranking by settings instead of passes changes the pick on 1 of 17 benchmarks. The generator is the limit, not the ranking. | P-05, P-06, P-07 |
| H8 | The number of distinct settings (re-measure and re-set) is the right unit of manual work. | User judgement; supported by workshop experience. Not yet measured. | P-06 |
| H9 | With repeat stops and parallel guides, a setting re-used across sheets is nearly free, so job-wide distinct settings matter more than per-sheet setups. | Adopted as an assumption by the user (P-07). Not yet checked in the workshop. Settings are now direction-specific (P-12). | P-06, P-07, P-12 |
| H10 | Splitting off a block of identical parts (for example 1203 = 2 × 600 + kerf) needs its own setting. | False with repeat stops. You cut 600, then 600 again. The old setup count overcounted these; the slice rule fixes it. | P-07 |
| H5 | Giving up material (up to one extra sheet) gives a large drop in work. | Mixed. A naive repeat-first layout at +1 sheet roughly halves settings on `bookshelf-simple` (15→8) but is worse on `kitchen` (16→17). A smarter generator is needed. | P-07 |
| H6 | Joining same-height parts into strips for the mitre saw saves much work on drawer-heavy jobs. | Not supported at the success bar: the best targeted drawer grouping reduced settings 9.7% but added two passes; broader grouping lost material. | P-11 |
| H7 | Benchmark results are stable enough to trust differences of 1–2%. | False. Results differ between runs. | P-05 |
| H12 | A person optimizing naively for fewest dimension changes (rip strips at repeated sizes, crosscut with a stop) gets a layout as good as ours. | Partly true. Same sheets and fewer settings on 4 of 14 projects, but 1–5 more sheets on real jobs (kitchen 16 → 17–21). | P-08 |

## Log

### 2026-11-28 — P-01 Review and correctness fixes

- **Question:** Is the current optimizer correct before we tune it?
- **Prototype:** We reviewed the code and fixed mixed-grain packing,
  parameter-sweep objectives and outdated docs.
- **Test:** New regression tests for the fixed cases in `tests/test_validate.py`
  (mixed-grain packing) and `tests/test_params.py` (parameter-sweep objectives).
- **Result:** Committed as `15acecf`.
- **Insight:** We can only compare optimizer changes if correctness is
  settled first.
- **Decision:** Persevere and move on to optimization.

### 2026-11-28 — P-02 Optimization pass 1 (material and correctness)

- **Question:** How far is the kitchen job from the best possible sheet count?
- **Prototype:** Conservative clearance rounding, independent clearance
  validation, scarce-part-weighted mixed-grain candidates, prototype-first
  inventory safety, stricter benchmark gate, and an opt-in workshop strategy
  (`prefer_fewer_cuts`).
- **Test:** Kitchen benchmark with the real PackingSolver.
- **Result:** 16 sheets at 88.6% yield. The area-only lower bound is 15
  sheets, which is an optimistic bound.
- **Insight:** Material use is close to the limit. More effort on material has
  small returns, while how hard the plan is to cut has not been explored.
- **Decision:** Pivot the focus from material to ease of cutting.

### 2026-11-29 — P-03 Fewer-cuts ranking (pass 2)

- **Question:** Does choosing among solver variants by cut count give simpler
  plans?
- **Prototype:** The workshop strategy solves different first-cut directions and
  2- or 3-stage variants, then chooses the valid layout with the fewest cuts at
  equal sheets.
- **Test:** Kitchen benchmark with the real PackingSolver, comparing the cut
  count of the chosen layout with the previous pick.
- **Result:** On the kitchen job, the best layout had 132 cuts instead of 140.
- **Insight:** Cut count is easy to explain but crude. A long rip with
  a rail join and a short repeated crosscut count the same.
- **Decision:** Pivot to a metric that models manual work (P-04).

### 2026-11-29 — P-04 Manual work estimator

- **Question:** Can we estimate track-saw and mitre-saw work well enough to rank
  layouts?
- **Prototype:** `estimate_work` in `src/cutnest/pack/work.py`. It counts sheet
  handling, setup versus repeated setup, saw travel per metre, rail joins and
  extra time for small awkward pieces, and it can send short cuts to a mitre saw.
  Later we added a cut-order-aware scheduler and generic tool profiles with
  setup reuse across the job, such as a table saw.
- **Test:** Unit tests, and a comparison on the kitchen layout.
- **Result:** On the same layout, the built-in tools gave the same estimate as
  the earlier formula: 266.7 min with a track saw and 247.1 min with a mitre saw
  added. A table saw with example settings gave 236.9 min.
- **Insight:** The scheduler made the estimate more correct but did not change
  the numbers. The table-saw gain depends on made-up settings.
- **Decision:** Keep the core estimator. The tool-profile layer is on hold
  until it is calibrated (see P-05 and E1).

### 2026-11-29 — P-05 Does the work score pick better layouts? (17 benchmarks)

- **Question:** Does ranking by the work score choose different and better
  layouts than the default or fewest-cuts choice?
- **Prototype:** A script outside the repo that solves 6 workshop candidates per
  benchmark. It ranks them by the default choice, fewest cuts, or work score
  (track; track + mitre; track + mitre + example table saw), always after
  unplaced parts and sheet count.
- **Test:** All 17 guillotine benchmarks with the real PackingSolver, run twice.
  The picks changed between runs for 3 benchmarks.
- **Result:** Total estimated minutes across all benchmarks:

  | Tools | Default | Fewest cuts | Work score |
  |---|---|---|---|
  | Track saw | 3572 | 3549 | 3474 (−2.7%) |
  | Track + mitre | 3017 | 3004 | 2996 (−0.7%) |
  | + table saw (example) | 2670 | 2653 | 2642 (−1.0%) |

  Most of the gain came from `many-strips`, which dropped from 229 to 165 min
  (−28%). Fewest cuts missed that layout. `cost-weighted` dropped 7% and
  `edge-banding` 4%. The rest changed little or not at all.
- **Insight:**
  1. The work score uses the same formula to choose and to score, so these
     results are circular. They show the selection works, not that real cutting
     gets faster.
  2. Choosing among 6 similar layouts limits the gain. How different the
     candidates are matters more than how good the metric is.
  3. The solver gives different results between runs, so differences of 1–2%
     are noise.
- **Decision:** Persevere with the core estimator and check it against the real
  workshop. Look into simplifying the generic tool profiles. Next, focus on
  making candidates more varied and on the material-versus-work trade-off.

### 2026-11-29 — P-06 Pivot to setups (user feedback and setup-count prototype)

- **Question:** Is a time model the right granularity for manual cutting, or is
  a simpler count enough?
- **Prototype:** (1) User review of P-04 and P-05 and the E1 time study.
  (2) A script outside the repo that counts, for each candidate, the cuts,
  the distinct settings per sheet (setups), and the distinct settings across the
  job, rounded to 0.5 mm.
- **Test:** The user's workshop judgement, and the same 17 benchmarks
  and 6 candidates as P-05.
- **Result:**
  - **User:** E1 is too much work and time is too detailed. Tool choice is too
    detailed as well; the useful split is manual versus CNC. What costs time and
    accuracy is re-adjusting and measuring; cutting itself is negligible. Repeat
    stops and parallel guides make repeated cuts cheap.
  - **Prototype:** Ranking by fewest setups and by fewest cuts chose the
    **same layout in every benchmark**. Together they total 1175 setups against
    1195 for the default pick, and 218 job-wide settings against 230. The
    spread among candidates is real (kitchen 74–84 setups, edge-banding 20–32),
    but the current candidates do not separate cuts from setups.
    `many-strips` shows why counts differ: 203 cuts, 12 setups and 5 distinct
    settings.
- **Insight:**
  1. Setup count is simpler than time and closer to what the user feels. It
     also explains accuracy, not only effort.
  2. With today's candidates the metric does not change the pick; cut count
     is already a good stand-in. Setups only pay off once we produce layouts
     designed to repeat settings: grouping equal heights into strips (E5) and
     more varied candidates (E3).
  3. Whether settings carry over between sheets depends on the cut order the
     plan tells the user to follow. That is a plan-presentation question (E6),
     not a packing question.
- **User addition:** Let the user choose maximum efficiency, balanced or
  maximum utilization, or a sliding factor (folded into E4).
- **Decision:** Pivot. Replace the time estimator with a setup-count metric
  (manual mode) and drop the tool profiles (E7 decided). Drop the E1 time
  study. Prioritise E5 and E6.

### 2026-11-29 — P-07 Is the ranking or the solution space the limit?

- **Question:** The user suspected that optimizing sheets first leaves too few
  layouts to choose from. Is that true? And how should settings be counted when
  repeat stops are assumed?
- **User decisions:** A slider only makes sense if moving it changes the
  layout. "Maximum efficiency" may use **one extra sheet**. Assume parallel
  guides and repeat stops, so repeated cuts are favoured over changed settings.
- **Prototypes** (throwaway scripts outside the repo):
  1. **Slice rule for settings.** A run of parallel cuts in a region is cut
     slice by slice off one edge. Each distinct slice width is one setting,
     counted once per job. The last slice falls off without a setting when
     there is no waste. Kerf slivers are ignored.
  2. **Naive repeat-first shelf packer.** Each part gets the strip height
     that most parts share (grain respected). Strips are filled first-fit
     along the sheet, then stacked first-fit onto sheets. The result is built
     as a real `Solution`, so it goes through the same validator and metric
     as the solver.
- **Test:** 17 benchmarks with the real PackingSolver. All shelf layouts were
  valid. Multi-stock and offcut projects were skipped for the shelf packer.
- **Result:** Job-wide settings (slice rule). *Floor* is the number of distinct
  part dimensions; no layout can need fewer settings.

  | Project | Floor | Solver: sheets, settings (range over candidates) | Shelf: sheets, settings |
  |---|---|---|---|
  | bookshelf-simple | 5 | 3, 15 | 4 (+1), 8 |
  | edge-banding | 6 | 4, 10–21 | 5 (+1), 9 |
  | cutlistevo-comparison | 11 | 4, 31–33 | 5 (+1), 27 |
  | kitchen-cabinets | 8 | 6, 22–33 | 8 (+2), 18 |
  | kitchen | 5 | 16, 16–19 | 17 (+1), 17 |
  | multi-stock | 4 | 6, 9 | 6 (+0), 6 |
  | with-oversize | 8 | 3, 15–22 | 4 (+1), 15 |
  | workshop | 3 | 2, 6–7 | 2 (+0), 6 |
  | huge-job | 6 | 95, 18 | 102 (+7), 14 |

  At the best sheet count, ranking by fewest settings picks the same layout
  as ranking by fewest passes on 16 of 17 benchmarks. The exception is
  `kitchen-cabinets`: 22 → 20 settings for 2 more passes.
- **Insight:**
  1. **The user was right: the solution space is the limit.** Better ranking
     cannot help when nearly all candidates at the best sheet count are
     equally hard to cut.
  2. **The P-06 setup count overcounted.** It counted cuts that split off a
     block of identical parts, for example 1203 = 2 × 600 + kerf, or 2406 on
     the kitchen job. With a repeat stop, those are repeated 600 cuts. The
     slice rule removes them.
  3. **There is room in principle.** Even the solver's best kitchen layout
     needs 16 settings for 5 distinct part dimensions. The extra settings come
     from composite stage cuts, for example a 2089 mm region that holds a
     sub-layout.
  4. **A naive repeat-first layout is not good enough.** At +1 sheet it helps
     on projects with a few shared dimensions (bookshelf 15→8,
     kitchen-cabinets 22→18 but at +2 sheets). It is worse on the kitchen job
     (17 settings on 17 sheets versus 16 on 16).
- **Decision:** Persevere, but on the **generator**, not the ranking or
  the slider. The next prototype joins identical parts into strips *before*
  PackingSolver sees them (E5), so the solver keeps its yield while the layout
  is forced to repeat settings. The slider (E4) waits until a generator
  produces layouts that actually differ.

### 2026-11-29 — P-08 How does a naive "fewest changes" person compare?

- **Question (user):** Most people cut naively and aim for the fewest changes
  in dimension, that is, for repeats. How does that compare with our
  optimizer?
- **Prototype:** A "human" strip packer (throwaway script). Rip full-length
  strips at a shared dimension, crosscut parts with a repeat stop, stack
  strips onto sheets first-fit. It tries 12 variants: strips along either
  sheet axis; strip height chosen as the most repeated, the narrowest or the
  widest side; and with or without filling the strip end with smaller parts
  (3-stage only). Two picks: the variant with the **fewest settings** (the
  pure naive person) and the one with the **fewest sheets** (a careful person).
- **Test:** The 14 guillotine benchmarks with one sheet size per material
  (`multi-stock` qualifies: two materials, one size each). Skipped:
  `cost-objective`, `mixed-grain` and `offcut-reuse` (several sizes or
  offcuts). Real PackingSolver, same validator and slice-rule metric for
  both. Invalid variants were discarded.
- **Result:** Sheets / yield / job-wide settings / cuts.

  | Project | Floor | Solver | Human, fewest sheets | Human, fewest settings |
  |---|---|---|---|---|
  | kitchen | 5 | 16 / 89% / 16 / 132 | 17 / 83% / 17 / 135 | 21 / 67% / 11 / 135 |
  | kitchen-cabinets | 8 | 6 / 74% / 20 / 73 | 7 / 64% / 15 / 71 | 9 / 50% / 14 / 67 |
  | cutlistevo-comparison | 11 | 4 / 94% / 29 / 121 | 5 / 75% / 24 / 110 | same |
  | bookshelf-simple | 5 | 3 / 87% / 15 / 36 | 4 / 65% / 8 / 32 | same |
  | with-oversize | 8 | 3 / 88% / 15 / 56 | 4 / 66% / 14 / 54 | same |
  | edge-banding | 6 | 4 / 80% / 10 / 34 | 4 / 80% / 13 / 35 | 6 / 54% / 6 / 34 |
  | grain-locked | 6 | 4 / 74% / 12 / 39 | 4 / 74% / 13 / 40 | 5 / 59% / 12 / 38 |
  | huge-job | 6 | 95 / 96% / 18 / 1532 | 97 / 94% / 15 / 1399 | 150 / 61% / 11 / 1378 |
  | **imperial** | 4 | 3 / 84% / 8 / 31 | **3 / 84% / 7 / 23** | same |
  | **multi-stock** | 4 | 6 / 70% / 9 / 36 | **6 / 70% / 6 / 36** | 7 / 60% / 4 / 37 |
  | **workshop** | 3 | 2 / 39% / 6 / 19 | **2 / 39% / 3 / 18** | same |
  | **many-strips** | 2 | 3 / 67% / 4 / 203 | **3 / 67% / 3 / 203** | same |
  | cost-weighted | 3 | 3 / 65% / 7 / 63 | 3 / 65% / 8 / 65 | same |
  | tight-kerf-fit | 1 | 1 / 99% / 1 / 3 | same | same |

- **Insight:**
  1. **On real jobs our optimizer clearly wins on material.** The naive person
     needs 1 extra sheet on the kitchen at best, and 5 extra if they only
     chase repeats. On kitchen-cabinets it is 1–3 extra.
  2. **On small or uniform jobs the naive person ties on sheets and wins on
     settings** (bold rows: 4 of 14). There our solver adds settings that buy
     nothing. That is a cheap, real improvement we are missing today.
  3. **The "+1 sheet" choice is real on some jobs:** bookshelf 15 → 8,
     kitchen-cabinets 20 → 15, cutlistevo 29 → 24 settings. But not on the
     kitchen, where the extra sheet buys nothing (16 → 17).
  4. Pure repeat-chasing costs a lot of material (kitchen 89% → 67%). It is
     a poor default but a useful "easiest" end point.
- **Decision:** Persevere. Add the human strip packer as an **extra candidate
  generator** next to PackingSolver in the workshop strategy, and rank all
  candidates by (unplaced, sheets, settings, cuts). That gives the bold-row
  gains for free and also supplies the "+1 sheet" candidates that E4 needs.
  Use the human baseline as a standing benchmark: our plan should never be
  worse than it on both sheets and settings.

### 2026-11-29 — P-09 Replace time estimates with repeat-stop counts

- **Question:** Can we remove the detailed tool/time model and report a manual
  work metric that matches the user's repeat-stop assumption?
- **Prototype:** Replaced the time scheduler and generic tool profiles with a
  slice-based distinct-setting count and saw-pass count. Parallel cuts are
  counted as slices; equal slice widths share a setting job-wide, rounded to
  0.5 mm. Only an end slice can fall away without a setting. The workshop
  strategy now ranks by unplaced parts, primary objective, sheets, job-wide
  settings, then cuts. The CLI and PDF report job-wide and per-sheet settings
  plus cuts.
- **Compatibility:** Existing `[options.work]` blocks are accepted but ignored
  with a visible warning, so old project files still load.
- **Test:** Full pytest run: 408 passed and one unrelated NiceGUI async test
  failed once; rerunning that test alone passed. The focused metric, units,
  renderer, benchmark, GUI and validation tests passed with the real solver.
- **Result:** Five repeats of all 17 benchmark projects had no change in sheets
  or yield. Saw-pass counts varied in 2 projects (`kitchen-cabinets` 71–73;
  `with-oversize` 61–63). Job-wide settings varied in 1 project
  (`with-oversize` 22–24). All 17 runs solved successfully.
- **Insight:** The big material result is stable, but saw-pass and setting
  counts can move with solver choices. Treat small count differences
  cautiously. These repeats test solver variation, not whether the metric
  predicts real workshop effort. The implemented end-slice rule is stricter
  than the early throwaway metric, so the exploratory counts in P-07 and P-08
  are not directly comparable; for example, the current kitchen baseline is
  18 settings and 140 passes, not the earlier prototype's 16 and 132.
- **Decision:** Persevere with this simpler manual metric. E0 is complete; E8
  is implemented. Next, add the proven human strip packer as another candidate
  generator, then measure whether it reliably reduces settings at equal or
  one-extra sheet count. Defer three presets or a slider until such candidates
  produce a meaningful trade-off.

- **Verification:** Final full test suite: 412 passed. The first run had one
  intermittent NiceGUI async failure; its isolated rerun and the full rerun
  both passed.

### 2026-11-29 — P-10 Compare repeat-first strip candidates

- **Question:** Can a simple human-style strip generator find easier layouts
  without replacing the material optimizer?
- **Prototype:** Added an opt-in candidate generator to `WorkshopStrategy`.
  It groups same-width pieces into lengthwise strips, tries frequent/narrow/
  wide target widths and row orders. PackingSolver remains the primary
  generator. The prototype only runs on three-stage jobs with one fresh stock
  size per material.
- **Safety:** Tail-filling smaller parts was removed: it adds nested cuts and
  complicates the stage guarantee. The remaining layouts consist only of
  equal-width rows; cut the sheet into rows first, then crosscut within each
  row, so every candidate has a two-stage cut sequence. This structural check
  replaces the recovered-cut-tree depth proxy, which can report extra stages
  for a placement that has a simpler valid cut order. Geometry, inventory,
  grain and guillotine validity are still checked by the existing validator.
- **Test:** Compared against the best of the solver's normal first-cut and
  stage variants on 14 compatible benchmarks. Cost-objective, mixed-grain and
  offcut-reuse projects were out of scope. Candidates were measured as sheets /
  yield / job-wide settings / saw passes. Also compared the best complete strip
  candidate at the same sheet count and within one extra sheet.
- **Result:**

  | Project | Solver baseline | Strip, same sheets | Strip, up to +1 sheet |
  |---|---|---|---|
  | kitchen | 16 / 89% / 15 / 132 | — | 17 / 83% / 16 / 133 |
  | multi-stock | 6 / 70% / 9 / 36 | **6 / 70% / 5 / 36** | 7 / 60% / 4 / 37 |
  | workshop | 2 / 39% / 6 / 19 | **2 / 39% / 3 / 18** | same |
  | imperial | 3 / 84% / 8 / 31 | — | 4 / 63% / 6 / 18 |

- **Insight:** The generator wins at the same sheet count on two small,
  compatible benchmarks: `multi-stock` saves four settings and `workshop`
  saves three settings and one pass. The kitchen, our main target, now has a
  valid two-stage candidate at +1 sheet, but it is worse on both settings and
  passes (16 / 133 versus 15 / 132) while dropping yield from 89% to 83%.
  Allowing an extra sheet therefore does not help the kitchen in this
  prototype. Some other +1-sheet candidates reduce settings, but the yield
  loss is substantial and gains are not consistent across projects.
- **Decision:** Keep the generator inside the existing opt-in mode, but do not
  add a slider or presets. The prototype shows limited useful alternatives,
  not a kitchen improvement. Continue E3 with the pre-joined-strip experiment
  that uses PackingSolver to place the grouped strips; stop if that still
  cannot reduce kitchen settings without unacceptable sheet/yield loss.

### 2026-11-29 — P-11 Pre-joined drawer-strip experiment

- **Question:** Can joining repeated drawer parts before PackingSolver cuts
  setup settings without reducing sheet utilization?
- **Prototype:** The drawer assemblies in `kitchen.toml` are commented out, so
  they were activated in memory for this experiment only; the project file was
  not changed. The resulting 312-part, three-material plan was packed normally,
  then with equal-size parts combined into virtual strips of 2–5 pieces.
  Virtual placements were expanded back into the original parts with kerf gaps
  and checked by the normal validator. Oversized groups that could not fit any
  stock orientation were left unjoined.
- **Test:** Compared with the current `prefer_fewer_cuts` baseline, using the
  same sheet/yield/settings/pass metrics. Tested all repeated groups together,
  then the two largest drawer groups individually. The best targeted grouping
  (48 plywood-15mm 200 × 500 drawer sides, joined in threes) was paired against
  the baseline in three runs.
- **Result:** Median baseline was 31 sheets / 87% yield / 31 settings / 359
  passes. The targeted group-of-three result was 31 / 87% / 28 / 361 in all
  three runs: 9.7% fewer settings, but two more passes. Baseline settings
  varied 31–33 across those runs; the joined result stayed at 28.

  Joining all eligible size groups was worse: groups of two used 32 sheets /
  84% yield / 32 settings; groups of three used 36 sheets / 75% yield / 26
  settings; groups of four used 31 sheets / 87% yield / 32 settings. Grouping
  only the 200 × 600 drawer fronts/backs did not improve settings at any tested
  size. The group-of-three all-parts result reduced settings by more than 15%,
  but needed five extra sheets and was therefore outside the agreed trade-off.
- **Insight:** Pre-joining can change the layout and gives a small repeat-setting
  gain for one drawer group, but the result is below the 15% success bar at
  equal or +1 sheet and adds saw passes. Broad grouping trades too much
  material for fewer settings.
- **Decision:** Do not add a pre-joined-strip generator to the product. E5 did
  not clear its success bar. Stop adding layout-search complexity for now and
  prioritize presenting repeated settings clearly in the cut plan (E6).

### 2026-11-29 — P-12 Repeat-stop batch index prototype

- **Question:** Can a sheet-by-sheet plan also show which repeat-stop
  dimensions recur across sheets, without making the cut plan hard to follow?
- **Prototype:** Added a printable reference page after the PDF summary. It
  groups inferred dimensions by cut direction and lists the sheet diagrams
  where each occurs. The page explicitly says it is an index, not a cut
  sequence; the sheet drawings remain the source for locating parts.
- **Metric correction:** The batch index distinguishes length-axis and
  width-axis settings. The manual metric now does too, because the same
  numeric dimension in perpendicular directions is not necessarily the same
  guide/stop setup. This changes setting counts from P-01 through P-11; those
  historical comparisons used the former direction-agnostic metric and need
  to be recomputed before using their setting-count differences as evidence.
- **Result:** Code and rendering tests cover grouping, direction labels and
  sheet references. No workshop trial has been done, so whether this is easy
  to follow or reduces re-measuring remains unknown.
- **Next:** Print the new page with a real multi-sheet job and check whether
  the sheet references are enough to track parts. If not, add part labels or
  cut-order guidance only after identifying the specific confusion.

### 2026-11-29 — P-13 Recompare original and current with direction-aware settings

- **Question:** Do the prior original-vs-current results still hold when a
  setting includes both its dimension and cut direction?
- **Test:** Extracted original commit `eb1f4b3`, used its 14 benchmark inputs
  and the same PackingSolver binary for both versions, and ran three
  independent solves per project. The original used its direct solver; current
  used `prefer_fewer_cuts = true`. Reconstructed cut trees and applied the
  current direction-aware metric to both layouts. Every run placed all parts.
- **Result:** Median sheets / yield / direction-specific settings / saw passes:

  | Project | Original | Current opt-in |
  |---|---|---|
  | bookshelf-simple | 4 / 65.4% / 15 / 57 | 3 / 87.2% / 18 / 60 |
  | cost-weighted | 3 / 64.7% / 10 / 123 | 3 / 64.7% / 10 / 123 |
  | cutlistevo-comparison | 4 / 94.1% / 47 / 210 | 4 / 94.1% / 47 / 219 |
  | edge-banding | 4 / 80.3% / 14 / 58 | 4 / 80.3% / 14 / 58 |
  | grain-locked | 4 / 74.1% / 17 / 67 | 4 / 74.1% / 14 / 65 |
  | huge-job | 96 / 94.6% / 39 / 2656 | 95 / 95.6% / 24 / 2637 |
  | imperial | 3 / 84.0% / 11 / 31 | 3 / 84.0% / 11 / 31 |
  | kitchen | 16 / 88.6% / 23 / 238 | 16 / 88.6% / 18 / 231 |
  | kitchen-cabinets | 6 / 74.3% / 30 / 121 | 6 / 74.3% / 28 / 122 |
  | many-strips | 3 / 67.2% / 4 / 400 | 3 / 67.2% / 4 / 400 |
  | multi-stock | 6 / 69.9% / 13 / 62 | 6 / 69.9% / 5 / 60 |
  | offcut-reuse | 4 / 61.1% / 2 / 12 | 4 / 61.1% / 2 / 12 |
  | tight-kerf-fit | 1 / 99.2% / 2 / 6 | 1 / 99.2% / 2 / 6 |
  | with-oversize | 3 / 88.4% / 29 / 107 | 3 / 88.4% / 24 / 109 |

  On `kitchen`, the direction-aware setting count fell 23 → 18 (21.7%) at
  the same 16 sheets and 88.6% yield; passes fell 238 → 231. The old
  direction-agnostic comparison was 18 → 15, so its counts should not be
  mixed with these. On `kitchen-cabinets`, the median was 30 → 28 (6.7%);
  original runs varied 30–34 while the opt-in result was 28 in all three.

  Across all 14 projects, median sheets were unchanged in 12 and lower in 2;
  none used more sheets. Among the 12 with equal median sheet counts, settings
  were lower in 5, unchanged in 7, and higher in none. The median setting
  change in that equal-sheet group was zero.
- **Caveat:** These are solver/layout comparisons, not evidence that the metric
  predicts workshop effort. The cut-pass algorithm also differs from some
  earlier worklog experiments, so compare values only within this table.
- **Decision:** The kitchen result clears the 15% computational target, but
  gains are not universal and the overall same-sheet median is unchanged.
  Do not add more optimizer complexity yet; validate the PDF and setting
  metric in an actual workshop job first.

### 2026-11-29 — P-14 Compact part references in the setting index

- **Question:** Can the setting index help identify matching cabinet parts
  without making the printed plan unwieldy?
- **Prototype:** Replaced repeated part names in each setting row with the
  drawing's compact part label and cabinet-copy number. Added one part-key page
  before the batch pages so users can decode labels before reading the index.
- **Test:** Rendered the `kitchen-v2` benchmark plan and checked the PDF page
  count, placement totals, and renderer regression tests.
- **Result:** The plan is 14 pages (9 sheet diagrams, 1 summary, 1 part key,
  then 3 batch-index pages), down from 20 pages with full names repeated in the
  batch rows. All 117 parts were placed at 80.7% yield. The generated plan run
  reported 54 settings and 146 passes; across four solves the counts ranged from
  46–56 settings and 142–146 passes, with sheet count and yield unchanged.
- **Insight:** Compact references make the index shorter while preserving
  part names in a separate key and cabinet-copy identifiers in the rows. The
  variation in settings and pass counts reinforces that individual solver
  runs vary; it is not evidence of an optimizer improvement. Workshop usability
  is still untested.
- **Decision:** Keep the compact index, and test it during real cutting before
  adding cut-order or additional guidance.

## Proposed experiments (backlog)

They are ordered from cheapest and most informative first. Each states the
question, the smallest prototype that answers it, and the result that
would kill it. Manual effort is represented by **job-wide repeat-stop settings
and saw passes**; the central challenge is generating useful alternatives.

### E0 — Noise floor — complete in P-09

- **Result:** Five repeats across 17 projects found stable sheets and yield;
  saw-pass counts varied in 2 projects and job-wide settings in 1. See P-09.
- **Next:** Re-run this check when candidate generation changes.

### E1 — Setup tally during real cutting (no extra effort, physical) — replaces the time study

- **Status:** The original stopwatch time study was **dropped in P-06** as too
  much work and too detailed.
- **Question:** Does the setup count match how often you actually re-measure?
- **Prototype:** On the next real cutting session, make a tally mark on the
  printed plan each time you re-measure or move a guide. No timing.
- **Success:** The tally is close to the predicted setup count (per sheet or
  job-wide, which also answers H9).

### E2 — Paper ranking test (1 h, human)

- **Question:** Does the metric's ranking match an experienced person's sense
  of what is "easier to cut"?
- **Prototype:** Print 4–6 layouts of the same job, all with the same sheet
  count. The user ranks them blind, and we compare that with the metric
  ranking.
- **Success:** Mostly the same order, especially for the easiest and hardest.
  Disagreements show which factor is missing.
- **Note:** This is cheap. Show setup and cut counts only after the user has
  ranked the layouts.

### E3 — Setup-aware candidate generators (1–2 days, computational)

- **Status after P-11:** The repeat-first generator found same-sheet wins on
  `multi-stock` and `workshop`, but not `kitchen`. Pre-joined drawer strips
  produced a 9.7% median setting reduction on one part group, with two extra
  passes, below the 15% success bar. Do not pursue further layout generators
  unless a new hypothesis has stronger evidence.
- **Candidates, cheapest first:**
  1. **Identical sheets:** prefer layouts where several sheets share one
     pattern, so every setting repeats across sheets.
  2. **Smarter shelf:** try several strip-height assignments. Only add
     tail-filling if its extra cut stage can be guaranteed and the benchmark
     shows a worthwhile material/work trade-off.
- **Success:** At least 15% fewer job-wide settings on `kitchen` or
  `kitchen-cabinets` at the best sheet count or one more sheet.
- **Kill:** If no generator beats the solver by more than the E0 noise
  floor and reaches the 15% success bar, stop working on layouts and present
  the plan better instead (E6).

### E4 — Material versus work options (2–3 days, after E3)

- **Question:** How much less work do we get by giving up some yield within the
  same sheet count, or by adding one sheet? (Tests H5.)
- **Prototype:** Find the trade-off curve from the E3 candidates and show three
  choices: least material, balanced, and easiest to cut. Each shows sheets,
  yield and setups.
- **Success:** The easiest choice has at least 15% fewer setups at the same
  sheet count on a real job, and the user would actually choose it.
- **User requirement (P-06):** The user chooses between *maximum efficiency*
  (fewest setups), *balanced* and *maximum utilization*, or sets a sliding
  factor between the two ends.
- **Proposed design:** One slider with three named stops; the presets are just
  slider positions. The slider sets a **material tolerance** rather than an
  abstract weight. Among layouts within that tolerance of the best yield,
  choose the one with the fewest setups, then the fewest cuts. A tolerance is
  easier to explain ("up to 3% more waste for fewer setups") than a weighted
  sum of setups and area, and it can be checked on the printed plan.
  - *Maximum utilization:* tolerance 0. Current behaviour.
  - *Balanced:* a small tolerance (for example 2–3% yield), same sheet count.
  - *Maximum efficiency:* fewest settings, allowing **at most one extra
    sheet** (decided in P-07).
- **Prototype:** A clickable mock-up in the Streamlit GUI first. Show the
  options side by side with sheets, yield, settings and cuts, using
  pre-computed E3 candidates, before building any search.
- **Caveat (confirmed in P-07):** The slider is only useful if moving it
  changes the layout. Start with three fixed choices; add a slider only if
  E3 produces a real range of layouts between them.

### E5 — Pre-joined strips (1–2 days, kitchen with drawers) — tested in P-11

- **Question:** If identical parts are joined into strips *before* packing,
  does PackingSolver keep its yield while settings drop? (Tests H6 and is the
  first E3 generator.)
- **Result:** Tested in memory on a 312-part kitchen plan with drawers enabled;
  no project file was changed. Best targeted grouping (48 200 × 500 plywood
  sides, three per strip) kept 31 sheets and 87% yield, reducing median
  settings 31 → 28 (9.7%) while passes increased 359 → 361. Joining all
  repeated groups either added sheets or failed to improve settings. See P-11.
- **Success:** At the same sheet count or one more, clearly fewer job-wide
  settings than the solver alone, at least 15% fewer on the kitchen benchmark.
- **Decision:** Kill as a product generator; the measured reduction did not
  clear the agreed bar.

### E6 — Cut plan usability in the workshop (½ day, physical)

- **Status after P-12:** An additive PDF reference index is implemented. It
  groups inferred settings by cut direction and sheet reference; usability
  remains untested in the workshop.
- **Question:** Would a clearer plan save more re-measuring than a better
  layout? For example: cut settings grouped across sheets ("set guide to
  560 mm, rip sheets 1, 3 and 4"), a numbered cut order, and "set stop to X,
  cut N".
- **Prototype:** Mark up the PDF by hand with setup groups across sheets, use
  it in the workshop, and compare with the current PDF.
- **Success:** Fewer measuring mistakes and less re-measuring are noticeable.
  If the gain is large, it may matter more than E3 and E4. It also tests H9.

### E7 — Decide on tool profiles — decided in P-06

- **Decision:** Remove the generic tool profiles (table saw) and the time
  model. Keep two modes: manual (counting setups and cuts) and CNC (its own
  objective, later).

### E8 — Replace the time estimate with setup counts (½ day, code)

- **Status:** Initial metric complete in P-09; direction-specific setting
  counts added in P-12. Historical benchmark comparisons have not yet been
  recomputed with the refined metric.
- **Question:** Can the time estimate be replaced by setup counts everywhere
  without losing anything the user cares about?
- **Prototype:** Count job-wide settings by cut direction with the slice rule
  from P-07 (rounded to 0.5 mm) from the cut tree. Rank workshop candidates by
  (unplaced, sheets, settings, passes). Show "N settings, M cuts" in the CLI
  and PDF instead of minutes. Remove `CuttingToolModel`, the scheduler and the
  timing settings, while keeping old project files loadable.
- **Success:** Less code, the same or better picks on the benchmarks, and
  numbers the user can check by hand on the printed plan.

## Suggested sequence

1. Keep the bounded human strip packer opt-in for its small same-sheet wins;
   do not add more layout generators until a stronger hypothesis appears.
2. E6 (settings grouped across sheets on the printed plan), which the
   repeat-stop assumption needs anyway.
3. E2 and E1 alongside the next real cutting session.
4. E4 as three fixed choices once a generator gives layouts that actually
   differ. Add a slider only if there is a real range between them.

## P-15 — Settings search and leftover consolidation (2026-12-06), pass 1

- **Feedback:** Equal yield hides whether a plan needs two or three main cut
  stages, and whether its leftovers are one useful rectangle or several
  fragments. Reusable-offcut bounds are difficult to choose. The user requested
  an optimization round with an independent-model review of kitchen-v2 and
  another project chosen by the reviewer, with each pass recorded here.
- **Baseline:** Used a session snapshot of the user's current kitchen-v2
  (102 parts, all assemblies included). Both stage settings place everything on
  10 sheets, cost 17,238, with 74.6945% usable-area yield. One measured 2-stage
  run had 50 settings, 133 cuts and 41 leftovers; a 3-stage run had 55 settings,
  131 cuts and 39 leftovers. Layouts vary between solver invocations; these are
  observations, not stable guarantees.
- **Tried:** A bounded comparison of stage limits 2/3 and allowed first-cut
  directions, retaining the chosen material objective, grain, clearance,
  inventory, and prototype behavior. The draft initially ranks fewer main
  stages before settings/cuts at equal material use. Selected settings are
  applied to the GUI and auto-saved, with a candidate comparison table.
- **Root-cause correction:** `first_cut = "any"` previously omitted the engine
  flag, inheriting PackingSolver's vertical default. Both full and prototype
  solves now explicitly pass `any`, enabling either orientation.
- **Leftovers:** Added conservative gap compaction within independent rows or
  columns. It keeps stock, part identities, orientation and sheet order fixed,
  checks the requested staged non-exact decomposition, and accepts no increase
  in job-wide settings or saw passes. Squared leftover area breaks otherwise
  equal ties; it does not redefine yield or assume every piece is reusable.
- **Screenshot experiment:** Reconstructed six 800×560 sides, two narrow
  vertical strips and three 764×80 bottom strips. Grouping the bottom strips
  changes x positions from 0/803/1606 to 0/767/1534. Leftover rectangles drop
  from 5 to 3 and cuts from 15 to 13, with 6 settings and identical yield.
  The change is rejected when a fixed vertical-first 2-stage constraint would
  be violated. Two-stage NonExact mode permits final isolated-part trimming;
  it is not a promise of exactly two directions for every physical cut.
- **UI draft:** Yield remains part area / usable area after trim, with explicit
  help. Largest leftover and leftover count are separate figures excluding
  blade/spacing-width slivers. Existing reusable-scrap filters are retained
  under optional accounting rather than treated as packing controls.
- **Measured draft search:** Across all 18 benchmark projects, selected layouts
  passed the staged check. Kitchen-v2 selected 2 stages, 49 settings, 131 cuts
  and 39 leftovers at unchanged material use. However, a 3-stage candidate in
  the same search had 44 settings, 128 cuts and 36 leftovers. This exposes a
  real trade-off: stage-first ranking can choose more work despite being called
  “simplest.” That ranking remains under review, not a claimed improvement.
  Kitchen-cabinets selected 2 stages, 27 settings, 72 cuts and 22 leftovers on
  6 sheets (74.3343% yield). Workshop and multi-stock results are available for
  the reviewer's second-project choice.
- **Validation so far:** 165 targeted fast tests passed before the focused new
  tests; 55 GUI/refinement tests then passed. New tests cover screenshot
  consolidation, a layout requiring 3 stages, fixed first-cut constraints, and
  saving selected 2-stage settings at equal yield. Independent review pending.

## P-16 — Independent review, pass 2

- **Feedback:** The independent rubber-duck reviewer inspected kitchen-v2 and
  chose kitchen-cabinets as the second project, including their rendered plans.
  It was not satisfied: the stage-first draft repeatedly chose 46–49 settings
  and 131–132 cuts instead of a 3-stage candidate with 44 settings, 128 cuts and
  36 leftovers at identical material use. It requested effort-first ranking,
  explicit application instead of silent saving, substantial rather than raw
  leftover counts, a baseline fallback, composed compaction, and five repeats.
- **Tried:** Material criteria remain first, then job-wide settings, cuts,
  squared-leftover concentration, and finally main stage count. Consumed usable
  sheet area precedes effort to retain yield when sheet sizes differ. At equal
  material use, settings and cuts cannot increase relative to the verified
  first baseline. Recommendations show their own solution/options; only
  **Apply these settings** changes the saved project. All rejected staging
  checks keep the baseline with a warning and disable Apply.
- **Reporting:** Substantial leftovers use a 100 mm minimum short side when
  accounting's minimum is zero, otherwise its explicit positive minimum. The
  threshold is visible; no claim is made that these pieces fit another job.
  Parts, substantial rectangles, narrow rectangles and estimated cutting
  gaps/slivers reconcile to usable sheet area, excluding edge trim. Optional
  offcut-cost accounting remains separate from geometry optimization.
- **Same-solution compaction:** Compared each raw solution with single-axis and
  composed x/y/x or y/x/y passes. Kitchen-v2's measured 2- and 3-stage raw
  layouts did not improve. Kitchen-cabinets 2-stage cuts/leftovers improved
  86/36 → 84/34 with 35 settings; 3-stage improved 79/29 → 78/28 with 29
  settings. Composing passes added no gain in either case. These are genuine
  same-solution changes, unlike comparisons affected by solver noise or the
  corrected `any` flag. Ragged tails need rearrangement, not just gap closure.
- **Repeated results:** With two trials per combination, kitchen-v2 attained
  44/128/36 in only 2/5 comparisons. The other three selected 47/131/39;
  median/worst settings were 47/47, cuts 131/131, leftovers 39/39. Every run
  retained 10 sheets, 102 parts, cost 17,238 and 74.6945% yield and did not
  increase baseline effort. Kitchen-cabinets attained 27/72/22 in 5/5 runs,
  retaining 6 sheets and 74.3343% yield. Median search times were 1.76 s and
  7.02 s respectively (shared-machine load, not guaranteed timings).
- **Decision:** Not yet satisfactory: best-of-two did not reliably recover the
  known kitchen-v2 candidate. Also found redundant nested settings comparisons
  when the existing fewer-cuts preference was enabled. Next pass increases the
  bounded samples while removing those duplicates, preserving repeat-first
  candidates and prototype behavior. Cross-sheet redistribution is deferred:
  no demonstrated improvement yet justifies its extra identity, inventory and
  cut-stage complexity.

## P-17 — Bounded stability and final review, pass 3

- **Feedback carried forward:** Recover the known kitchen-v2 44-setting,
  128-cut, 36-leftover candidate in five comparisons, without degrading the
  baseline; keep kitchen-cabinets at 27 settings or fewer.
- **Tried:** Four samples per stage/direction instead of two. Avoid nested
  Workshop settings sweeps when an outer search already compares those
  combinations; retain repeat-first candidates when enabled, and continue
  excluding them for prototypes. Normal Optimize keeps its previous Workshop
  behavior. There are at most 24 outer trials, not an unbounded search, and no
  claim that the engine's unused seed makes results deterministic.
- **Measured:** Kitchen-v2 selected 3 stages / any in 5/5 comparisons, with
  median/worst 44/44 settings, 128/128 cuts and 36/36 raw leftover rectangles.
  All 102 parts fit on 10 sheets, costing 17,238 at 74.6945% yield. Depending
  on the equally scored layout, 13–14 rectangles met the default 100 mm
  substantial threshold. Kitchen-cabinets selected 2 stages / any in 5/5:
  27/27 settings, 72/72 cuts and 22/22 raw rectangles, 56 parts on 6 sheets at
  74.3343% yield. Every selected layout passed staged checks; area balances
  reconciled, and baseline effort did not increase.
- **Runtime:** Median/worst comparisons took 3.07/3.13 s for kitchen-v2 and
  11.86/12.32 s for kitchen-cabinets on this machine. Removing duplicate
  comparisons bounds call counts; it does not justify a speed claim against
  pass 2, whose measured times were lower. The GUI explicitly warns that this
  action can take longer than Optimize.
- **Focused validation:** 62 GUI/refinement tests passed. Added cases for
  explicit Apply saving, objective preservation, baseline effort protection,
  rejected-stage fallback, substantial-size thresholds and bounded Workshop
  calls retaining repeat-first packing. A composed-pass case aligns offset
  rows before closing their vertical gap; it improves a geometry that a
  single-axis pass cannot fully consolidate.
- **Limits:** Four samples are not a guarantee against future solver noise.
  Same-solution compaction gains remain modest; larger yield improvements need
  genuinely different layouts or inventory, not renamed “utilization.”
  Composed passes did not add measured gains here, and cross-sheet moves remain
  deferred.
- **Independent acceptance:** The original synchronous reviewer could not
  receive follow-up messages, so a narrow independent final review checked the
  corrected ranking and updated results. It inspected final PNGs from both
  projects and the trial/repeat evidence, then separately read the ranking,
  Apply/fallback, wrapper and focused-test source. Verdict: **satisfied; no
  blockers**. It noted that the effort guard requires a verified baseline; if
  the first sample cannot be stage-verified, it cannot provide that baseline.
  It did not run additional searches or tests itself; the results above are
  our measured evidence, not independently reproduced measurements.
- **Final validation:** All **408 tests** passed, including slow tests, in
  46.42 s. All **18 normal benchmark projects** passed without regressions.
  Ruff lint and formatting, modified-source Pyright, and diff whitespace
  checks passed. No project rewrite or commit was made for this round.

## P-18 — Stage-first ranking correction, pass 4

- **Feedback:** Pass 3 contradicted the user's stated rule: at equal yield,
  prefer 2 main stages over 3 because they are simpler to cut. Pass 2's
  reviewer had requested effort-first ranking, so kitchen-v2 selected 3 stages
  (44 settings / 128 cuts) despite identical material use.
- **Tried:** The ranking is now material criteria (unplaced, purchased extra
  stock, cost/sheets objective, sheets used, consumed sheet area), then **main
  stage count**, then job-wide settings, cuts and leftover concentration. The
  baseline effort guard applies only between candidates with the same material
  use and the same stage count, so it cannot veto a 2-stage plan because a
  3-stage baseline needs fewer settings. GUI help and `docs/gui.md` describe
  the order. Added a test where a 2-stage plan with more effort beats a
  3-stage plan at equal yield.
- **Measured (5 runs each):** Kitchen-v2 selected 2 stages in 5/5 runs (4×
  any, 1× vertical): 10 sheets, 102 parts, cost 17,238, unchanged yield;
  settings 42–46 (median 46), cuts 129–134 (median 132), leftovers 37–42.
  Compared with pass 3's 3-stage 44/128/36, the simpler-staged plan costs a
  few more cuts in most runs, a trade-off the user explicitly chose. Kitchen-
  cabinets remained 2 stages / any, 27 settings, 72 cuts, 22 leftovers, 6
  sheets in 5/5 runs. About 3 s and 12 s per comparison respectively.
- **Independent review:** Verdict **satisfied; no blockers**. It confirmed the
  ranking matches the requirement, the guard indexes (`key[:6]`, settings/cuts
  at 6/7) are correct, and kitchen-v2's effort variance across runs is
  acceptable for a bounded stochastic search. Non-blocking suggestion: a test
  that the effort guard still rejects extra cuts when both plans need 3 stages.

## P-19 — Practical effort and a readable batching reference, pass 5

- **Feedback:** The user clarified that two stages being simpler was a
  hypothesis, not a chosen trade-off. P-18 incorrectly treated it as a firm
  requirement. For a track saw, parallel guides and a square with repeat stop,
  repeated dimensions and fewer re-measurements are a better starting point
  than the stage-limit label. The user requested another design/optimization
  round and a separate reviewer covering optimization, workshop usability,
  accuracy and other relevant perspectives.
- **Tried:** Material criteria stay first, then estimated job-wide settings,
  cuts, concentrated leftovers, and finally stages. The initial conservative
  guard still forbids increasing either settings or cuts at equal material
  use, now relative to the best verified current-setting sample out of four,
  rather than the first sample. If no current-setting sample can be staged-
  verified, keep the current plan with a warning and disable Apply, even when
  other stage settings can be verified. Invalid geometry/accounting candidates
  are logged and rejected before ranking.
- **Precision:** The estimator previously rounded distinct dimensions to
  0.5 mm, allowing e.g. 400 and 400.2 to share a reported setting. Only
  floating-point noise is now rounded away. PDF reference dimensions retain
  fractional values. These are still inferred settings, not verified actual
  adjustments or a safe executable cutting sequence.
- **Presentation:** Added estimated settings and a repeat-stop reference to
  the GUI, reusing PDF sheet/part-copy references. Both surfaces explicitly
  require preparing prerequisite blanks before batching; a referenced part
  may be inside an intermediate blank. The comparison identifies the
  recommendation and current-setting baseline and shows measured differences.
- **Measured:** Five searches each, using snapshots of the current kitchen-v2,
  kitchen-cabinets and multi-stock. Kitchen-v2 kept 102 parts / 10 sheets /
  cost 17,238 / 74.6945% yield and selected 3 stages, 44 settings, 128 cuts,
  36 raw leftovers in 5/5. Applying P-18's stage-first ranking to the *same
  candidate pool* chose 2 stages with 42–46 settings and 129–134 cuts.
  Kitchen-cabinets kept 56 parts / 6 sheets / 74.3343% yield: three searches
  selected 3 stages / 28 settings / 71 cuts, two selected 2 / 27 / 72.
  Multi-stock kept 30 parts / 6 sheets / 69.8737% yield and selected 2 stages /
  horizontal / 10 settings / 36 cuts in 5/5, against the current-setting
  baseline's 12 settings / 37 cuts. Median search times were 3.42 s,
  12.39 s and 1.32 s respectively on this machine.
- **Open trade-off:** The conservative guard excludes a kitchen-v2 42-setting /
  129-cut candidate in favor of 44 / 128, and sometimes excludes kitchen-
  cabinets 27 / 72 in favor of 28 / 71. This may be too conservative for
  repeat-stop work; the independent review must consider these actual
  alternatives rather than endorse stage labels or a metric blindly.
- **Verification so far:** 89 focused fast GUI/metrics/report/geometry tests
  passed; lint, formatting, modified-source type checks and whitespace checks
  passed. All measured layouts passed geometry/inventory/accounting and stage
  checks; input project hashes were unchanged. PDF, CSV, all rendered pages,
  exact placement snapshots and per-trial metrics are retained in session
  evidence. No geometry improvement is attributed to this ranking-only pass.

## P-20 — Explicit setup/cut trade-offs, pass 6

- **Independent feedback on P-19:** **Not satisfied.** The reviewer inspected
  kitchen-v2 and chose kitchen-cabinets as its second woodworking project,
  also checking multi-stock. It found no material/correctness blocker, but
  rejected the guard that vetoed one extra cut for fewer measured dimensions.
  Comparing the selected layout only with its equal baseline obscured the
  real alternatives. It also requested clearer one-off versus repeated
  dimensions, readable narrow-part references, leftover figures in the
  comparison, and more samples. Its acceptance was not sought just by
  repeating the same scores.
- **Tried:** At the best material criteria, discard a candidate if another
  uses no more settings or cuts and is strictly better on at least one.
  Choose the fewest estimated settings on that Pareto front, then cuts,
  concentrated leftovers and stages. This permits the observed +1-cut /
  fewer-settings trade-off without invented time weights. A baseline cannot
  dominate the default at equal material, but neither individual effort count
  is guaranteed not to increase.
- **Choice, not a hidden trade-off:** The results now offer actual sampled
  fewest-settings, fewest-cuts and current-setting baseline cutlists, merging
  identical choices. All offered choices have the same best material use; a
  materially worse baseline is not offered as an equal-material alternative.
  Selecting a cutlist updates the drawing, dimension/reference tables and all
  exports together. Applying it is still an explicit action to save its stage
  limit/direction; changing selections resets the Apply state.
- **Metric judgment:** Did *not* adopt the reviewer's suggestion to minimize
  the count of reused settings alone. That would reward replacing repetitions
  with many unique measurements. One-off intermediate blanks still need
  measuring. Instead, the reference index now includes inferred slice-cut
  uses and distinguishes repeated from one-off dimensions while retaining all
  measured dimensions in the effort metric. This is still not an executable
  cut order or a verified count of tool adjustments.
- **Readability:** The PDF now includes readable small-part dimension pages
  for parts narrower than 100 mm, preserving sheet, copy, quantity and rotated
  horizontal/vertical dimensions. This avoids crowding narrow strips with
  additional leaders. The comparison also shows largest substantial leftover
  dimensions as well as the substantial count; geometry and reuse remain
  descriptive rather than a promise of future usefulness.
- **Search/validation:** Increased the bounded comparison to eight samples
  per stage/direction (at most 48), keeping nested settings sweeps disabled.
  Added tests for non-dominated trade-offs, rejecting dominated choices,
  material-preserving alternatives, best verified current samples, selecting
  the actual displayed cutlist without saving, applying only that selection,
  slice-use estimates and readable rotated fractional small-part dimensions.
  All 92 focused fast tests passed. Fresh five-repeat measurements and
  independent re-review follow below.
- **Five-repeat results:** Kitchen-v2 found 2 stages / 42 settings / 129 cuts
  in 3/5 searches and 3 stages / 44 / 128 in 2/5. Settings best/median/worst
  were 42/42/44; cuts best/median/worst 128/129/129. All retained 102 parts,
  10 sheets, cost 17,238 and 74.6945% yield. When 42 / 129 was found, the
  44 / 128 option remained available, with the same largest substantial
  leftover (2480 x 670 mm). The fewer-settings option had 16 substantial
  leftovers versus 13-14, so this is not a universal leftover improvement.
  Its 42 measured dimensions comprise 18 repeated and 24 one-off inferred
  slice dimensions.
- **Second and third projects:** Kitchen-cabinets selected 2 / 27 / 72 in
  5/5, with 3 / 28 / 71 available in all five, both having eight substantial
  leftovers and a largest 2420 x 600 mm rectangle. It retained 56 parts /
  6 sheets / 74.3343% yield; its dimensions comprise 12 repeated and 15
  one-off. Multi-stock selected 2 / horizontal / 10 / 36 in 5/5 versus the
  baseline's 12 / 37, retaining 30 parts / 6 sheets / 69.8737% yield,
  with six repeated and four one-off dimensions.
- **Limits/runtime:** Eight samples still did not find the best-seen
  kitchen-v2 option in every search. Search median/worst times were 7.08/7.61 s,
  26.80/30.48 s and 3.24/3.80 s on this shared machine, including periods of
  concurrent validation. This is a larger bounded search, not a speed gain
  or a proof of optimality. The exported examples are the best sampled
  defaults over the five repetitions, with their fewest-cuts alternatives
  exported from the *same* candidate cohort; the exported repetition is
  recorded in the evidence.
- **Validation:** All 422 tests passed, including slow report/GUI tests.
  All 18 normal benchmarks passed; lint, formatting, modified-source type
  checks and whitespace checks passed. Browser validation on a separate
  temporary project copy showed the 48-trial result, estimated settings and
  the repeat-stop table without exceptions. All measured candidates retained
  valid geometry/inventory/accounting and staged constraints. Original project
  hashes remained unchanged. No physical cutting trial was performed.

## P-21 — Distinguish inferred spans from actual cut sizes, pass 7

- **Independent re-review of P-20:** The same reviewer inspected the new
  selected and fewest-cuts exports, matching their summaries to the recorded
  exported repetition. Verdict: **satisfied with the optimization and actual
  alternatives, conditional on one reporting correction**. The readable
  small-part pages and copy references were usable. It accepted the bounded
  search variance and did not request more weights, knobs or layout generators.
- **Required correction:** B3 is a 764 x 80 mm stretcher in the CSV and
  dimension page, while the inferred slice index can show 83 mm. Cut-tree
  region spans can include kerf, gaps and intermediate blanks; they are not
  necessarily finished sizes or direct stop settings. Labelling them merely
  as batch dimensions could lead a novice to apply the wrong width.
- **Tried:** Explicitly label the reference as *inferred spans, not stop
  settings*. Show actual part cut sizes in native orientation alongside every
  sheet/copy reference, with the 83-span / 80-part / 3-kerf example stated on
  both GUI and PDF. Per-sheet and small-part tables continue to show drawn
  orientation. Do not blindly subtract kerf from all spans: multi-part blanks
  and other gaps make that transformation incorrect. The metric remains an
  inferred comparison estimate, not a verified adjustment count.
- **Other feedback:** Piece count alone cannot establish better leftovers.
  The 42 / 129 layout has more substantial pieces but can preserve more area
  than 44 / 128. Added substantial leftover area and optional effective-cost
  accounting to the comparison, with explicit warnings that accounting is not
  guaranteed savings or future reuse. Fixed singular slice-cut wording.
- **Printing/verification:** Native size annotations lengthen the reference,
  so long batches are split with repeated span labels and a smaller per-page
  line budget. A rendered-bound test verifies long references stay on the page
  without losing first/last sheet references. A small real geometry fixture
  reproduces an 83 mm inferred span while requiring the adjacent native size
  to remain 764 x 80 mm. The cutlist-selection test also checks the changed
  CSV coordinates, not merely the selection widget state.
- **Measured result:** This pass changes reporting, not packing or ranking.
  Reconstructed all nine captured default/fewest-cuts/baseline examples from
  the P-20 exact placements and original input snapshots, validated their
  instance accounting, inventory, geometry and staging, and re-exported them.
  Every CSV was byte-identical to P-20; settings/cuts and yield matched.
  P-20's five-repeat results therefore still apply. No new optimization gain
  is attributed to these clearer reports.
- **Final independent acceptance:** **Satisfied; no blockers.** The same
  reviewer inspected updated kitchen-v2 selected index pages 1, 2 and 4 of 7
  plus the small-part page. It confirmed 83 mm appears beside B3's actual
  764 x 80 mm size, native and rotated references agree, continuation spans
  remain identifiable, and the viewed pages do not clip. Its preceding
  multi-perspective review covered the selected/fewest-cuts cutlists for the
  kitchen projects and multi-stock; the final narrow check addressed the
  conditional reporting issue rather than claiming to inspect every page again.
- **Final validation:** All **424 tests** passed, including slow tests, in
  57.18 s. All **18 benchmarks** passed. Lint/format, modified-source Pyright
  and whitespace checks passed. Actual browser selection on a separate
  cabinets snapshot changed 27 settings / 72 cuts to 28 / 71 at unchanged
  yield without errors. The integrated browser did not emit a download event;
  generated CSVs and AppTest export-coordinate checks provide the export
  verification instead. Temporary test servers were stopped. Original
  projects were not rewritten, and no commit or push was made.

## P-22 — Three independent reviews of the fragmented drawer sheet

- **Reproduced:** The supplied image matches kitchen-v2's 15 mm sheet 8 in
  the captured three-stage repeatable-settings cohort: four 80 x 490 mm tray
  sides occupy separate pockets beneath 721 mm drawer panels. Part outlines
  were distinguished from inferred saw branches before judging cut counts.
- **Matrix:** Captured 28 actual layouts: kitchen-v2 and multi-stock, two/three
  stages, any/horizontal/vertical first cuts, repeatable settings on/off,
  kitchen sheets/cost objectives, and the simplest-settings comparison.
  Multi-stock was selected reproducibly with seed `20261206` from four existing
  benchmark projects; this is a random benchmark choice, not a generated
  random project. Unpriced multi-stock was not given invented cost data.
- **Evidence:** Original TOML snapshots, hashes, exact layouts and inferred
  branches, CSVs, PDFs, per-sheet PNGs and per-sheet metrics are retained in
  session evidence under `p22-baseline`. Every layout passed identity/inventory,
  bounds, clearance, grain and independent non-exact staging checks.
- **Three independent verdicts:** All **not satisfied**. Reviewers inspected
  19, 15 and 17 actual sheet images respectively, across both projects and
  settings. Consensus: scattered tray strips fragment the sheet, other drawer
  layouts also need consolidation, and job-wide versus per-stock sheet numbers
  are inconsistent between drawings and exports. Narrow labels need their
  readable reference tables. No new geometry defect was established.
- **Fourth-agent synthesis:** Prioritize the exact fragmented sheet, coherent
  results across the option matrix, and consistent physical-sheet references.
  Preserve strengths: material use, part accounting and visible bounded-search
  trade-offs. Keep inferred-metric and workshop-safety caveats; physical cutting
  trials and generated random fixtures are not acceptance requirements.

## P-23 — Same-sheet repeat-strip alternatives; an insufficient first fix

- **Tried:** Extend the existing strip generator to horizontal/vertical first
  directions and two-stage layouts, with grain-safe coordinate transposition.
  Reuse it to regroup the parts already assigned to each individual sheet,
  including sheets from material pools and existing offcuts. No part moves to
  another sheet, so prototype-front membership and inventory are preserved.
- **Acceptance guard:** Compare job-wide inferred dimensions, not just a
  sheet's isolated count. Reject more job settings or cuts, and validate all
  geometry, clearance, grain and staging before accepting a rearrangement.
- **Paired result:** On the exact captured two-stage vertical kitchen layout,
  settings dropped 53 to 37 and cuts 131 to 121, without changing 102 parts,
  10 sheets, cost 17,238 or 74.6945% yield. Other directions improved less.
- **Not enough:** The user's exact three-stage sheet 8 remained visually
  unchanged. Whole-sheet equal-width shelves could not fit those particular
  panel and tray dimensions better; closing projection-band gaps could not
  move the tray strips across former columns. This pass was not treated as
  successful just because another cohort's aggregate score improved.

## P-24 — Obstacle-aware grouping and consistent plan references

- **Used the synthesis:** Add compaction of equal-height/width aligned groups
  inside free intervals computed around stationary parts, including kerf and
  spacing. This allows the four tray sides to share a contiguous lower region
  without crossing adjacent normal drawer panels. Independent staging rejects
  regrouping that would require an extra subdivision beyond the chosen limit.
  Grain locks and exact part identities remain unchanged.
- **Exact image correction:** In the reproduced three-stage cohort, tray sides
  now group at x = 293, 376, 459 and 542 mm instead of x = 293, 586, 879 and
  1172 mm. The group requires a third main stage; it is not silently substituted
  into a two-stage-only plan. Isolated inferred settings can differ from their
  job-wide reuse, so an isolated sheet need not receive the same rearrangement.
- **Paired matrix:** All 28 captured layouts retain their material use, costs,
  part counts and yield; none increases job-wide settings or cuts. Kitchen
  two-stage-any repeatable: 45/128 settings/cuts to 42/124. Two-stage-vertical:
  53/131 to 37/121. The exact three-stage-any cohort: 45/134 to 43/130, with
  raw leftovers 42 to 38. The captured simplest cohort: 44/128 to 42/126.
  Multi-stock improves or retains its settings/cuts, including 12/37 to 9/36
  in a three-stage raw cohort. Already coherent 5/36 cohorts stay unchanged.
- **References:** PDF titles, GUI/repeat references, small-part pages and DXF
  filenames now use the job-wide physical-sheet number. CSV appends
  `plan_sheet` for the same reference, preserving the existing per-stock
  `sheet` column and earlier column positions for compatibility. The distinction
  is documented instead of silently changing the legacy CSV field.
- **Performance:** Track the job's setting-use counts incrementally and retain
  the selected sheet score, rather than rebuilding every other sheet's tree
  for each candidate. The bounded search still does not prove optimality.
- **Verification/re-review:** Focused obstacle, stage, grain, offcut, material
  pool and multi-stock reference tests were added. Fresh complete optimizer
  runs, final independent re-reviews and validation results follow below;
  acceptance is not claimed merely from the paired improvements.
- **Fresh matrix:** All 15 kitchen variants place 102 parts on 10 sheets,
  costing 17,238 at 74.6945% yield. Estimated settings range 37-54 and cuts
  121-131. The sampled simplest plan selects two stages / vertical, with
  37 settings, 121 cuts and 29 raw leftovers. All 13 multi-stock variants
  retain 30 parts / 6 sheets / 69.8737% yield; its sampled simplest plan
  selects two stages / any, with 5 settings and 36 cuts. Multi-stock is
  unpriced, so no cost improvement is claimed.
- **Fresh trade-offs, not universal improvement:** The no-increase guarantee
  above applies to refinement of each fixed input layout. Independent reviewer
  2 found three fresh-run trade-offs against the corresponding baseline:
  kitchen two-stage-any repeat-on has 45 to 46 settings but 128 to 127 cuts;
  three-stage-horizontal repeat-off has 48 to 50 settings but 132 to 131 cuts;
  three-stage-any cost has 46 to 43 settings but 128 to 129 cuts. Residual
  mixed bands in some repeat-off/cost plans remain practical compromises.
- **Runtime:** Captured fresh simplest searches took 71.20 s for kitchen-v2
  and 24.85 s for multi-stock. These are slower than earlier passes; neither
  improved layout scores nor bounded call counts justify a speed claim.
- **Validation before caching:** All 439 tests, including slow tests, passed
  in 567.13 s. All 18 benchmarks passed. Descriptive largest-offcut warnings
  were reported for with-oversize (-20.2%) and workshop (-40.0%); preserving
  yield and effort does not guarantee that every largest rectangle increases.

## P-25 — Bounded reuse of immutable cut trees

- **Performance evidence:** Profiling found repeated recovery of the same
  cut tree for validation, effort ranking and leftovers. Retain at most 128
  recovered trees. Keys include placement identities as well as immutable
  sheet values, preventing equal-looking independent plans from receiving
  another plan's part objects. No packing, staging or ranking rule changes.
- **Identity regression:** Added an equal-geometry/different-object case that
  requires recovered leaves to reference the current input placements.
  All 74 focused cut-tree, metric and regrouping tests passed.
- **Exact output check:** Replayed all 28 original P-22 layouts with caching;
  every resulting solution was exactly equal to its reviewed P-24 capture,
  with valid instance accounting and geometry. The batch took 16.24 s.
- **Measured overhead:** Alternating uncached/cached refinement of the same
  captured three-stage kitchen layout took 0.570/0.383 s and 0.621/0.431 s
  respectively (CPU: 0.486/0.320 s and 0.514/0.329 s). This demonstrates
  reduced recovery overhead, not faster physical cutting or guaranteed
  end-to-end search latency. A separate fresh kitchen comparison retained
  37 settings / 121 cuts but took 190.99 s under concurrent work; caching
  does not resolve the longer settings-comparison runtime.
- **Post-cache validation:** All 440 tests, including slow tests, passed in
  303.38 s. All 18 benchmarks passed; largest-offcut changes remain descriptive,
  including workshop's -40.0%. Lint, formatting, modified-source type checks
  and whitespace checks passed. Original kitchen-v2 and multi-stock input
  hashes remained unchanged.

## P-26 — Qualify printed metric proxies where they appear

- **Independent re-review:** Reviewers 1 and 2 were satisfied overall; reviewer
  3 accepted the optimization but retained one reporting blocker. They inspected
  16, 17 and 17 improved sheet images respectively, plus actual printed
  supplements. All three independently checked the 56 paired/fresh layout and
  CSV outputs. These checks do not certify a workshop sequence, grain/prototype
  behavior absent from these fixtures, or physical tool adjustments.
- **Fourth-agent synthesis:** Preserve the accepted geometry, consistent sheet
  references and readable narrow-part tables. The sole required correction is
  local qualification of PDF summary/footer counts: detached pages must not
  imply verified saw passes or actual tool settings. Fresh-run trade-offs and
  slower settings-comparison timings remain disclosed.
- **Tried:** Printed sheet footers now say *inferred cuts* and *inferred
  dimensions*. The summary labels distinct job-wide inferred dimensions as
  *not tool adjustments*, and inferred cuts as *not a verified cutting
  sequence*. Counts, geometry, ordering and the detailed inference warnings
  remain unchanged.
- **Focused final validation:** All 43 rendering/CSV/DXF tests passed in
  97.66 s after the wording correction. The existing printed-page test now
  requires the local proxy qualifications. Lint, formatting and renderer type
  checks passed.
- **Final exports:** Regenerated all 28 fresh-case PDFs from the captured
  P-24 solutions without re-solving. Every CSV remained byte-identical to its
  P-24 export; geometry and counts are unchanged. Representative summary and
  sheet proxy-label bounds were checked against page width. Final kitchen-v2
  and multi-stock simplest PDFs are surfaced with this conversation.
- **Final independent acceptance:** Reviewer 3 inspected nine supplied
  exact-source printed-page renders across kitchen-v2 three-stage/simplest and
  multi-stock, confirmed the local labels and retained small-part/reference
  warnings, and returned **satisfied; no remaining blockers**. Reviewers 1 and
  2's accepted physical layouts are unchanged. The fourth agent's final
  synthesis confirmed **all three genuinely satisfied**, with no blockers.
- **Decision and remaining limits:** Accept this bounded refinement. Prefer
  the demonstrated coherent simplest/repeat-on cutlists for workshop use,
  while retaining constrained alternatives. Fresh-run effort trade-offs,
  residual mixed bands and 71-191 s kitchen comparison latency are explicit,
  not hidden behind utilization. Inferred metrics are not physical cutting
  times, actual adjustment counts, an executable saw order or proof of global
  optimality. Original projects were preserved; no commit or push was made.

## P-27 — All-benchmark option matrix and feedback

- **Coverage:** Ran all 18 benchmark projects through two and three stages,
  any/horizontal/vertical first cuts and repeatable settings on/off: 216
  guillotine cases. Added 18 free-cut cases, ten priced guillotine cases and
  four prototype/fill variants, for 248 cases. Input hashes were checked
  before and after each project.
- **Checks:** Compared each fixed incoming layout with its consolidated
  result; checked instance and sheet membership, material and inventory,
  bounds, clearance, grain, independent stage support and prototype-only front
  sheets where requested. The first run exposed one failure: the 1,200-part
  free-cut job placed nothing with the automatic budget. A longer budget placed
  all parts. Separately, the mixed-size cost-objective project used two small
  sheets even when minimizing sheet count, despite one larger sheet fitting
  both parts.
- **Visual feedback:** Reviewed before/after sheet images across ordinary
  panels, strips, banding, grain-locked and imperial projects, plus examples
  of prototypes, reclaimed offcuts and the large job. A with-oversize sheet
  grouped three panels and reduced inferred cuts 16 to 14 and leftover
  rectangles 6 to 4, but its largest rectangle changed from 383.6 x 1200 to
  732.2 x 402.2 mm. Neither shape is universally preferable: the latter is
  squarer, but has less area. These are geometric proxies, not verified
  workshop operations.

## P-28 — Objective and free-cut budget corrections

- **Tried:** Select PackingSolver's variable-sized-bin objective for different
  stock sizes, giving fresh sheets equal weight for sheet minimization while
  retaining prices for cost minimization and the existing offcut preference.
  With an automatic budget, retry a free-cut material group that placed no
  parts once at the ten-second cap. Positive explicit budgets and partially
  placed groups are not retried.
- **Material isolation:** The initial retry operated on the whole project; a
  focused multi-material test showed that it missed an empty material when
  another material had succeeded. Changed the retry to operate per material.
  A failed retry logs the error and retains successfully placed materials.
- **Result:** On the mixed-size fixture, sheet minimization now uses one large
  sheet costing 50; cost minimization uses two small sheets costing 20. Both
  guillotine and free-cut objectives have focused tests. The complete 248-case
  matrix passed after the objective and budget changes; after isolating the
  retry per material, all 18 free-cut cases were rerun successfully. The large
  job placed all 1,200 parts on 95 sheets in 11.19 s, with an explicit retry
  warning, rather than returning an empty plan.
- **Paired guillotine results:** All 230 fixed-input guillotine layouts kept
  the same parts, sheets, material, cost and yield; inferred job-wide
  dimensions and cuts never increased. Dimensions fell in 64 cases and cuts
  in 81. Raw leftover counts fell in 81 cases and were unchanged in 149.
  The largest inferred rectangle increased in 30 cases, decreased in six and
  was unchanged in 194; fewer rectangles does not guarantee a larger offcut.
  For example, a many-strips sheet changed its largest rectangle from
  2440 x 1011 to 1840 x 1220 mm while inferred dimensions fell from four to
  two and inferred cuts stayed at 17.
- **Known option limitation:** The kitchen benchmark uses 16-17 sheets with
  guillotine prototype filling but 18 with free cutting. The free-cut prototype
  path currently keeps the front sheets prototype-only even when filling is
  selected; a material group with mixed stock-grain directions and grained
  parts also triggers this fallback. The options are therefore not equivalent,
  and the limitation is now documented. No physical cutting trial or
  global-optimum proof was performed.

## P-29 — Final verification

- **Additional option coverage:** Ran free-cut cost optimization on all five
  priced benchmarks; all passed. Together with the 230 guillotine cases and
  the rerun of 18 free-cut sheet cases, this covers 253 distinct combinations.
  The mixed-size project used one sheet at cost 50 for the sheet objective,
  versus two at cost 20 for the cost objective; the other four priced projects
  had the same sheet counts and costs under both free-cut objectives.
- **Representative outcomes:** Across the 12 guillotine grid settings,
  kitchen-v2 consistently placed 102 parts on ten sheets at 74.6945% yield and
  cost 17,238; inferred dimensions ranged from 37 to 54 and cuts from 121 to
  132. Multi-stock consistently placed 30 parts on six sheets at 69.8737%
  yield, with 5-10 inferred dimensions and 36 inferred cuts.
- **Real mixed-material retry:** Forced the first large-material result to be
  empty, then used the actual free-cut binary for the retry and a second
  material. Both groups validated with all 1,202 parts placed on 95 sheets
  in 10.20 s; only the empty group received the longer budget.
- **Release checks:** `uv run pytest` passed all 450 tests in 352.11 s.
  `uv run cutnest-bench --no-pdf` passed all 18 projects with no unplaced
  parts. Against the stored benchmark baselines, the largest reported offcut
  was smaller for bookshelf-simple (-79%, while using one fewer sheet),
  cutlistevo-comparison (-66%), kitchen-v2 (-9.6%), many-strips (-9.0%),
  with-oversize (-20.2%) and workshop (-40%); these are descriptive trade-offs,
  not verified physical scrap. The modified Python files passed Ruff lint and
  formatting, the solver passed Pyright, and whitespace checks passed.
  Benchmark input hashes remained unchanged.

## P-30 — Expanded option audit and prototype correction

- **Feedback and coverage:** Revisited all 18 benchmarks with 840 scenarios:
  both cutting methods, both stage counts, all first-cut directions,
  repeatable settings on/off, and both objectives for priced stock, plus
  prototype, numeric-option, time-budget, shortage and assembly-exclusion
  cases. Free cutting accepts but ignores the guillotine-specific controls.
  Numeric values are representative and include boundaries, not every possible
  value. The original matrix passed, including 28 expected rejections:
  26 unpriced cost requests and two trims that made parts too large to fit.
- **Independent audit:** Checked 812 captured solutions, including 7,485
  sheets and 83,957 placed parts, for input hashes, instance accounting,
  inventory, trim, bounds, clearance, material and grain. The matrix separately
  checked guillotine stage support. Eighteen cases logged warnings, chiefly
  automatic free-cut retries; one invalid consolidation candidate was rejected
  and its valid incoming layout retained.
- **Additional feedback:** A mixed-size priced-stock variant exposed a
  prototype-fill error not covered by the original grid. With only prototype
  parts, filling chose a large sheet costing 50 instead of two small sheets
  costing 20. With bulk parts, filling cost 70 instead of the available
  prototype-only plan's 40. An excessively large fixed prototype profit also
  prevented an obvious bulk fill in a case where filling would cost 30 instead
  of 50.
- **Tried:** Size prototype profit just above the combined bulk area-profit,
  retaining priority while making bulk improvements meaningful to the solver.
  Skip unnecessary filling when a material has no bulk. For each material
  with multiple stock types, compare filled and unfilled candidates by
  placement, the selected material objective and sheet count; when minimizing
  sheets, prefer using available offcuts to consuming full sheets. The
  comparison is bounded, not a proof of global optimality.
- **Focused results:** The three examples now cost 20, 40 and 30 respectively;
  the last uses a single filled sheet. Focused cases also cover independent
  choices across two materials and available-offcut preference. The 44 relevant
  prototype, solver and shortage tests passed; the changed modules passed
  Pyright and Ruff. Final affected-option reruns and independent approvals
  follow below.
- **Practical trade-off:** In the grain-locked positive-spacing baseline,
  consolidation reduced inferred dimensions from 14 to 12 with 65 inferred
  cuts unchanged, but increased raw inferred leftovers from 10 to 12; the
  largest inferred rectangle and substantial area were unchanged. These
  figures are geometry-based proxies, not verified workshop operations.

## P-31 — Compare whole prototype plans

- **Feedback:** Comparing the affected final cases against P-30 exposed a
  regression in the kitchen's zero-trim variant: the initial correction used
  17 sheets where the previous solver used 16. Five alternating runs of each
  version reproduced 17 and 16 sheets respectively. A locally denser
  prototype front does not necessarily leave the best arrangement for the
  remaining job.
- **Tried:** Compare the balanced-profit fill, the previous high-profit fill
  and the prototype-only plan per material, ranking the complete front plus
  overflow by unplaced parts and the selected material objective. Both profit
  scales remain high enough to prioritize every prototype part. For a single
  stock type, a conservative area lower bound skips an overflow solve only when
  it cannot improve an already complete material plan.
- **Results:** Five fresh runs of the zero-trim kitchen variant returned 16
  sheets; a deterministic competing-layout test verifies the whole-plan
  selection without assuming every time-limited solve is repeatable. The
  mixed-stock examples remain at 20, 40 and 30, and the beneficial fill still
  uses one sheet. This is a bounded comparison, not a global-optimum guarantee.
- **Runtime trade-off:** A kitchen vertical cost settings comparison took
  18.7 s with the initial P-30 correction, 52.6 s when all candidate overflows
  were solved, and 36.1 s after area-bound pruning. These are individual
  wall-clock samples, not a benchmark guarantee; the stronger comparison still
  adds latency. The final option rerun and independent reviews follow below.

## P-32 — Preserve effort tie-breaks

- **Feedback:** Among 137 affected P-30 cases, two repeat-setting kitchen
  variants used the same material but returned more inferred settings and cuts.
  Individual anytime solves can vary, so this alone does not establish a
  deterministic regression. The candidate comparison nevertheless ranked only
  material use and could skip an equally material-efficient alternative with
  less estimated work.
- **Tried:** With repeatable settings enabled, compare tied material plans by
  consumed area and then inferred job-wide settings and cuts, including
  materials already selected. Retain equal-sheet candidates for this effort
  comparison. Candidate front sheets are independently validated first; an
  invalid candidate is logged and rejected. These are still bounded,
  order-dependent comparisons, not a globally optimal cutting sequence.
- **Results:** A deterministic equal-yield fixture now selects 2 settings and
  3 cuts instead of 3 settings and 5 cuts when the preference is enabled;
  without it, the original material-only tie remains. An invalid overlapping
  front is rejected while a valid fallback is retained. The 148 focused
  optimizer and geometry tests passed, as did the repository's 18-project
  benchmark check.
- **Repeatability caveat:** The subsequent full matrix returned 17 sheets for
  the zero-trim kitchen variant, despite the five 16-sheet samples in P-31.
  Five alternating old/new runs then returned 16 sheets in 4/5 and 3/5 runs,
  respectively; both versions also returned 17. A further five pruned and five
  unpruned new runs each returned 16 in 4/5 cases. The solver is time-limited,
  so these small samples do not prove a stable improvement or guarantee 16.

## P-33 — Final option verification

- **Snapshot scope:** During review, the workspace's kitchen-v2 project changed
  from the tested 102-part version to 170 parts. The user chose to review the
  earlier snapshot. Its recorded input hash matches the project at `6c709e7`;
  results below do not validate the current, expanded kitchen-v2 project.
- **Coverage:** The final merged matrix covers 840 scenarios across all 18
  benchmarks, including 28 expected input rejections. An independent audit
  checked 812 solutions, 7,481 sheets and 83,957 parts without a geometry,
  accounting, inventory or grain problem. Stage support was checked separately.
  Sixteen cases emitted warnings: 15 automatic free-cut retries and one rejected
  consolidation candidate whose valid input layout was retained.
- **Additional checks:** Covered 90 free-cut numeric cases, 26 include-only
  cases, 24 priced prototype cases, 83 settings/parameter cases and 45 option
  boundaries. Audited 624 captured settings/parameter trial results. The fast
  suite passed 450 tests, and the 18-project benchmark check passed. The full
  numeric option space was not exhaustively enumerated.
- **Outcome:** Among 137 affected old/new samples, guillotine material use
  improved in six and was unchanged in 65. The large free-cut all-prototype
  sample used 97 rather than 96 sheets in both fill modes; that code path was
  unchanged and is time-limited. Among ten equal-material repeat-setting
  guillotine samples, nine ranked better by settings first and cuts second,
  and one was unchanged. In one of the nine, settings fell by four while cuts
  rose by one. These are individual samples, not guarantees.
- **Latency and visuals:** A final kitchen vertical/cost settings comparison
  took 36.2 s, and the repeat-setting version took 54.9 s. Kitchen-v2's
  all-prototype, filled repeat-setting comparison took 53.5 s. These are single
  wall-clock samples and the comparison intentionally spends time on multiple
  candidates. Generated full cutlists for all 18 benchmarks and five option
  variants, plus paired visual samples. Effort and leftover measures remain
  geometric proxies; physical cutting and global optimality were not verified.
- **Output precision finding:** The existing millimetre formatter rounds CSV
  coordinates and PDF kerf labels to whole millimetres. For example, the
  kitchen-cabinets snapshot has a valid 2.2 mm in-memory gap but exports a
  2 mm gap in its CSV and labels the kerf as 2 mm. The geometry audit above
  does not establish that exported coordinates preserve fractional clearance.

## P-34 — Review blockers and export correction

- **Independent feedback:** All three reviewers blocked the selected snapshot
  because fractional CSV coordinates and PDF kerf labels could be misleading.
  The woodworking reviewer also requested that extra part spacing be shown.
  The implementation reviewer found that a failed optional second prototype-fill
  subprocess could abort an otherwise valid first candidate.
- **Tried:** CSV now preserves fractional coordinates and dimensions in both
  project units rather than using the whole-mm/three-decimal display formatter.
  PDF and GUI cutting dimensions use a shared six-decimal display formatter;
  PDF sheet footers also show extra part spacing. The existing general-purpose
  whole-mm formatter remains unchanged. Expected backend failures in an
  optional prototype-fill trial are logged and skipped, retaining valid
  alternatives or the prototype-only fallback.
- **Results:** Regenerated all 23 snapshot cutlists. The kitchen-cabinets CSV
  now places the second 720 mm part at 722.2 mm, and the PDF labels the kerf
  as 2.2 mm; the grain-locked spacing variant shows its extra 1 mm. Re-exported
  all 812 captured solutions and checked 7,481 sheets, 83,957 parts and
  914,731 part pairs, including 37 inch-unit cases: no coordinate, dimension
  or clearance failures at 0.000001 mm tolerance. The smallest apparent
  clearance margins were within floating-point noise. PDF display values are
  rounded to six decimal places and are not exact machine coordinates.
- **Verification:** First-trial, second-trial and dual-trial backend failures
  retain validated alternatives and emit warnings in focused fault-injection
  tests. Fractional metric and inch CSV, SVG, GUI and PDF-label tests pass. The
  fast suite passed 457 tests; all three affected slow PDF tests passed. Ruff,
  formatting, Pyright and whitespace checks passed. Independent re-review of
  the regenerated exports and final implementation follows.

## P-35 — Final independent re-review

- **Optimization:** **Approved.** Rechecked all 23 regenerated CSVs and
  reserialized the 812 captured solutions without clearance errors. Cost can
  still favor more sheets; the grain-locked spacing example reduces inferred
  settings while increasing raw leftover regions. Timed runs can vary.
- **Woodworking:** **Approved.** Confirmed the 2.2 mm kerf and CSV gap, the
  extra-spacing label, and the 23 regenerated CSVs. Across the 18 benchmark
  projects, narrow parts still need support and identification, prototype-filled
  sheets can mix prototype and bulk parts, and estimated remnants should be
  measured before reuse. No physical cutting was performed.
- **Implementation:** **Approved.** Reviewed the precision changes, the
  logged trial-failure fallback and the GUI/SVG consistency update. Five
  additional focused GUI tests passed.
- **Scope and limits:** All three approvals apply to the selected 102-part
  kitchen-v2 snapshot, not the concurrently modified 170-part project.
  Numeric options were sampled rather than exhaustively enumerated; cutting
  metrics are inferred, the solver is time-limited, and prototype fill still
  uses the documented fallback for free cutting and mixed-grain groups.
