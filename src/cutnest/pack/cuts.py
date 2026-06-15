"""Track-saw-friendly packer using Decreasing-Height shelves + beam search.

This strategy produces strict two-stage guillotine layouts:

1. Horizontal cuts at shelf boundaries separate the sheet into strips
   (each cut spans the full sheet length).
2. Vertical cuts within each strip separate the parts in it (each cut
   spans the full strip height).

That trades a few percent of yield against the `waste` strategy for
*dramatically* simpler cutting on a track saw or table saw.

Algorithm:

    for each candidate heuristic (sort order x placement policy x
                                  new-shelf orientation x orientation):
        compute the next sheet from the remaining parts
    keep the top BEAM_WIDTH partial solutions, ranked by
       (sheets used so far, -area packed so far)
    repeat until every state in the beam is terminal

Every candidate produces a valid shelf-shaped layout, so the track-saw
property is preserved regardless of which one wins. Beam search lets
the packer mix candidates *across* sheets (e.g. "4 vertical sides on
sheet A but 3 sides + 4 bottoms on sheet B"), which a per-sheet greedy
search can't discover.
"""

from __future__ import annotations

import logging
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from cutnest.expand import PartInstance, Plan
from cutnest.model import Grain, Options
from cutnest.pack.base import Placement, Sheet, Solution, lock_rotation

logger = logging.getLogger(__name__)

_EPS = 1e-6

# Beam search width. Microseconds per branch; 24 covers the interesting
# combinations on real-world cabinet jobs without exploding cost.
_BEAM_WIDTH = 24

# Number of distinct beam-terminal solutions we expose to the ranker.
# Index 0 is the historical ``cuts`` winner; 1..N-1 surface as
# ``cuts-2``..``cuts-N`` in the registry. Four gives the ranking
# layer a handful of diverse shelf layouts to choose between when
# two solutions tie on (sheets, operations) for an ease run, without
# bloating the strategy list.
RANK_VARIANTS = 4

# Module-level cache of computed top-K terminals, keyed by
# ``(id(plan), id(options))``. The beam search is the bottleneck and
# is identical regardless of which rank is being asked for, so when
# the orchestrator iterates ``cuts``, ``cuts-2``, ``cuts-3``,
# ``cuts-4`` against the same plan we only pay for it once. Capped
# at a small size to avoid leaking memory in long-running processes
# (the CLI builds exactly one ``Plan`` per run anyway).
_CACHE_CAPACITY = 4
_BEAM_CACHE: OrderedDict[tuple[int, int], list[Solution]] = OrderedDict()

# (length-along-shelf, shelf-height, rotated)
_Orientation = tuple[float, float, bool]
_PlacementPolicy = Literal["first", "best-width"]
_NewShelfPreference = Literal["shorter", "taller"]
_OrientationStrategy = Literal["shorter", "taller", "density"]


@dataclass
class _Shelf:
    """A horizontal strip on the current sheet."""

    y: float  # top edge of the shelf
    height: float
    cursor_x: float = 0.0  # next free x within the shelf


@dataclass(frozen=True)
class _Candidate:
    """One heuristic configuration to try when packing a sheet."""

    name: str
    sort_key: Callable[[PartInstance], Any]
    placement: _PlacementPolicy
    new_shelf: _NewShelfPreference
    orient: _OrientationStrategy = "shorter"


