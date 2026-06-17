# The `cuts` strategy: beam search over shelf-packing heuristics

Maintainer-oriented walkthrough of [src/cutnest/pack/cuts.py](../src/cutnest/pack/cuts.py).
Read this before tuning `_BEAM_WIDTH`, adding a `_Candidate`, or
swapping the per-sheet packer for something fancier.

## What this strategy produces

A **strict two-stage guillotine layout**:

1. Horizontal cuts at shelf boundaries split the sheet into full-length
   strips ("shelves"). Each cut spans the full sheet length.
2. Vertical cuts within each strip split the parts in it. Each cut
   spans the full strip height.

Every cut is therefore one straight pass through the workpiece — no
T-cuts, no inset notches, no rebates against a previously-cut neighbour.
On a track saw that means clamp the rail, push once, repeat. On a table
saw it means rip-cuts within a shelf and cross-cuts between shelves,
both with the fence square against the long edge.

This costs a few percent of yield vs the [`waste`](../src/cutnest/pack/waste.py)
strategy (which uses `rectpack` and can produce arbitrary guillotine
sub-rectangles), but `cuts` wins on every workflow signal: fewer total
cuts, simpler setups per cut, fewer ways to mis-cut a panel.

## Why beam search instead of pure greedy?

The per-sheet packer is a classic FFDH/BFDH shelf algorithm: sort parts
by some key, then for each part try to fit it on an existing shelf,
otherwise open a new shelf. That's parameterised by:

- **sort key** — what order do parts arrive in? (max-dim first? area
  first? height first?)
- **placement policy** — first-fit or best-width-fit?
- **new-shelf preference** — when opening a shelf for a rotatable part,
  prefer the shorter or the taller orientation?
- **orientation strategy** — for each individual part, classic
  "shorter-edge as height" or "flip to whichever fits more per shelf"?

Each combination is a different heuristic. Across a real cabinet job
the *right* combination usually depends on which parts are left after
the first sheet is full. A purely greedy search commits to one
combination on sheet 1 and is stuck with it through to the end —
which is why "4 vertical sides on sheet A but 3 sides + 4 bottoms on
sheet B" is so hard to discover greedily.

Beam search keeps the top `_BEAM_WIDTH` partial solutions in play. At
every step it expands each kept state with every candidate, then
prunes back down. That lets candidate A win sheet 1 in some branches
while candidate B wins it in others, with the pruner deciding which
branches survive based on whole-solution quality so far.

## The candidate set

A `_Candidate` is one heuristic configuration:

```python
@dataclass(frozen=True)
class _Candidate:
    name: str
    sort_key: Callable[[PartInstance], Any]
    placement: _PlacementPolicy        # "first" | "best-width"
    new_shelf: _NewShelfPreference     # "shorter" | "taller"
    orient: _OrientationStrategy = "shorter"  # | "taller" | "density"
```

The shipped set is 14 candidates, grouped by orientation strategy:

| Bucket          | Count | Notes                                                   |
| --------------- | ----: | ------------------------------------------------------- |
| `shorter` (FFDH/BFDH classics) |   8 | Five sort keys (max-dim, height, length, area, perim) × both placement policies — minus the area/first and perim/first combinations, which empirically didn't add anything the existing entries don't already cover. |
| `density` (per-part flip)      |   5 | A subset of the shorter bucket's sort keys, mostly with `best-width` placement plus one `first`-placement entry on the `length` sort key. |
| `taller` (open shelves tall)   |   1 | Single `max-dim/best/tall` entry; the other shorter-bucket sort keys with the `taller` flip aren't shipped. |

The pruning is hand-curated rather than exhaustive — adding the
missing combinations is cheap to try, but the bench gates
(`largest_offcut_area`, sheets, yield) need to confirm any addition is
a net win before it ships.

### Sort keys

Each sort key biases the algorithm toward placing certain parts first:

| `sort_key`                          | Bias                                                |
| ----------------------------------- | --------------------------------------------------- |
| `-max(p.length, p.width)`           | Largest single edge first. Classic DH.              |
| `(-p.width, -p.length)`             | Tallest first, length as tiebreaker.                |
| `(-p.length, -p.width)`             | Longest first, height as tiebreaker.                |
| `-p.length * p.width`               | Biggest area first.                                 |
| `-(p.length + p.width)`             | Biggest perimeter first.                            |

Each forces a different set of parts to the head of the queue, which
changes which shelves get opened first and therefore which leftovers
are available for the next sheet.

### Placement policies

When trying to fit a part on the existing shelves:

- **`first`** — take the first shelf the part fits on, in shelf-creation
  order. Cheap; deterministic.
- **`best-width`** — across every shelf the part fits on, pick the one
  whose remaining horizontal gap is smallest. Tighter packing on the
  shelf you pick, at the cost of leaving the other shelves wider open
  for later parts.

