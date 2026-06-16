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

## Implementation

**Loader**: two-pass resolution — parse `[param.*]` blocks, substitute string
refs in parts before Pydantic validation. Unresolved refs are a schema error.

**Optimizer** (`cutnest[params]` optional extra, requires `optuna`):

```python
import optuna

def objective(trial):
    values = {
        name: trial.suggest_int(name, p.min, p.max, step=p.step)
        for name, p in project.params.items()
    }
    resolved = substitute_params(project, values)
    plan = expand(resolved)
    sol = best_strategy(plan, resolved.options)
    # primary: sheets used; secondary: total waste area
    return sol.sheets_used, sol.total_waste_area

study = optuna.create_study(directions=["minimize", "minimize"])
study.optimize(objective, n_trials=100)
```

Multi-objective (Pareto) handles the case where fewer sheets trades against
more waste. Best solution on the Pareto front is selected by sheets used first,
then waste.

**CLI**: `cutnest --optimize-params [--trials N] <project.toml>`

Runs param search, prints the winning param values and the improvement vs nominal,
then runs and renders the final layout at those values. Normal `cutnest` run
(without flag) uses nominal values only — param optimization is fully opt-in.

## Scope

- 1–2 params: fast, Optuna adds no real value over grid — still use it for API
  consistency and future-proofing.
- 3+ params: Optuna's TPE earns its keep.
- Cap recommended at 4 params; document the scaling.

## Dependencies

`optuna` as optional extra: `pip install cutnest[params]`. Import-guarded so
the rest of the tool works without it.
