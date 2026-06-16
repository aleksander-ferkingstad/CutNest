# Plan: Sequential Assembly Packing

Pack parts so each assembly can be fully cut and assembled before moving to the next.

## Problem

The default optimizer packs all parts for all assemblies together for best yield.
This means you cut every sheet before assembling anything. A mistake in a dimension
or technique only surfaces after all cutting is done — potentially wasting an entire
job.

A sequential workflow (cut assembly A → assemble A → cut assembly B → assemble B)
lets errors surface early. Today there is no way to request this layout.

## Behaviour

With `objective = "sequential"`, the packer processes each individual assembly
copy as its own batch, in declaration order:

1. Pack all parts for copy 0 of assembly A onto as few sheets as possible.
2. Pack all parts for copy 1 of assembly A onto new sheets.
3. … repeat for all N copies of A …
4. Pack all parts for copy 0 of assembly B, and so on.

Workflow: cut copy 0 → assemble it → cut copy 1 → assemble it → …

Sheet count will be equal to or higher than the global optimum. The trade is
workflow safety for yield.

### Possible future extension: interleave mode

An optional `interleave = true` flag could round-robin across assembly types
(copy 0 of A, copy 0 of B, copy 0 of C, then copy 1 of A, …). Useful when
assemblies are sub-components of a larger unit (e.g. separate "carcass" and
"drawer" assemblies for the same cabinet) and you want one complete unit cut
before moving on. Not implemented yet — the simpler approach is to define the
parts as a single assembly in the TOML.

## Implementation

**Model**: extend `Objective` literal:

```python
Objective = Literal["ease", "yield", "sequential"]
```

**Packer**: new strategy `SequentialStrategy` in `pack/sequential.py`.

```python
def solve(plan: Plan, options: Options) -> Solution:
    sheets = []
    offcuts: list[Offcut] = []
    for assembly_id, instances in group_by_assembly(plan):
        sub_plan = Plan(instances, plan.stocks, ...)
        sol = best_guillotine(sub_plan, options, seed_offcuts=offcuts)
        sheets.extend(sol.sheets)
        offcuts = collect_offcuts(sol)
    return Solution(sheets)
```

`best_guillotine` runs the existing `cuts`/`colgen` strategies on the sub-plan.
Offcuts from completed assemblies are injected as partial sheets for the next batch.

**Registry**: add `SequentialStrategy` to `pool_for` when `objective == "sequential"`.
The strategy is guillotine-only for now; `cut_method = "free"` with `sequential`
raises a clear error.

**CLI / rendering**: PDF sheet groups labelled by assembly. CLI summary shows
per-assembly sheet ranges.

## TOML usage

```toml
[options]
objective  = "sequential"
cut_method = "guillotine"
```

Or via CLI: `cutnest --objective sequential project.toml`

## Notes

- Assembly order = declaration order in the TOML file. No additional ordering key needed.
- Works naturally with `quantity` on the assembly — all N copies of assembly A are
  cut together before moving to B.
- Offcut reuse between assembly batches is best-effort; it will not match the global
  optimum but recovers most of the obvious waste.
- `--test-fit` (single prototype per assembly) is orthogonal and still works.
