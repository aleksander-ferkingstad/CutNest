[← Back to README](../README.md)

# NiceGUI functional design

**Status:** implementation started. An experimental parallel desktop preview
supports a subset of editing, solving, and exports; it has not passed the
feasibility and feature-parity gates below.
The preview reports parameter-search progress and compares nominal and selected
values. Optimization failures, including unexpected worker errors, remain
visible until the inputs or run settings change. Applying selected values
requires confirmation and leaves the previous result stale when the project
changes. The grid can be checked before running;
obviously over-cap axes are rejected before allocating their candidate lists.
The results view also reports stock use, unplaced parts, banding, cost and
cut-tree metrics where available; cut-tree analysis runs outside the UI thread.
Stock, offcut, parameter, and banding IDs can be renamed; parameter references
and part-edge banding assignments follow their renamed definitions.
Parts can be imported from UTF-8 CSV files or pasted tab-separated tables.
The preview maps columns and checks each row before an explicit import.
Project-section links provide shortcuts through the editor. Grid edits are
committed before pointer and keyboard focus actions leave the active cell.
Duplicating stock, offcuts, and parts captures the selection with the action,
without waiting for a separate client request before refreshing. Browser
regressions cover these actions, New, Reload, and assembly switching. The TOML
editor refuses to apply an outdated snapshot if another edit arrives while it
is open. New, Open, Reload, and recovery restoration offer Save / Resolve,
Discard, or Cancel for unsaved drafts; unsuccessful saves leave the draft in
place. Native closing, disconnects, and other asynchronous refresh paths still
need separate safety verification.
Committed unsaved edits are kept in local recovery snapshots when possible,
with private directory and file permissions on POSIX; failures are reported in
the save status. The recovery dialog identifies
the source and time and asks before restoring a draft as an unsaved copy or
discarding it. Unreadable records are reported individually so healthy drafts
remain accessible; malformed filenames must be inspected manually. Active
drafts are locked against other windows, and snapshots are
removed after a successful save or explicit replacement. An edit still active in
an input or grid is not necessarily captured. Recovery does not provide the
planned native close confirmation, and Windows locking and permissions have not
been verified.
On macOS, both real PackingSolver modes, parameter search, and PDF/CSV/DXF
exports have been smoke-tested; the isolated repository suite passed with those
binaries. CI also exercises document, recovery, and GUI workflows on macOS and
Windows without a native window. Native close safety and cross-platform desktop
gates remain open.

## 1. Purpose and boundaries

Build a desktop-window CutNest GUI in NiceGUI, alongside the existing
Streamlit GUI. The new GUI should cover the existing GUI and all applicable
`cutnest` project-editing, solving, reporting, and export capabilities. The
existing CLI, TOML format, solver engines, and Streamlit GUI remain supported
and unchanged in behavior during development.

The GUI is for one person working on local projects, normally offline. Initial
delivery uses a desktop window backed by a loopback-only local server; a
standalone installer is a separate packaging milestone. The program must not
silently fall back to a browser if the window cannot start.

Not initial product features: remote or multi-user hosting, collaboration,
cloud sync, accounts, arbitrary shape nesting, manual layout editing,
automatically creating CNC toolpaths, or a replacement for the developer
benchmark/diff utilities. These exclusions do not limit supported project or
solver features.

## 2. Product principles

1. Never silently lose project information or overwrite an external change.
2. Make it obvious which project and input revision produced a cutting plan.
3. Keep the common workflow simple, but expose the full project model.
4. Reuse the same domain rules, solver pipeline, and exporters as the CLI.
5. Keep the application responsive during expensive work and report failures.
6. Preserve keyboard accessibility and make units explicit everywhere.

## 3. Application layout and navigation

The primary navigation is **Project**, **Optimize**, and **Results**:

- **Project:** name, units, stock, reclaimed offcuts, assemblies and parts,
  banding catalog, parameters, and solver settings. Common sections are visible;
  advanced fields are discoverable without being required for a simple job.
- **Optimize:** validation summary, run mode, optional parameter search, trial
  cap, and a clear action to start or cancel a run.
- **Results:** summary, warnings, sheet viewer, detailed tables, and exports.

