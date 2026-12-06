[← Back to README](../README.md)

# Assemblies & prototype workflows

Most cut-list optimizers treat every part as independent and pack them all
together to minimize waste. That's optimal on paper, but in a small shop it means
you have to cut every sheet before you can assemble anything — and if you got a
dimension wrong, you've wasted a lot of material.

CutNest groups parts into **assemblies** (e.g. one cabinet carcass). You then
declare how many of each assembly you want to build. This unlocks a few less
common workflows aimed at prototyping and incremental builds.

## Choosing assemblies for a plan

Each assembly is included by default. In the GUI, check **Exclude** to keep
the assembly and its parts saved and editable while leaving them out of the
cutting plan. The checkbox's help explains this behavior. Uncheck it to include
the assembly again. At least one assembly must be included to optimize.

The choice is saved in the project file as `enabled = false` for an excluded
assembly; the CLI also omits it. Set `enabled = true` or remove the field to
include it again.

## Prototyping marked assemblies

Packs one full copy of each `prototype = true` assembly onto the front sheets, so
the shop can cut and assemble a single unit before committing the full run, then
packs the rest of the job after it. This happens automatically when an
assembly is marked as a prototype in the project file or GUI:

```toml
[assembly.60cm-cabinet]
quantity  = 8
prototype = true        # one copy goes on the front sheets first
parts = [
    { name = "side panel", length = 720, width = 560, quantity = 2, stock = "plywood" },
    # ...
]
```

> Example: you're planning 8 kitchen cabinets but want to build one first and
> make sure the design is good before cutting the rest.

Two options shape the prototype run:

- `--prototype-all` prototypes every included assembly, ignoring the `prototype` flags.
- By default the front sheets are topped up with other parts to save material.
  `--no-prototype-fill` keeps them to prototype parts only, so cutting just those
  sheets gives one test build of each prototype assembly and nothing else.

Free cutting, or any material group containing grained parts and stock with
differing grain directions, currently keeps all front sheets prototype-only
even when filling is selected. Otherwise, for each material, the optimizer
compares filled and prototype-only plans; it keeps the latter if filling would
worsen the selected material objective. With repeatable settings enabled,
equally material-efficient candidates also consider inferred cutting effort.

`--prototype-all --no-prototype-fill` therefore lays out one of each assembly
on its own sheets, followed by the rest of the job. The GUI's **First sheets**
setting controls filling; mark each desired assembly individually. The older
`--prototype` flag remains accepted but is no longer needed.

See [Project file](project-file.md) for the full schema and [CLI](cli.md) for the
flags.