# Decreasing-height shelf variants. Each is guaranteed to produce a
# valid shelf-shaped layout; beam search picks the right combination
# across sheets. Three orientation strategies are mixed in:
#  - "shorter": classic; smaller side of each part becomes shelf-height
#  - "taller":  bigger side becomes shelf-height (sometimes fits more
#               parts per shelf even though shelves are taller)
#  - "density": per-part, pick whichever orientation fits more parts on
#               a full-length shelf (often the win for cabinet sides)
_CANDIDATES: tuple[_Candidate, ...] = (
    # Classic FFDH / BFDH with shorter orientation.
    _Candidate("max-dim/first/short", lambda p: -max(p.length, p.width), "first", "shorter"),
    _Candidate("max-dim/best/short", lambda p: -max(p.length, p.width), "best-width", "shorter"),
    _Candidate("height/first/short", lambda p: (-p.width, -p.length), "first", "shorter"),
    _Candidate("height/best/short", lambda p: (-p.width, -p.length), "best-width", "shorter"),
    _Candidate("length/first/short", lambda p: (-p.length, -p.width), "first", "shorter"),
    _Candidate("length/best/short", lambda p: (-p.length, -p.width), "best-width", "shorter"),
    _Candidate("area/best/short", lambda p: -p.length * p.width, "best-width", "shorter"),
    _Candidate("perim/best/short", lambda p: -(p.length + p.width), "best-width", "shorter"),
    # Density-oriented variants: rotate each part to fit more per shelf.
    # These are the ones that discover "4 vertical 60-cm sides per
    # sheet" instead of "3 horizontal sides + 1 leftover".
    _Candidate(
        "max-dim/best/density",
        lambda p: -max(p.length, p.width),
        "best-width",
        "shorter",
        "density",
    ),
    _Candidate(
        "area/best/density", lambda p: -p.length * p.width, "best-width", "shorter", "density"
    ),
    _Candidate(
        "height/best/density", lambda p: (-p.width, -p.length), "best-width", "shorter", "density"
    ),
    _Candidate(
        "length/best/density",
        lambda p: (-p.length, -p.width),
        "best-width",
        "shorter",
        "density",
    ),
    _Candidate(
        "length/first/density",
        lambda p: (-p.length, -p.width),
        "first",
        "shorter",
        "density",
    ),
    # Taller-orientation variants: open shelves at the larger dimension.
    # Useful when subsequent parts are short enough to share the tall shelf.
    _Candidate("max-dim/best/tall", lambda p: -max(p.length, p.width), "best-width", "taller"),
)


class CutsStrategy:
    """Shelf-based packer optimized for ease of cutting.

    The packer maintains a beam of partial solutions; the standard
    ``CutsStrategy()`` returns the global best terminal (rank 0).
    ``CutsStrategy(rank=k)`` for ``k in 1..RANK_VARIANTS-1`` returns
    the k-th best terminal so the ranker can compare a handful of
    diverse shelf layouts at once. Ranks beyond what the beam
    produced (often the case on tiny jobs with a single valid
    layout) collapse to rank 0.
    """

    def __init__(self, rank: int = 0) -> None:
        if not 0 <= rank < RANK_VARIANTS:
            raise ValueError(f"CutsStrategy rank must be in [0, {RANK_VARIANTS}); got {rank!r}")
        self.rank = rank
        self.name = "cuts" if rank == 0 else f"cuts-{rank + 1}"

    def solve(self, plan: Plan, options: Options) -> Solution:
        _warn_unsupported(options)
        terminals = _terminals_for(plan, options)
        base = terminals[min(self.rank, len(terminals) - 1)]
        # ``terminals`` always carry strategy="cuts"; rewrite so the
        # downstream ranker sees the rank-suffixed name.
        return Solution(
            strategy=self.name,
            sheets=base.sheets,
            unplaced=base.unplaced,
        )


def _terminals_for(plan: Plan, options: Options) -> list[Solution]:
    """Return the cached top-K terminal Solutions for ``(plan, options)``.

    Uses object identity as the cache key. The orchestrator holds a
    single ``Plan`` reference across all strategy calls in one run,
    so identity is stable; if a caller mutates and re-passes the same
    instance the cache won't notice -- that's a deliberate trade for
    the simple identity check.
    """
    key = (id(plan), id(options))
    cached = _BEAM_CACHE.get(key)
    if cached is not None:
        _BEAM_CACHE.move_to_end(key)
        return cached
    cached = _compute_terminals(plan, options)
    _BEAM_CACHE[key] = cached
    while len(_BEAM_CACHE) > _CACHE_CAPACITY:
        _BEAM_CACHE.popitem(last=False)
    return cached


