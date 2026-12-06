[← Back to README](../README.md)

# GUI

For users who don't want to hand-edit TOML, CutNest ships a [Streamlit] front
end that mirrors the project schema as editable grids (stock, parts, banding,
params) plus plain controls for the solver options, and shows the cutting plan
inline — the same figures the PDF uses.

```sh
cutnest-gui                      # opens the app in your browser (new project)
cutnest-gui path/to/project.toml # opens that file and auto-saves edits back to it
cutnest-gui --online             # browser-based file handling for remote use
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

- **Load:** upload or drag a `.toml` into **Upload a TOML project**, or launch
  with a path. There is no native open-file picker.
- **Save:** directly below the upload control, enter an absolute `.toml` path
  in **Save to**, then click **Save**. This path is on the machine running
  CutNest, not necessarily the browser's machine. Uploading does not reveal
  the original path and never enables auto-save by itself.
- **Auto-save:** after a successful Save, subsequent edits are written to
  that destination automatically. Launching with a project path still saves
  edits in place. Loading never rewrites the source; edits preserve unedited
  fields and comments. If the file changes externally, CutNest reports a
  conflict instead of overwriting it. Uploading another project clears the
  save destination until you save that project explicitly.
- **Remote use:** `--online` uses a separate browser
  picker. In browsers supporting the File System Access API, grant write
  permission to save back to the chosen file. Otherwise, upload a project and
  download an edited copy. Browser file access requires a secure context
  (HTTPS or localhost); the server never receives the client's file path.
  `--online` does not expose the server on a network or provide authentication.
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
  Check **Exclude** in the assembly overview to leave an assembly out of the
  plan without deleting it; uncheck to include it again. The column has
  explanatory help, and its selection is saved with the project.
- Sheets and offcuts with the same material name and thickness share one pool.
  For each material, choose the full-sheet stock to buy when inventory runs
  short; no universal sheet size is assumed.
- Solver settings start collapsed near the top; expand **Solver options** to
  change them. Each control explains its purpose. Minimizing cost can choose
  more sheets if they cost less than the fewest-sheet layout. The reported
  stock cost includes all sheets used, including those on hand.
- Marking an assembly as a prototype automatically packs one copy on the front
  sheets. *First sheets* chooses whether those sheets are topped up with other
  parts or hold prototype parts only. Free cutting and material groups with
  grained parts and differing stock-grain directions currently keep front
  sheets prototype-only even when filling is selected.
- Parts without grain may rotate; a part with grain follows its stock's grain.
  The solver uses an automatic time budget unless the project specifies a
  positive `deep_budget`. If a free-cut material group places no parts with the
  automatic budget, it retries once with a longer, capped budget; explicit
  budgets are not raised. Repeatable settings are optional and off by default.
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
  per-sheet **DXF** (zipped). CSV dimensions and coordinates retain fractional
  values in the project's units. PDF and GUI cutting dimensions show up to six
  decimal places; PDF sheets list the kerf and any extra part spacing.
- **Find simplest settings** compares two/three main stages and the permitted
  first-cut directions, with eight samples each (at most 48 trials). It retains
  the selected material objective and never trades away material use. At
  equal material use it prefers fewer estimated repeat-stop settings, then
  cuts and more concentrated leftovers; fewer stages break otherwise equal
  ties. At the best material use, a layout is dominated if another has no more
  settings or cuts and is strictly better on at least one. The default picks
  the fewest estimated settings among the non-dominated layouts; it can need
  more cuts. **Compared cutlist** lets you display/export the fewest-settings,
  fewest-cuts or current-setting baseline layout, collapsing identical choices.
  The baseline is offered only when it has the same best material use.
  The displayed plan and all exports follow that selection, but
  **Apply these settings** is required to save its
  stage limit and first-cut direction. This bounded search can take longer than
  Optimize and is not a proof of global optimality.
- **Estimated settings** counts distinct dimensions by cut direction, not
  actual tool adjustments. The **Repeat-stop reference** lists dimensions and
  sheet/part-copy references so matching pieces can be batched where practical.
  Prepare the required blanks first: some references are parts inside a larger
  blank. This is an inferred index, not a verified cutting sequence.
  The index distinguishes one-off from repeated slice dimensions; one-off
  intermediate blanks still need measuring and remain in the settings count.
  **Inferred span is not a stop setting**: it can include kerf, gaps or an
  intermediate blank (e.g. 83 mm can reference an 80 mm part plus 3 mm kerf).
  Bracketed references give actual part cut sizes in native orientation; the
  per-sheet dimensions show their rotated orientation. Leftover comparisons
  include area and sizes, not just piece counts. Effective cost is optional
  offcut accounting, not guaranteed savings or future reuse.
  The PDF includes a readable small-part dimension reference for parts narrower
  than 100 mm, preserving their sheet/copy references and drawn orientation.
- Yield always means part area divided by usable sheet area after edge trim.
  Leftover quality is separate: largest substantial rectangle, substantial
  piece count and an estimated area balance (parts, substantial leftovers,
  narrow leftovers, cutting gaps/slivers). “Substantial” uses a visible 100 mm
  minimum short side when the optional accounting minimum is zero, otherwise
  that positive minimum. It does not promise future reuse. Optional offcut
  bounds only filter accounting; they do not drive leftover consolidation.

If available inventory is insufficient, CutNest plans additional full sheets
and displays a warning with the number needed for each stock. The stock cards
show used / available, such as `6/4`. Reclaimed offcuts remain limited to the
quantity on hand; extra offcuts are never invented.

The GUI needs the same PackingSolver binary the CLI uses — see [Install](install.md).

[Streamlit]: https://streamlit.io/
