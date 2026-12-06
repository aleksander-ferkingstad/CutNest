[← Back to README](../README.md)

# Parametric Dimensions

Optimize part dimensions within declared tolerances for the selected sheet-count
or stock-cost objective.

## Problem

Dimensions in hobby projects are often soft targets. Cutting at 580 mm depth instead
of 600 mm may reduce sheets used from 3 to 2 with no practical downside. Parameters
express that flexibility explicitly.

## Schema

```toml
[param.depth]
value  = 600   # nominal dimension (mm)
min    = 560   # lower bound (inclusive)
max    = 620   # upper bound (inclusive)
step   = 5     # search step (default 5)

[assembly.cabinet]
quantity = 5
parts = [
    { name = "side panel", length = 720, width = "param.depth", quantity = 2, stock = "plywood-18mm" },
    { name = "shelf",      length = 564, width = "param.depth", quantity = 4, stock = "plywood-18mm" },
]
```

String values in `length`/`width` are resolved to the active param value before
packing. All parts referencing the same param move together.

## Design decisions

**Exhaustive grid search, not Optuna/TPE.** The realistic case is 1–3 soft
dimensions. The full grid is small (e.g. two params at 13 steps = 169 points), so
exhaustive search is exact and deterministic. A TPE sampler is stochastic and adds a
dependency. Grid size is capped (`--param-trials`, default 2000) — a larger grid is a
hard error, not a silent truncation.

**Each trial uses the same PackingSolver engine as a normal run.** Sweep duration
depends on the number of grid points, materials, and solver time budget.

## When to reach for it

Most useful on **low-yield** jobs. When yield is already high, nudging dimensions adds
little. When yield is poor, the parts don't tile at their current dimensions — a few
mm can collapse a whole sheet. With `objective = "cost"`, trials instead prefer
the lowest stock cost after prioritizing placement of all parts.

## Scope

- 1–2 params: typically a manageable exhaustive grid.
- 3 params: fine within the default cap (e.g. 3 × 13 = 2197 → raise `--param-trials`).
- 4+ params: revisit a sampler (Optuna TPE) behind an opt-in flag.