def _compute_terminals(plan: Plan, options: Options) -> list[Solution]:
    """Run the beam once per stock, then combine top-K terminals.

    Per-stock terminals are independent (the beam is run separately
    per stock anyway), so we pair them by rank across stocks. That
    avoids a combinatorial explosion (K**num_stocks) while still
    surfacing meaningfully different whole-job layouts.
    """
    per_stock_terminals: list[list[tuple[list[Sheet], list[PartInstance]]]] = []
    for stock_id, instances in plan.by_stock.items():
        stock = plan.stocks[stock_id]
        terminals = _shelf_pack_stock(
            stock_id=stock_id,
            sheet_length=stock.length,
            sheet_width=stock.width,
            available=stock.quantity,
            instances=list(instances),
            options=options,
            stock_grain=stock.grain,
        )
        per_stock_terminals.append(terminals)

    solutions: list[Solution] = []
    for rank in range(RANK_VARIANTS):
        sheets_combined: list[Sheet] = []
        unplaced_combined: list[PartInstance] = []
        for terminals in per_stock_terminals:
            pick = terminals[min(rank, len(terminals) - 1)]
            sheets_combined.extend(pick[0])
            unplaced_combined.extend(pick[1])
        solutions.append(
            Solution(
                strategy="cuts",
                sheets=tuple(sheets_combined),
                unplaced=tuple(unplaced_combined),
            )
        )
    return solutions


def _shelf_pack_stock(
    *,
    stock_id: str,
    sheet_length: float,
    sheet_width: float,
    available: int,
    instances: list[PartInstance],
    options: Options,
    stock_grain: Grain | None,
) -> list[tuple[list[Sheet], list[PartInstance]]]:
    """Beam-search across candidate-per-sheet choices.

    Returns the top ``RANK_VARIANTS`` terminal states (best first) as
    ``(sheets, leftover_instances)`` tuples. The legacy single-best
    return is ``terminals[0]``; ``terminals[k]`` is the k-th best,
    and when the beam produces fewer than ``RANK_VARIANTS`` distinct
    terminals the list is right-padded by repeating the best so
    indexing by rank is always safe.
    """
    kerf = options.kerf
    allow_rotation = options.allow_rotation
    respect_grain = options.respect_grain
    trim = options.trim_edge
    usable_length = sheet_length - 2 * trim
    usable_width = sheet_width - 2 * trim

    initial = _State(remaining=tuple(instances), sheets=(), area=0.0)
    beam: list[_State] = [initial]

    while True:
        next_beam: list[_State] = []
        any_expanded = False
        for state in beam:
            if not state.remaining or len(state.sheets) >= available:
                next_beam.append(state)
                continue
            expanded = False
            for candidate in _CANDIDATES:
                sorted_parts = sorted(state.remaining, key=candidate.sort_key)
                placed, leftover = _pack_one_sheet(
                    sorted_parts,
                    usable_length,
                    usable_width,
                    kerf,
                    allow_rotation,
                    candidate,
                    respect_grain=respect_grain,
                    stock_grain=stock_grain,
                )
                if not placed:
                    continue
                expanded = True
                area_added = sum(p.length * p.width for p in placed)
                next_beam.append(
                    _State(
                        remaining=tuple(leftover),
                        sheets=(*state.sheets, tuple(placed)),
                        area=state.area + area_added,
                    )
                )
            if expanded:
                any_expanded = True
            else:
                next_beam.append(state)  # stuck -- keep as terminal

        # Dedupe: keep best (highest area) state per (remainder, sheet count).
        seen: dict[tuple[tuple[PartInstance, ...], int], _State] = {}
        for s in next_beam:
            key = (s.remaining, len(s.sheets))
            existing = seen.get(key)
            if existing is None or s.area > existing.area:
                seen[key] = s
        next_beam = sorted(seen.values(), key=lambda s: s.score)
        beam = next_beam[:_BEAM_WIDTH]

        if not any_expanded:
            break

    # Pick the top-K terminals from the final beam. Ranking key is the
    # same one we used for the historical ``best`` return: fewest
    # leftover parts wins, then fewest sheets, then highest packed area.
    # Two terminals that produce *identical sheet tuples* are collapsed
    # to one so rank=1..K-1 don't waste their slot on a duplicate of
    # rank=0.
    ranked = sorted(beam, key=lambda s: (len(s.remaining), len(s.sheets), -s.area))
    distinct: list[_State] = []
    seen_sheets: set[tuple[tuple[Placement, ...], ...]] = set()
    for state in ranked:
        if state.sheets in seen_sheets:
            continue
        seen_sheets.add(state.sheets)
        distinct.append(state)
        if len(distinct) >= RANK_VARIANTS:
            break

    if not distinct:
        # No part of this stock got packed at all (e.g. all parts too
        # big). Emit a single empty-terminal so callers can still index
        # by rank without crashing.
        distinct = [initial]

    # Right-pad with the best terminal so indexing by rank is total.
    while len(distinct) < RANK_VARIANTS:
        distinct.append(distinct[0])

    terminals: list[tuple[list[Sheet], list[PartInstance]]] = []
    for state in distinct:
        sheets = [
            Sheet(
                stock_id=stock_id,
                index=i,
                length=usable_length,
                width=usable_width,
                placements=p,
                trim_edge=trim,
            )
            for i, p in enumerate(state.sheets)
        ]
        terminals.append((sheets, list(state.remaining)))
    return terminals


