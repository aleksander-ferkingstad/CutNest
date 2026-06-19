[← Back to README](../README.md)

# Parametric Dimensions

Optimize part dimensions within declared tolerances to improve sheet yield.

## Problem

Dimensions in hobby projects are often soft targets. Cutting at 580 mm depth instead
of 600 mm may reduce sheets used from 3 to 2 with no practical downside. Today there
is no way to express this flexibility.

## Schema

```toml
[param.depth]
value  = 600   # nominal dimension (mm)
min    = 560   # lower bound (inclusive)
max    = 620   # upper bound (inclusive)
step   = 5     # search step (default 5)

[assembly.cabinet]
stock = "plywood-18mm"
quantity = 5
parts = [
    { name = "side panel", length = 720, width = "param.depth", quantity = 2 },
    { name = "shelf",      length = 564, width = "param.depth", quantity = 4 },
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

**Each trial uses the same PackingSolver engine as a normal run.** PackingSolver
reaches its best in well under a second on typical jobs, so a trial is sub-second and
a 169-point sweep stays well under a minute.

## When to reach for it

Most useful on **low-yield** jobs. When yield is already high, nudging dimensions adds
little. When yield is poor, the parts don't tile at their current dimensions — a few
mm can collapse a whole sheet.

## Scope

- 1–2 params: instant, exhaustive.
- 3 params: fine within the default cap (e.g. 3 × 13 = 2197 → raise `--param-trials`).
- 4+ params: revisit a sampler (Optuna TPE) behind an opt-in flag.