### New-shelf preference

When the part doesn't fit any existing shelf, a new shelf is opened.
For a rotatable part we choose between two heights:

- **`shorter`** — pick the orientation that opens a shorter shelf.
  Saves vertical space now, but might force a new shelf later for a
  subsequent part that would have fit on a taller shelf.
- **`taller`** — pick the orientation that opens a taller shelf. Wastes
  vertical space now, but later short parts can share the shelf and
  re-amortise it.

### Orientation strategies

The `orient` field controls how `_orientations()` ranks the
upright-vs-rotated alternatives for *each individual part*:

- **`shorter`** — classic. Try the orientation whose height is smaller
  first. Equivalent to "always lay parts down on their long edge".
- **`taller`** — try the orientation whose height is bigger first.
  Wider shelves, fewer parts per shelf, but sometimes better packing
  when subsequent parts are very short.
- **`density`** — per-part adaptive flip. Compute how many parts of each
  orientation would fit along the full sheet length; if the rotated
  orientation strictly fits more *and* its taller dimension is strictly
  larger, use rotated. Otherwise fall back to `shorter`. This is the
  one that discovers "4 vertical 60-cm sides per sheet" instead of
  "3 horizontal sides + 1 leftover" without breaking the classic case
  for 80-cm bottoms.

Grain locks (`respect_grain=True` + a part with declared `grain`) and
disabled rotation (`allow_rotation=False`) bypass all of this and
collapse the orientation set to a single choice. See
[`lock_rotation()`](../src/cutnest/pack/base.py).

## The beam-search loop

```
state := (remaining_parts, sheets_packed_so_far, area_packed_so_far)
beam := [initial_state]

loop:
    next_beam := []
    for state in beam:
        if state.remaining is empty
                or state.sheets >= stock.quantity:
            next_beam.append(state)              # terminal — keep as-is
            continue

        for candidate in _CANDIDATES:
            sorted_parts := sort(state.remaining, by=candidate.sort_key)
            placed, leftover := _pack_one_sheet(sorted_parts, candidate, ...)
            if placed:
                next_beam.append(state + (sheet=placed, remaining=leftover))

        if no candidate placed anything:
            next_beam.append(state)              # stuck — keep as terminal

    # Dedupe: same (remaining, sheet_count) → keep highest-area branch.
    next_beam := dedupe_by((remaining, len(sheets)), keep=max_area)

    # Prune: keep top _BEAM_WIDTH by (sheets, -area).
    next_beam := sorted(next_beam, key=(sheets, -area))[:_BEAM_WIDTH]

    if no state was expanded this round:
        break

    beam := next_beam

winner := min(beam, key=(len(remaining), len(sheets), -area))
```

A few details worth flagging:

- **The beam score `(sheets, -area)`** is what survives the prune step.
  Fewer sheets always wins; the area term breaks ties so we don't
  discard the branch that left the cleanest leftover. Negative area
  because Python sorts ascending and we want *more* area to win.
- **The final pick prefers `len(remaining)` first**: when stock quantity
  bounds the solution, branches that placed more parts beat branches
  that used fewer sheets. Only when both branches placed everything do
  sheet count and area matter.
- **Dedup is essential.** Without it the beam fills up with branches
  that have the same remaining-parts state via different candidate
  paths, and useful diversity gets pruned. With it, each unique
  (remaining, sheet-count) state is represented once by its best
  variant.
- **The loop terminates** when no state in the beam expanded — every
  surviving state is either done (no remaining parts), capped (used
  every available sheet), or stuck (no candidate could place even one
  remaining part on a fresh sheet, e.g. a part too big for the stock).

## Per-sheet packer

`_pack_one_sheet()` is the inner loop that runs once per
(state, candidate) expansion. It walks the sorted parts and for each
one:

1. Compute the orientation list via `_orientations(...)` — honours
   `allow_rotation`, `respect_grain`, and the candidate's `orient`
   strategy.
2. Try the orientations against the existing shelves with the
   candidate's placement policy (`_try_existing_shelves`). First fit
   wins; loop ends for this part.
3. Failing that, open a new shelf at the current `used_y` with the
   candidate's `new_shelf` preference. Bumps `used_y` past the new
   shelf height plus a kerf.
4. Failing both, the part goes to `leftover` — it'll be retried on the
   next sheet by the outer beam loop.

Kerf is reserved between neighbours via `cursor_x += w + kerf` (within
a shelf) and `used_y += h + kerf` (between shelves) after every
placement. The packer doesn't know during placement which part will
end up being the last on a shelf, so it always advances by the kerf —
the trailing kerf after the final part on a shelf, or the final shelf
on a sheet, is reserved at packing time but isn't actually consumed in
the physical cut (no neighbour to cut against). This makes packing
slightly conservative on the order of a kerf-width per shelf-end and
per sheet-end.