@dataclass(frozen=True)
class _State:
    """A partial beam-search solution."""

    remaining: tuple[PartInstance, ...]
    sheets: tuple[tuple[Placement, ...], ...]
    area: float

    @property
    def score(self) -> tuple[int, float]:
        # Lower is better. Prefer fewer sheets, then more area packed.
        return (len(self.sheets), -self.area)


def _pack_one_sheet(
    parts: list[PartInstance],
    sheet_length: float,
    sheet_width: float,
    kerf: float,
    allow_rotation: bool,
    candidate: _Candidate,
    *,
    respect_grain: bool,
    stock_grain: Grain | None,
) -> tuple[list[Placement], list[PartInstance]]:
    shelves: list[_Shelf] = []
    placements: list[Placement] = []
    leftover: list[PartInstance] = []
    used_y = 0.0

    for inst in parts:
        orientations = _orientations(
            inst,
            allow_rotation,
            sheet_length,
            candidate.orient,
            respect_grain=respect_grain,
            stock_grain=stock_grain,
        )
        if _try_existing_shelves(
            inst, orientations, shelves, sheet_length, kerf, placements, candidate.placement
        ):
            continue
        new_used_y = _try_new_shelf(
            inst,
            orientations,
            shelves,
            used_y,
            sheet_length,
            sheet_width,
            kerf,
            placements,
            candidate.new_shelf,
        )
        if new_used_y is not None:
            used_y = new_used_y
        else:
            leftover.append(inst)

    return placements, leftover