The window header always shows the project name, file path or **Unsaved**,
save state, and whether results are current. Switching sections does not
discard edits. Start with a useful sample/new project, clearly marked unsaved;
also offer Open and New.

The UI must work with a keyboard and at a 1280 × 800 window without horizontal
page scrolling; wider tables may scroll inside their own container. Labels,
tooltips, validation, focus, non-color status indicators, and readable contrast
are required. The sheet viewer has a text/table alternative.

## 4. Project lifecycle and saving

### New, open, and close

- **New** creates an in-memory project. It is not written until the user chooses
  a destination with **Save As**.
- **Open** uses a desktop file picker; a launch-time project path is also
  supported. Merely opening a project does not rewrite it.
- Before replacing or closing a project, flush a pending valid auto-save. If
  unsaved or conflicting changes remain, offer **Save/Resolve**, **Discard**,
  or **Cancel**. Do not lose an invalid in-progress edit silently.
- A file that cannot be parsed, validated for editing, or represented safely
  must not be partially loaded over the current document. Explain the problem;
  offer to inspect/copy the original or open it read-only where feasible.

### Auto-save contract

- A project opened from a path, or explicitly saved to one, auto-saves committed
  valid edits after a short debounce. Show **Saving**, **Saved**, **Unsaved**,
  **Conflict**, or **Save failed**, with the path and actionable error detail.
- Incomplete or invalid edits remain visible as an unsaved draft and must not
  overwrite the last valid file. Save automatically once the document is valid
  again. Do not discard other edits while one field is invalid.
- **Save** flushes pending valid changes; **Save As** requires an explicit path
  and overwrite confirmation if the target exists. A newly chosen path is not
  adopted until the write succeeds.
- Serialize to a temporary file in the same directory, flush and atomically
  replace where supported; report failures and retain the prior file and draft.
  Preserve permissions where possible and test platform-specific behavior.
- Track the content fingerprint of the last successful read/write. Detect
  external modification or deletion before saving; pause auto-save and offer
  **Reload** (after handling local changes), **Save As**, or explicit
  **Overwrite** with confirmation. Recheck immediately before replacement;
  document that unrelated programs may still race without a shared lock.
- Two CutNest windows editing the same file must not silently overwrite each
  other. Detect conflicts using the same mechanism; coordinate within the app
  where possible. Do not claim exclusive locking against arbitrary programs.
- An interrupted write must not corrupt the original. If draft recovery is
  implemented, keep it local, clearly identify its source/time, ask before
  restoration, and remove it after successful save or explicit discard.

### Round-trip guarantee

The editable document is the unresolved project, not the normalized solver
model. Preserve parameter references, all supported fields, multiple banding
definitions, part IDs, scalar or per-axis oversize semantics, offcut identity,
and units. Opening and saving without semantic edits must not change behavior.
Preserve comments and unrelated formatting where feasible; verify a
comment-preserving TOML editor in the prototype. If preservation of a file
cannot be guaranteed, offer read-only or Save As with an explicit warning,
never a lossy auto-save.

Unknown or future fields must not be silently discarded. Either preserve them
without changing their meaning or refuse editing/auto-save with an explanation.
Semantic validation for solving still follows the CLI's actual schema.

## 5. Project editor: complete feature inventory

### Project and units

- Edit project name and choose millimetres or inches. Show units in headers,
  fields, results, and export descriptions.
- Accept decimal values, supported fractional inch input, and parameter
  references in part dimensions. Show helpful parse errors at the relevant
  field. Do not reinterpret a fractional inch value as millimetres on a toggle.
- Convert all dimensional fields, including parameter bounds/steps, banding,
  per-axis oversize, kerf, spacing, trims, and both offcut thresholds.
  Maintain canonical precision so repeated unit switches do not alter the
  underlying physical dimensions; persist in the selected project units.

### Stock and reclaimed offcuts

- Add, edit, duplicate, and remove stock: unique ID, material, length, width,
  thickness, available quantity, grain, and optional cost per sheet.
- Add, edit, duplicate, and remove reclaimed offcuts using all fields supported
  by the project schema. Explain that the current model treats them as free,
  limited stock; do not imply an entered cost affects solving when it does not.