## Tuning levers

| Lever              | Default | What changes if you bump it                                |
| ------------------ | ------: | ---------------------------------------------------------- |
| `_BEAM_WIDTH`      |      24 | Wider = more diversity in the surviving branches, linearly slower. 24 was chosen to leave ample diversity headroom (each beam step is ~336 per-sheet packs, still microseconds per branch on cabinet-scale jobs). If a bench addition exposes 24 as too narrow, bump it. |
| `_CANDIDATES`      | 14 entries | Adding more grows search width linearly. New entries must produce valid shelf layouts (no overlap, all placements inside the usable area) — that's a property of `_pack_one_sheet`, so a new entry inherits it for free. |
| `_EPS`             |  `1e-6` | Float-tolerance slack. Don't bump unless you see real-world dimensions failing fit checks due to FP rounding. |

Things that are **not** levers and shouldn't be touched without
discussion:

- The beam score `(sheets, -area)`. Swapping to (yield, -unplaced) or
  similar would change which heuristics survive the prune, which
  invalidates whatever the bench gates have settled on. If you need a
  different whole-solution objective, that's the
  [rank key](../src/cutnest/pack/metrics.py) in the CLI's orchestrator,
  not this beam.
- The dedup key `(remaining, sheet_count)`. Looser keys collapse
  meaningfully different branches; tighter keys explode the beam.

## Complexity

Per beam step, dominated by:

$$
O(\text{BEAM\_WIDTH} \times |\text{\_CANDIDATES}| \times P \times S)
$$

where $P$ is the number of remaining parts and $S$ is the number of
shelves on the current sheet (typically 3–8 for cabinet stock).

With `_BEAM_WIDTH = 24` and 14 candidates, each step is ~336
per-sheet packs. The number of steps is bounded by the maximum sheets
used in any branch. Measured wall-clock on the bench projects (includes
process startup + project loading, so the per-solve time is somewhat
less):

| Project           | Parts | Sheets | Wall time |
| ----------------- | ----: | -----: | --------: |
| `kitchen-cabinets` |    56 |      6 |    ~0.7 s |
| `huge-job`         |  1200 |     97 |     ~24 s |

The huge-job upper end is dominated by per-sheet packs growing linearly
with sheet count *and* remaining parts staying high for many beam
steps. If that becomes a problem in practice, the cheapest knob is
`_BEAM_WIDTH` — halving it cuts runtime in half without breaking
correctness, and only loses quality if 12 surviving branches don't
contain the eventual winner.

## Inputs and outputs

```
solve(plan: Plan, options: Options) -> Solution
```

- `plan.by_stock` — parts grouped by which stock they were resolved to.
  The beam runs once per stock independently.
- `options.kerf` — reserved between neighbours; not inflated into each
  rectangle.
- `options.allow_rotation`, `options.respect_grain` — feed into
  `_orientations()` to constrain or collapse the orientation set.
- `options.trim_edge` — subtracted from sheet length/width before
  packing; the sheet's nominal-vs-usable distinction is preserved on
  the resulting `Sheet` objects.
- `Solution(strategy="cuts", sheets=..., unplaced=...)` — the
  best-by-final-pick branch's sheets, plus any parts no branch could
  place.

## How `cuts` interacts with the CLI orchestrator

The CLI runs every strategy in the guillotine pool (`cuts`, `waste`,
and a few curated `rect-*` variants, plus opt-in `colgen`) and ranks
the resulting `Solution`s by sheet count first, breaking ties by the
secondary objective: cutting ease (`ease_rank_key`, the default) or
material yield (`yield_rank_key`, `--objective yield`). See
[src/cutnest/pack/metrics.py](../src/cutnest/pack/metrics.py) for the
ranking keys and [src/cutnest/cli.py](../src/cutnest/cli.py) for the
orchestrator. The beam search described here lives entirely inside the
`cuts` strategy — it doesn't know or care that other strategies are
competing for the same `Plan`.

## See also

- [src/cutnest/pack/cuts.py](../src/cutnest/pack/cuts.py) — implementation.
- [src/cutnest/pack/base.py](../src/cutnest/pack/base.py) — `Placement`, `Sheet`, `Solution`, the `Strategy` protocol, and `lock_rotation()`.
- [src/cutnest/pack/cut_tree.py](../src/cutnest/pack/cut_tree.py) — reconstructs a guillotine cut tree from a `Sheet`'s placements (used post-hoc for `count_cuts_per_sheet` and `largest_offcut_per_sheet`; not part of the beam itself).
- [src/cutnest/pack/registry.py](../src/cutnest/pack/registry.py) — registers `cuts` under the `guillotine` cut method.
- [src/cutnest/pack/metrics.py](../src/cutnest/pack/metrics.py) — the whole-solution metrics the CLI ranks on.
