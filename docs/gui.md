[← Back to README](../README.md)

# GUI

For users who don't want to hand-edit TOML, CutNest ships a [Streamlit] front
end that mirrors the project schema as editable grids (stock, parts, banding,
params) plus plain controls for the solver options, and shows the cutting plan
inline — the same figures the PDF uses.

```sh
cutnest-gui                      # opens the app in your browser (new project)
cutnest-gui path/to/project.toml # opens that file and auto-saves edits back to it
```

<!--
  PLACEHOLDER IMAGE — images/gui-overview.png
  A full-window screenshot of the running GUI: the editable stock/parts grids on
  the left or top, solver-option controls, and the rendered cutting plan inline.
-->
<p align="center">
  <img src="images/gui-overview.png" alt="CutNest GUI: editable grids plus the inline cutting plan" width="90%">
</p>

## What it does

- **Open** a `.toml` by dropping it on the uploader (or launch with a path).
  Files round-trip with the `cutnest` CLI.
- **Auto-save:** when launched with a path, every edit is written straight back
  to that file — no Save button. Opening a file never rewrites it; only your
  edits are saved. Projects opened via the browser uploader (whose disk path is
  unknown) offer a download or a "save to path" field instead.
- **Units:** a millimetres / inches toggle. Dimensions you type are converted
  for display and normalised to mm for solving, so the underlying project — and
  the saved TOML — stay consistent with the CLI.
- Edit stock, reclaimed offcuts, assemblies & parts, edge-banding, and
  `[param.*]` rows in spreadsheet-style grids — add a row at the bottom, tick
  the 🗑 column to delete one. Set the solver options (cut method, stages, first
  cut, kerf, part spacing, objective, fewer-cuts preference, trims,
  reusable-offcut bounds) with plain widgets.
- Each part picks its material from a dropdown of the stock materials (a new row
  copies the previous row's material) and sets its own grain and banding. Under
  the parts grid, *Set material for all parts* changes a whole assembly at once,
  and **⧉ Duplicate** copies the selected assembly.
- *Prototype first* packs one copy of each prototype assembly on the front
  sheets. *Prototype all assemblies* ignores the per-assembly flag, and *First
  sheets* chooses whether those sheets are topped up with other parts or hold
  prototype parts only.
- The **Optimize** button runs the same pack pipeline as the CLI. The **Results**
  tab shows the headline stats (sheets, yield, cost, cuts, reusable scrap),
  including a card for sheets used by each stock and thickness, with sheet
  dimensions and reclaimed offcuts labelled,
  a per-stock breakdown and edge-banding BOM, then the cutting plan as a grid of
  per-sheet vector drawings. Each sheet has a **Part dimensions** table keyed
  to the drawing labels, with assembly/copy, quantity, and readable horizontal
  (top edge) and vertical (left edge) cut sizes in the project's units.
  Sizes follow the drawn orientation, including rotated parts, and include
  oversize and edge-banding allowances. Download a **Sheet SVG** to zoom
  without pixelation. Download the plan as **PDF**, the cut list as **CSV**, and
  per-sheet **DXF** (zipped).

The GUI needs the same PackingSolver binary the CLI uses — see [Install](install.md).

[Streamlit]: https://streamlit.io/
