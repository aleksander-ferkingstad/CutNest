"""Prototype: beam search over candidate-per-sheet decisions."""

from __future__ import annotations

from dataclasses import dataclass

from cutnest.expand import PartInstance, expand
from cutnest.loader import load_project
from cutnest.pack.base import Placement
from cutnest.pack.cuts import _CANDIDATES, _pack_one_sheet


@dataclass(frozen=True)
class _State:
    remaining: tuple[PartInstance, ...]
    sheets: tuple[tuple[Placement, ...], ...]
    area: float

    @property
    def score(self) -> tuple[int, float]:
        return (len(self.sheets), -self.area)


def beam_pack(
    instances, sheet_length, sheet_width, kerf, allow_rotation, available, beam_width
):
    initial = _State(remaining=tuple(instances), sheets=(), area=0.0)
    beam = [initial]

    iteration = 0
    while True:
        iteration += 1
        next_beam: list[_State] = []
        any_expanded = False
        for state in beam:
            if not state.remaining or len(state.sheets) >= available:
                next_beam.append(state)
                continue
            expanded = False
            for cand in _CANDIDATES:
                sorted_parts = sorted(state.remaining, key=cand.sort_key)
                placed, leftover = _pack_one_sheet(
                    sorted_parts, sheet_length, sheet_width, kerf, allow_rotation, cand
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
                next_beam.append(state)

        # Dedupe equivalent states
        seen = {}
        for s in next_beam:
            key = (s.remaining, len(s.sheets))
            if key not in seen or s.area > seen[key].area:
                seen[key] = s
        next_beam = list(seen.values())

        next_beam.sort(key=lambda s: s.score)
        beam = next_beam[:beam_width]

        if not any_expanded:
            break

    best = min(beam, key=lambda s: (len(s.remaining), len(s.sheets), -s.area))
    return best, iteration


def main():
    project = load_project("cutlist.toml")
    plan = expand(project)
    parts = list(plan.by_stock["plywood-18mm"])
    stock = project.stock["plywood-18mm"]
    sheet_area = stock.length * stock.width
    print(f"parts={len(parts)} sheet_area={sheet_area / 1e6:.3f} m^2")
    print()
    for bw in [1, 4, 8, 16, 32, 64, 128]:
        best, iters = beam_pack(
            parts,
            stock.length,
            stock.width,
            project.options.kerf,
            project.options.allow_rotation,
            stock.quantity,
            beam_width=bw,
        )
        utils = [
            round(sum(p.length * p.width for p in s) / sheet_area * 100)
            for s in best.sheets
        ]
        yield_pct = sum(utils) / len(utils) if utils else 0
        print(
            f"beam={bw:3d}  iters={iters:2d}  sheets={len(best.sheets):2d}  "
            f"remaining={len(best.remaining):2d}  yield={yield_pct:.1f}%  utils={utils}"
        )


if __name__ == "__main__":
    main()
