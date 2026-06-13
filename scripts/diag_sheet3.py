"""Diagnostic: simulate sheets 1+2 from the standard solve, then explore sheet 3."""

from collections import Counter

from cutnest.expand import expand
from cutnest.loader import load_project
from cutnest.pack.cuts import _CANDIDATES, _pack_one_sheet


def fmt_parts(placements):
    counts = Counter(
        (p.instance.part_name, round(p.length), round(p.width)) for p in placements
    )
    return ", ".join(
        f"{c}x{n} {length}x{width}" for (n, length, width), c in sorted(counts.items())
    )


def main():
    project = load_project("cutlist.toml")
    plan = expand(project)
    parts = list(plan.by_stock["plywood-18mm"])
    stock = project.stock["plywood-18mm"]
    kerf = project.options.kerf
    allow_rot = project.options.allow_rotation
    sheet_area = stock.length * stock.width

    # Use max-dim/best/short to pack sheets 1 and 2 (consistent across candidates)
    base_cand = _CANDIDATES[1]  # max-dim/best/short
    remaining = list(parts)
    print("Simulating sheets 1, 2 with max-dim/best/short")
    for n in range(2):
        srt = sorted(remaining, key=base_cand.sort_key)
        placed, leftover = _pack_one_sheet(
            srt, stock.length, stock.width, kerf, allow_rot, base_cand
        )
        util = sum(p.length * p.width for p in placed) / sheet_area * 100
        print(f"  sheet {n + 1}: {len(placed)} parts, {util:.1f}%  {fmt_parts(placed)}")
        remaining = leftover

    print()
    print(f"After sheets 1, 2: {len(remaining)} parts remaining")
    counts = Counter((p.part_name, round(p.length), round(p.width)) for p in remaining)
    for (n, length, width), c in sorted(counts.items()):
        print(f"  {c:3d}x  {n:15s} {length}x{width}")

    print("\n--- Trying each candidate for sheet 3 ---")
    for c in _CANDIDATES:
        srt = sorted(remaining, key=c.sort_key)
        placed, leftover = _pack_one_sheet(
            srt, stock.length, stock.width, kerf, allow_rot, c
        )
        util = sum(p.length * p.width for p in placed) / sheet_area * 100
        print(f"  {c.name:30s}: {len(placed):3d} parts, {util:.1f}%")
        print(f"      sheet3: {fmt_parts(placed)}")
        leftover_counts = Counter(
            (p.part_name, round(p.length), round(p.width)) for p in leftover
        )
        leftover_str = ", ".join(f"{c}x{n}" for (n, _, _), c in sorted(leftover_counts.items()))
        print(f"      after: {leftover_str}")

    print("\n--- Following length/best/short to completion ---")
    cand = next(c for c in _CANDIDATES if c.name == "length/best/short")
    rem = list(remaining)
    sheet_no = 3
    while rem:
        srt = sorted(rem, key=cand.sort_key)
        placed, leftover = _pack_one_sheet(
            srt, stock.length, stock.width, kerf, allow_rot, cand
        )
        if not placed:
            print(f"  sheet {sheet_no}: STUCK with {len(rem)} parts")
            break
        util = sum(p.length * p.width for p in placed) / sheet_area * 100
        print(f"  sheet {sheet_no}: {len(placed):3d} parts, {util:.1f}%  {fmt_parts(placed)}")
        rem = leftover
        sheet_no += 1
    print(f"  total sheets including 1,2: {sheet_no - 1}")


if __name__ == "__main__":
    main()
