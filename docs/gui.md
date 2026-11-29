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
  cut, kerf, part spacing, objective, trims, reusable-offcut bounds) with plain
  widgets.
- The **Optimize** button runs the same pack pipeline as the CLI. The **Results**
  tab shows the headline stats (sheets, yield, cost, cuts, reusable scrap),
  a per-stock breakdown and edge-banding BOM, then the cutting plan as a grid of
  per-sheet drawings. Download the plan as **PDF**, the cut list as **CSV**, and
  per-sheet **DXF** (zipped).

The GUI needs the same PackingSolver binary the CLI uses — see [Install](install.md).

## Experimental NiceGUI preview

The NiceGUI desktop preview is separate from the existing Streamlit GUI. In a
development checkout, install the optional dependencies and launch it with:

```sh
uv sync --extra nicegui
uv run --extra nicegui cutnest-gui-nice
uv run --extra nicegui cutnest-gui-nice path/to/project.toml
```

It currently supports opening a valid project, editing the name, converting units,
editing solver settings and parameters,
banding definitions and part edges, assemblies, part oversize, stock, reclaimed
offcuts and part rows, duplicating inventory and parts, and running the normal, test-fit,
prototype-first, and parameter-search modes. The results view can navigate
sheets and export PDF, CSV, or a ZIP of DXFs. Opening a project does not rewrite
it; valid committed edits auto-save, with conflict detection. Invalid drafts
remain in memory and do not overwrite the file. New and Reload ask before
discarding a draft; Save and Save As allow an explicit, conflict-checked
overwrite.

This is not yet a replacement for the Streamlit GUI: many project fields and
workflows from the [functional design](nicegui-fdd.md) are not editable yet,
there is no cancellation or draft recovery, and closing the window loses any
unsaved draft. Desktop packaging and native file dialogs have not yet been
verified on all supported platforms. Use a copy of important projects while
testing.

For browser-based development, `cutnest-gui-nice --browser` prints a local
per-launch access URL. Native file dialogs and exports require the desktop mode.
The preview still requires the appropriate PackingSolver binary.

[Streamlit]: https://streamlit.io/