- Distinguish material names from stock IDs. Prevent duplicate/colliding stock
  and offcut IDs; changing an ID must not silently remove or merge a row.
- Show available inventory and warn about references affected by removal or
  renaming. Never silently change which material a part uses.

### Assemblies and parts

- Manage assembly ID, default material or compatible material choices,
  quantity, and prototype flag. Make explicit that part quantity is *per
  assembly*. Rename without losing parts, maintaining references.
- Manage part ID when present, name, length, width, quantity, material override,
  grain, optional oversize (scalar or length/width), and a banding choice per
  edge. Support duplicate and delete, and show assembly membership.
- Preserve and expose the model's compatible-material syntax and ordering;
  show current solver semantics without promising fallback behavior beyond
  what the core actually implements.
- Use existing named-axis and rotation/grain rules; explain that length and
  width are axes rather than automatically sorted dimensions.
- Support practical bulk entry, including spreadsheet paste and CSV import with
  preview, column mapping, row-level errors, and explicit commit/cancel.
  Prototype the grid before committing: NiceGUI wraps AG Grid Community, while
  AG Grid's built-in multi-cell clipboard feature is Enterprise. Do not rely on
  an unlicensed feature; evaluate an open alternative or an explicit paste/import
  flow. Preserve active edits when adding rows.
- Reject or explicitly resolve duplicate IDs and invalid references; never
  silently drop an unnamed row or overwrite a duplicate.

### Banding and parameters

- Manage multiple named banding definitions with unique ID, thickness, optional
  name, and cost per linear meter. Associate any supported band with each part
  edge; show finished vs cut dimensions and banding BOM. Warn before deleting
  referenced definitions.
- Manage parameter IDs, nominal value, minimum, maximum, and step. Select or
  enter `param.<id>` in part dimensions. Validate bounds and references;
  renaming/deleting a parameter must not silently break references.

### Solver settings

Expose and explain every supported option: cut method (guillotine/free), cut
stages, first cut, prefer fewer cuts, objective (sheets/cost), kerf, part
spacing, rotation, grain, edge trim, reusable-offcut minimum and optional
maximum, and solver time budget. Preserve legacy options via the existing
migration rules, with visible warnings where relevant.

Explain which options are ignored in a given mode. Cost optimization requires
prices for all applicable stock. Enforce existing solver bounds and time-budget
semantics; do not invent different GUI defaults. Advanced options remain
editable and persist in the project.

## 6. Optimization

### Validation and run modes

Validate incrementally, then validate the whole project before running using the
same normalization, parameter substitution, model validation, and cross-reference
rules as the CLI. Link each error to its field/row where possible; retain the
CLI's full diagnostic if no exact field can be identified. Examples include
missing stock, invalid units/dimensions, oversize parts, bad banding, cost
requirements, and invalid parameter references.

Support normal, **test fit** (one copy of each assembly), and
**prototype-first** (one copy of each marked assembly on front sheets) behavior,
including their combinations as supported by the CLI. Show when
prototype-first has no marked assemblies. These run choices are not silently
written into the project file.

Support both engines, detect the required binary before starting, and explain
installation/recovery when missing. Preserve warnings and clearly distinguish
solver failure from a valid but partially placed solution.

### Parameter optimization

- Offer opt-in parameter search with a configurable maximum number of trials
  (CLI default: 2000). Display the complete grid size before starting, explain
  estimated work, and reject over-cap grids rather than truncating.
- Use the same candidate generation, ranking, objective, time budget,
  test-fit/prototype settings, and final solve semantics as the CLI. Report
  progress by trial where available, including infeasible candidates.
- Show nominal vs selected values and outcomes, including unplaced parts,
  sheets, yield, and cost when available. Clearly identify the dimensions used
  for the displayed solution.
- Do not modify nominal project parameters merely by running a search. Offer
  **Apply selected values** as an explicit edit; it is then auto-saved under
  the usual rules and makes any other result stale. The displayed search result
  remains associated with the exact selected values and original input snapshot.

### Job lifecycle and consistency

- Solving runs outside the UI event loop. Show running, progress when genuinely
  available, completed, failed, and cancelled states; do not fabricate
  percentage progress for an ordinary solver run.