def _orientations(
    inst: PartInstance,
    allow_rotation: bool,
    sheet_length: float,
    strategy: _OrientationStrategy,
    *,
    respect_grain: bool,
    stock_grain: Grain | None,
) -> list[_Orientation]:
    """Return (length, height, rotated) tuples to try, preferred first.

    Dimensions are the part's *actual* size — kerf is accounted for
    in the placement spacing logic, not by inflating each rectangle.
    """
    base: _Orientation = (inst.length, inst.width, False)
    rotated: _Orientation = (inst.width, inst.length, True)
    if respect_grain and inst.grain is not None:
        # Grain lock collapses to a single orientation; the other one is
        # not allowed regardless of allow_rotation / strategy.
        must_rotate = lock_rotation(inst, stock_grain)
        return [rotated] if must_rotate else [base]
    if not allow_rotation or inst.length == inst.width:
        return [base]
    if strategy == "taller":
        return sorted([base, rotated], key=lambda o: -o[1])
    if strategy == "density":
        # Conservative: only flip from the classical "shorter" choice when
        # the *taller* orientation packs strictly more parts per shelf.
        # Catches "4 vertical sides vs 3 horizontal sides" without screwing
        # up braces or 80-cm bottoms (where rotating gives no fit gain).
        fit_base = int(sheet_length // base[0]) if base[0] > 0 else 0
        fit_rotated = int(sheet_length // rotated[0]) if rotated[0] > 0 else 0
        if fit_rotated > fit_base and rotated[1] > base[1]:
            return [rotated, base]
    # Default "shorter": prefer the smaller-height orientation.
    return sorted([base, rotated], key=lambda o: o[1])


def _try_existing_shelves(
    inst: PartInstance,
    orientations: list[_Orientation],
    shelves: list[_Shelf],
    sheet_length: float,
    kerf: float,
    placements: list[Placement],
    policy: _PlacementPolicy,
) -> bool:
    if policy == "first":
        return _place_first_fit(inst, orientations, shelves, sheet_length, kerf, placements)
    return _place_best_width(inst, orientations, shelves, sheet_length, kerf, placements)


def _place_first_fit(
    inst: PartInstance,
    orientations: list[_Orientation],
    shelves: list[_Shelf],
    sheet_length: float,
    kerf: float,
    placements: list[Placement],
) -> bool:
    for w, h, rotated in orientations:
        for shelf in shelves:
            if h <= shelf.height + _EPS and shelf.cursor_x + w <= sheet_length + _EPS:
                _place(inst, shelf, w, h, rotated, kerf, placements)
                return True
    return False


def _place_best_width(
    inst: PartInstance,
    orientations: list[_Orientation],
    shelves: list[_Shelf],
    sheet_length: float,
    kerf: float,
    placements: list[Placement],
) -> bool:
    """Pick the (orientation, shelf) combo leaving the smallest horizontal gap."""
    best: tuple[float, _Shelf, float, float, bool] | None = None
    for w, h, rotated in orientations:
        for shelf in shelves:
            if h <= shelf.height + _EPS and shelf.cursor_x + w <= sheet_length + _EPS:
                gap = sheet_length - shelf.cursor_x - w
                if best is None or gap < best[0]:
                    best = (gap, shelf, w, h, rotated)
    if best is None:
        return False
    _, shelf, w, h, rotated = best
    _place(inst, shelf, w, h, rotated, kerf, placements)
    return True


def _place(
    inst: PartInstance,
    shelf: _Shelf,
    w: float,
    h: float,
    rotated: bool,
    kerf: float,
    placements: list[Placement],
) -> None:
    placements.append(
        Placement(
            instance=inst,
            x=shelf.cursor_x,
            y=shelf.y,
            length=w,
            width=h,
            rotated=rotated,
        )
    )
    # cursor_x tracks where the *next* part would start, with the kerf
    # gap to this placement already reserved. The last part on the shelf
    # never has its trailing kerf consumed — there's no neighbour to cut
    # against.
    shelf.cursor_x += w + kerf


def _try_new_shelf(
    inst: PartInstance,
    orientations: list[_Orientation],
    shelves: list[_Shelf],
    used_y: float,
    sheet_length: float,
    sheet_width: float,
    kerf: float,
    placements: list[Placement],
    preference: _NewShelfPreference,
) -> float | None:
    """Open a new shelf for this part. Returns the new `used_y` or `None`."""
    # `_orientations` already sorts smaller-height first; flip for "taller".
    ordered = orientations if preference == "shorter" else sorted(orientations, key=lambda o: -o[1])
    for w, h, rotated in ordered:
        if w <= sheet_length + _EPS and used_y + h <= sheet_width + _EPS:
            shelves.append(_Shelf(y=used_y, height=h, cursor_x=w + kerf))
            placements.append(
                Placement(
                    instance=inst,
                    x=0.0,
                    y=used_y,
                    length=w,
                    width=h,
                    rotated=rotated,
                )
            )
            # Same kerf-adjusted "next start" model as cursor_x, but for
            # shelves. Last shelf doesn't reserve a trailing kerf.
            return used_y + h + kerf
    return None


def _warn_unsupported(options: Options) -> None:
    # Tier 1 covers cost, respect_grain, trim_edge, and kerf. Nothing
    # to warn about at the moment — the hook stays so future options
    # have a single place to land.
    _ = options
