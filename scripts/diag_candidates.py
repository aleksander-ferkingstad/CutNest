"""Diagnostic: compare each candidate run-to-completion."""

from cutnest.expand import expand
from cutnest.loader import load_project
from cutnest.pack.cuts import _CANDIDATES, _pack_one_sheet

project = load_project("cutlist.toml")
plan = expand(project)
parts = list(plan.by_stock["plywood-18mm"])
stock = project.stock["plywood-18mm"]
kerf = project.options.kerf
allow_rot = project.options.allow_rotation
sheet_area = stock.length * stock.width

print(f"{'candidate':30s}  sheets   yield  per-sheet util")
for c in _CANDIDATES:
    remaining = list(parts)
    sheets = []
    while remaining:
        srt = sorted(remaining, key=c.sort_key)
        placed, leftover = _pack_one_sheet(
            srt, stock.length, stock.width, kerf, allow_rot, c
        )
        if not placed:
            break
        sheets.append(placed)
        remaining = leftover
    if remaining:
        print(f"{c.name:30s}  FAILED ({len(remaining)} unplaced)")
        continue
    utils = [
        round(sum(p.length * p.width for p in s) / sheet_area * 100) for s in sheets
    ]
    total_area = sum(sum(p.length * p.width for p in s) for s in sheets)
    yield_pct = total_area / (len(sheets) * sheet_area) * 100
    print(f"{c.name:30s}  {len(sheets):2d}      {yield_pct:.1f}%   {utils}")
