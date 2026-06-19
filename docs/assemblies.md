[← Back to README](../README.md)

# Assemblies & prototype workflows

Most cut-list optimizers treat every part as independent and pack them all
together to minimize waste. That's optimal on paper, but in a small shop it means
you have to cut every sheet before you can assemble anything — and if you got a
dimension wrong, you've wasted a lot of material.

CutNest groups parts into **assemblies** (e.g. one cabinet carcass). You then
declare how many of each assembly you want to build. This unlocks a few less
common workflows aimed at prototyping and incremental builds.

## `--test-fit`

A CLI flag, not an optimizer. Lays out exactly *one* of each target assembly so
you can cut and assemble a single prototype to validate the design before
committing the full run. Pairs with any optimizer.

> Example: you're planning 8 kitchen cabinets but want to build one first and
> make sure the design is good before cutting the rest.

## `--prototype`

Packs one full copy of each `prototype = true` assembly onto the front sheets, so
the shop can cut and assemble a single unit before committing the full run, then
densely fills the rest of the sheets after it. Mark an assembly as a prototype in
the project file:

```toml
[assembly.60cm-cabinet]
stock     = "plywood"
quantity  = 8
prototype = true        # one copy goes on the front sheets first
parts = [ # ...
]
```

See [Project file](project-file.md) for the full schema and [CLI](cli.md) for the
flags.