- Each run captures an immutable project snapshot, run options, and revision.
  Editing while a run is active is allowed, but the eventual result is marked
  stale if the current inputs differ. An older or cancelled job must never
  replace a newer result.
- Provide cancellation only when the implementation can stop the job and its
  solver subprocesses reliably. During the prototype, verify cancellation,
  shutdown, resource cleanup, and failure propagation on supported platforms.
  If reliable cancellation is not possible, show that explicitly and do not
  present a misleading Cancel button.
- Do not export a stale plan as current: disable normal export until rerun.
  If historical export is later offered, require explicit acknowledgment and
  identify the snapshot in the UI.

## 7. Results and exports

Show project/run identity, time, run mode, selected parameter values if any,
and current/stale status. Present sheets used, placed and unplaced counts,
yield, purchase and effective cost when calculable, cut count where applicable,
reclaimed stock usage, reusable scrap, largest offcut, and part-fit count using
the same definitions and availability as the CLI. Explain omitted or
unavailable metrics rather than showing fabricated zeros.

Provide:

- Per-stock and per-sheet summaries, and an edge-banding BOM with units and
  costs where available.
- A list of unplaced parts with assembly, quantity, and any *known* cause.
  Do not assert that every unplaced part was too large; inventory or other
  constraints can also matter. Clearly warn on partial solutions.
- A sheet viewer with one selected sheet, previous/next navigation, zoom/fit,
  dimensions, part labels, rotation/grain/banding indications, and a
  corresponding accessible placement table. Start from the existing renderer;
  prototype a selectable SVG viewer only if it preserves geometric accuracy.
  Show cut sequence only where the core provides a trustworthy sequence; do
  not invent one from part outlines.
- Export the same PDF, per-placement CSV (including unplaced rows), and
  per-sheet DXF as the CLI, using desktop destination pickers and overwrite
  confirmation. Indicate DXF units/layers and that DXF is not a toolpath.
  Report individual write failures; do not show success for partial exports.

For incomplete solutions, show a prominent warning and require confirmation
before export. Export exactly the snapshot and solved dimensions displayed.

## 8. Proposed technical design

- Add a separate, clearly named entry point such as `cutnest-gui-nice`; retain
  `cutnest-gui` for Streamlit. Exact naming and dependency packaging are settled
  in the prototype. Both interfaces can open the same TOML files.
- NiceGUI runs locally in desktop/native mode with an ephemeral loopback port,
  no public binding, no remote access, and no automatic reload in production.
  Use per-launch access protection appropriate to the local server and review
  origin/CSRF and filesystem access; loopback alone is not authentication.
- Keep document state per window/session, not in mutable global GUI state.
  Separate editable unresolved document, validated normalized project, run
  settings, and immutable result snapshot.
- Reuse existing model, unit parsing, solver selection, parameter optimizer,
  validation, metrics, and exporters. Extract shared application services only
  where necessary, with regression tests for both CLI and Streamlit; do not
  couple either existing entry point to NiceGUI.
- Use a worker mechanism suitable for subprocess-based solving; pass serializable
  snapshots and deliver progress/errors back to the UI. Verify process lifetime,
  cancellation, and cross-platform behavior rather than assuming an async
  callback terminates the underlying solver.
- The default installation and optional extras need a deliberate dependency
  decision: confirm desktop/webview prerequisites, Python compatibility,
  bundled solver discovery, and wheel/install size before selecting packaging.
  Native mode is a webview around a local service, not a fully native widget UI.
- No new telemetry or network dependency for ordinary editing and solving.

## 9. Delivery plan and gates

Each milestone is independently reviewable; no default-GUI switch is implied.

1. **Feasibility spike.** Separate NiceGUI launcher/window; local-only server;
   native open/save dialogs; one editable parts grid and sheet preview; worker
   solve and cancellation experiment; unit/fraction entry; spreadsheet paste
   and licensing evaluation. Verify on macOS, Windows, and Linux or explicitly
   record platform blockers. Gate: choose supported grid and window/packaging
   approach based on demonstrated behavior.
