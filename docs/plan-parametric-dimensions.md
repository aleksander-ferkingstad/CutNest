# Plan: Parametric Dimensions

Optimize part dimensions within declared tolerances to improve sheet yield.

## Problem

Dimensions in hobby projects are often soft targets. Cutting at 580mm depth instead
of 600mm may reduce sheets used from 3 to 2 with no practical downside. Today there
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
packing. All parts referencing the same param move together — this preserves
structural constraints automatically.

## Implementation (shipped)

**Model** (`model.py`): `Param` model (`value`/`min`/`max`/`step`) with a
`.grid()` sweep that always includes the nominal `value` and the `max`
endpoint. `Project.param: dict[str, Param]`.

**Loader** (`loader.py` + `params.py`): two-pass resolution. `load_raw()`
returns the unresolved TOML dict; `substitute_params()` deep-copies it and
replaces every `"param.<id>"` string with a float (nominal by default, or a
caller-supplied override). `load_project()` resolves to nominal before
Pydantic validation and retains the `[param.*]` definitions on the project.
An unknown `param.*` ref is a `ProjectError`.

**Optimizer** (`params.py`): **exhaustive grid search**, no third-party
dependency.

```python
result = optimize_params(raw, project.param, options, max_trials=...)
# best/nominal Trials, each carrying its resolved Project + Solution
```

Decision — grid, not Optuna/TPE:
- The realistic case is 1–3 soft dimensions. The full grid is small
  (e.g. two params at 13 steps = 169 points), so exhaustive search is *exact*
  and finds the true optimum, not an approximation.
- Deterministic: same project in → same result out (matches the rest of the
  codebase's reproducibility, e.g. the stable colour map). A TPE sampler is
  stochastic.
- Zero dependencies. Optuna can be slotted in later behind a flag if a
  genuine 4+ param case appears; the grid is the right default.

**Speed — the key design point.** Each trial is scored with the *heuristic*
pool only (`cuts`/`waste`/`rect-*`), never the deep engine. So a trial is
sub-second regardless of `--deep-budget`, and a 169-point sweep stays well under
a minute. colgen (if a deep budget is configured) runs **once**, on the winning
dimensions, in the normal solve after the sweep. This is what makes param search
cheap where a 2-minute deep-solve-per-trial sweep would be unusable. Ranking inside a trial is
*placement-first* (`unplaced`, then the objective key) so a degenerate
all-unplaced layout never wins.

**Cap, not silent truncation.** `--param-trials` (default 2000) bounds the
grid. A larger grid is a hard error telling the user to widen a `step`, drop a
param, or raise the cap — coverage is never quietly reduced.

**CLI**: `cutnest -p <project.toml> --optimize-params [--param-trials N]`

Prints the nominal→optimized comparison (per-param change, baseline vs.
optimized sheets and yield), then solves and renders at the winning values.
A normal run (no flag) uses nominal values only — fully opt-in.

## When to reach for it

Most useful on **low-yield** jobs. When yield is already high, the packers find
the last good arrangement and param search adds little. When yield is poor, the
parts simply don't tile at their current dimensions — the packers only reshuffle
a bad fit, while nudging one dimension a few mm can collapse a whole sheet. The
two tools target different root causes of waste and compose cleanly.

## Scope

- 1–2 params: instant, exhaustive.
- 3 params: still fine within the default cap (e.g. 3 × 13 = 2197 → raise
  `--param-trials` or widen a step).
- 4+ params: revisit a sampler (Optuna TPE) behind an opt-in flag.
