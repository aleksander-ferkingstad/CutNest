<h1 align="center">CutNest</h1>

<p align="center"><b>Cut-list optimizer for plywood and other sheet goods.</b></p>

CutNest packs the parts you need onto the sheet stock you have, using as little
material as possible, and gives you a shop-ready cutting plan as PDF, CSV, and
per-sheet DXF — for track saws, panel saws, and CNC routers alike.

<!--
  PLACEHOLDER IMAGE — docs/images/hero.png
  Hero shot: the GUI with a solved plan on screen, or a page of the generated
  PDF cutting plan. Whichever reads best at a glance.
-->
<p align="center">
  <img src="docs/images/hero.png" alt="A solved CutNest cutting plan" width="90%">
</p>

## Features

- **Two cutting modes** — guillotine for track/table/panel saws (edge-to-edge
  cuts, 2- or 3-stage, selectable first-cut direction) and free nesting for CNC
  routers, lasers, and waterjets.
- **Minimizes sheets or cost** — optimize for the fewest sheets or the cheapest
  stock spend, powered by the SOTA [PackingSolver][ps] tree-search engine.
- **Kerf & spacing aware** — separate blade kerf from part-to-part clearance.
- **Grain & rotation** — lock parts to grain direction, or let the packer rotate
  freely for the best yield.
- **Mixed stock & materials** — multiple sheet sizes, per-part material
  overrides, and per-sheet pricing.
- **Edge banding** — thickness-correct (parts are cut undersize to finish
  on-dimension), with a banding bill of materials.
- **Offcut reuse** — tracks reusable scrap and feeds reclaimed offcuts back in as
  free input stock.
- **Assemblies & prototyping** — group parts into assemblies (a cabinet, a
  drawer) and cut a prototype of each before committing the full run.
- **Parametric dimensions** — give a dimension a tolerance and let CutNest tune
  it for better yield.
- **mm or inch input** — including fractional inches like `23 1/2`.
- **Shop-ready output** — multi-page PDF plan (with grain arrows + banding
  marks), per-part CSV, and CAM-ready per-sheet DXF.
- **GUI or CLI** — a point-and-click app or a scriptable command line; both
  round-trip the same TOML project.

## Quick start

**1. Install** — needs [uv](https://docs.astral.sh/uv/):

```sh
uv tool install git+https://github.com/aleksander-ferkingstad/CutNest.git
```

Puts the `cutnest` and `cutnest-gui` commands on your `PATH`. Not on PyPI yet.
Other install methods and building the solver engine: **[Install & engine](docs/install.md)**.

**2. Launch the GUI** in your browser:

```sh
cutnest-gui
```

Add your sheet stock and parts in the editable grids, hit **Optimize**, and
download the cutting plan as PDF, the cut list as CSV, and per-sheet DXF. No
files to hand-write. More: **[GUI](docs/gui.md)**.

**3. Or use the CLI** — a whole project is one TOML file:

```sh
cutnest -p demo.toml -o demo.pdf
```

See the **[project file format](docs/project-file.md)** for the TOML, and the
**[CLI](docs/cli.md)** for every flag and the CSV/DXF exports.

## Docs

| Topic | |
| ----- | --- |
| **[Install & engine](docs/install.md)** | Install options, the PackingSolver binary, development setup. |
| **[Project file](docs/project-file.md)** | The `cutlist.toml` format: stock, assemblies, options, grain, validation. |
| **[CLI](docs/cli.md)** | Every flag, plus the CSV and DXF exports. |
| **[GUI](docs/gui.md)** | The point-and-click Streamlit front end. |
| **[Assemblies & prototypes](docs/assemblies.md)** | The `--prototype` workflow. |
| **[Optimizer architecture](docs/optimizer-architecture.md)** | How the pack pipeline works. |
| **[Optimizer worklog](docs/optimizer-worklog.md)** | Experiments and decisions for manual-cutting ("less work") optimization. |
| **[Parametric dimensions](docs/plan-parametric-dimensions.md)** | Tune soft dimensions for fewer sheets. |
| **[Packaging / wheels](docs/packaging-wheels.md)** | How prebuilt wheels bundle the engine. |

## License

MIT — see [LICENSE](LICENSE).

[ps]: https://github.com/fontanf/packingsolver