2. **Document foundation.** Lossless TOML editing, file lifecycle, safe
   auto-save/conflict handling, units, recovery/error handling, and revision
   tracking. Gate: no project data loss in round-trip/conflict tests.
3. **Full project editing.** All fields in section 5, usable keyboard editing,
   validation, imports, and parameter/banding workflows. Gate: edit and
   round-trip representative CLI projects without semantic loss.
4. **Solve and results.** Normal/test-fit/prototype and parameter search,
   progress and safe job lifecycle, all applicable metrics, sheet viewer,
   warnings, and exports. Gate: feature and output parity against the CLI.
5. **Desktop hardening and parallel release.** Installation, window lifecycle,
   accessibility, performance, documentation, and cross-platform smoke tests.
   Release as opt-in while the Streamlit GUI remains the default.
6. **Adoption decision.** Compare real user feedback, parity, defects,
   maintenance, and packaging; only then decide whether to promote the new GUI.
   Retiring Streamlit requires a separate explicit decision and migration plan.

## 10. Verification and acceptance

- **Round-trip:** use existing sample/fixture and benchmark projects plus cases
  with comments, multiple bands, part IDs, per-axis oversize, offcuts, fractions,
  references, legacy fields, unknown fields, and mixed units. Open/edit/save,
  then compare intended semantic content and validate through the CLI.
- **Save safety:** exercise incomplete edits, concurrent windows, external
  modification/deletion, failed writes, existing Save As target, close during
  debounce, and interrupted write. Confirm no silent overwrite or loss.
- **Units and references:** repeated mm/in toggles preserve physical dimensions
  within solver precision; fractions, all option bounds, and parameter
  references survive. Rename/delete operations cannot orphan dependent data.
- **Solver parity:** use representative fixtures for both cut methods, grain,
  priced and mixed stock, offcuts, banding, oversize, test-fit, prototype-first,
  partial placement, and param search. Compare inputs, validity, accounting,
  objective and output semantics—not exact coordinates where a solver may
  produce multiple valid layouts. Verify search caps and missing engines.
- **Jobs:** test failure, cancellation where supported, close during solving,
  changing inputs mid-run, out-of-order completion, and stale export blocking.
- **Exports:** validate PDF, CSV, and DXF using existing exporter tests and
  assert they correspond to the displayed snapshot; exercise write failures.
- **Interaction:** use NiceGUI's Python-level UI tests for core flows and real
  browser/webview tests for grid editing, paste, focus, drawing and file-dialog
  integration. Manually check keyboard access and desktop startup on each
  supported OS.
- **Performance target:** on a representative development machine, a 100-row
  parts editor should accept and display a committed edit within 250 ms at the
  95th percentile, excluding solver time; opening a 100-sheet result should
  show its first sheet within 2 seconds after result data is ready. Record
  hardware, fixture, and measurement method. Investigate rather than hide a
  missed target.

Run the browser regressions with `uv sync --extra nicegui`,
`uv run playwright install chromium`, then
`CUTNEST_RUN_BROWSER_TESTS=1 uv run --extra nicegui pytest -q tests/test_nicegui_browser.py`.
They run separately in CI on Linux and do not replace native webview testing.

## 11. Decisions to validate before implementation

1. Which community-licensed grid/paste solution meets the interaction tests?
2. Can the chosen TOML editing approach preserve comments and all supported
   syntax without unsafe rewrites?
3. Can native file dialogs and desktop mode be distributed reliably on all
   target OSes, and what prerequisites remain?
4. Can cancellation reliably stop every underlying solver process?
5. Is the existing renderer sufficient for an accurate selectable sheet viewer,
   or is a separate SVG rendering layer justified?

References: [GUI](gui.md), [CLI](cli.md), [project format](project-file.md),
[assemblies](assemblies.md), [parameters](plan-parametric-dimensions.md),
[NiceGUI AG Grid](https://nicegui.io/documentation/aggrid),
[AG Grid clipboard licensing](https://www.ag-grid.com/javascript-data-grid/clipboard/),
[NiceGUI deployment](https://nicegui.io/documentation/section_configuration_deployment),
and [NiceGUI testing](https://nicegui.io/documentation/section_testing).
