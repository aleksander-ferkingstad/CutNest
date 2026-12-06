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
  unknown) require an explicit save path or offer a download instead. The
  original path cannot be inferred from a browser upload. Edits preserve
  unedited project fields and comments. If the file changes externally,
  auto-save reports a conflict rather than overwriting it. Choosing a different
  existing file as the save location is refused.
- **Units:** a millimetres / inches toggle. Dimensions you type are converted
  for display and normalised to mm for solving, so the underlying project — and
  the saved TOML — stay consistent with the CLI.
- Edit stock, reclaimed offcuts, assemblies & parts, edge-banding, and
  `[param.*]` rows in spreadsheet-style grids — add a row at the bottom, tick
  the 🗑 column to delete one. Set the solver options (cut method, stages, first
  cut, kerf, part spacing, objective, fewer-cuts preference, trims,
  reusable-offcut bounds) with plain widgets.
- Each part picks its material from a dropdown of the stock materials (a new row
  copies the previous row's material) and sets its own grain and banding. All
  assemblies have their own visible parts section and **⧉ Duplicate** button.
- Sheets and offcuts with the same material name and thickness share one pool.
  For each material, choose the full-sheet stock to buy when inventory runs
  short; no universal sheet size is assumed.
- Solver settings appear at the top; each control explains its purpose. Minimizing
  cost can choose more sheets if they cost less than the fewest-sheet layout.
  The reported stock cost includes all sheets used, including those on hand.
- Marking an assembly as a prototype automatically packs one copy on the front
  sheets. *First sheets* chooses whether those sheets are topped up with other
  parts or hold prototype parts only.
- Parts without grain may rotate; a part with grain follows its stock's grain.
  The solver uses an automatic time budget unless the project specifies
  `deep_budget`. Repeatable settings are optional and off by default.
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

If available inventory is insufficient, CutNest plans additional full sheets
and displays a warning with the number needed for each stock. The stock cards
show used / available, such as `6/4`. Reclaimed offcuts remain limited to the
quantity on hand; extra offcuts are never invented.

The GUI needs the same PackingSolver binary the CLI uses — see [Install](install.md).

[Streamlit]: https://streamlit.io/
