"""State and safe edits for one NiceGUI window."""

from __future__ import annotations

import copy
from collections.abc import MutableMapping, MutableSequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import tomlkit
from tomlkit.exceptions import TOMLKitError

from cutnest.gui.core import coerce_dim
from cutnest.loader import ProjectError
from cutnest.model import Project
from cutnest.nicegui.document import ProjectDocument, SaveConflictError
from cutnest.nicegui.recovery import RecoveryBusyError, RecoveryLease, RecoveryStore
from cutnest.nicegui.solve import ResultMetrics, RunOptions, RunResult
from cutnest.units import _DIMENSION_KEYS, MM_PER_INCH, _is_scalar_measure, from_mm, parse_measure

SAMPLE = """\
[project]
name = "My project"
units = "mm"

[stock.ply18]
material = "plywood"
length = 2440
width = 1220
thickness = 18
quantity = 10

[assembly.cabinet]
stock = "plywood"
quantity = 1
parts = [{ name = "side", length = 600, width = 300, quantity = 2 }]
"""

STOCK_FIELDS = frozenset({"material", "length", "width", "thickness", "quantity", "grain", "cost"})
PART_FIELDS = frozenset({"id", "name", "length", "width", "quantity", "stock", "grain"})
PARAM_FIELDS = frozenset({"value", "min", "max", "step"})
BANDING_FIELDS = frozenset({"name", "thickness", "cost"})
DIM_FIELDS = frozenset({"length", "width", "thickness"})
OPTIONAL_FIELDS = frozenset({"id", "grain", "cost", "stock"})


def _convert_units(node: Any, factor: float) -> None:
    # Match the solver's normalization keys and treatment of parameter references.
    if isinstance(node, MutableMapping):
        for key, value in list(node.items()):
            if key in _DIMENSION_KEYS and _is_scalar_measure(value):
                node[key] = parse_measure(value) * factor
            else:
                _convert_units(value, factor)
    elif isinstance(node, MutableSequence):
        for value in node:
            _convert_units(value, factor)


def _rename_parameter_references(node: Any, old: str, new: str) -> None:
    if isinstance(node, MutableMapping):
        for key, value in list(node.items()):
            if value == f"param.{old}":
                node[key] = f"param.{new}"
            else:
                _rename_parameter_references(value, old, new)
    elif isinstance(node, MutableSequence):
        for index, value in enumerate(node):
            if value == f"param.{old}":
                node[index] = f"param.{new}"
            else:
                _rename_parameter_references(value, old, new)


@dataclass(frozen=True)
class SavedResult:
    result: RunResult
    document_text: str
    settings: RunOptions
    metrics: ResultMetrics | None = None


class Workspace:
    """Keep edits, save status, and solved snapshots together."""

    def __init__(
        self, document: ProjectDocument | None = None, *, recovery: RecoveryStore | None = None
    ) -> None:
        self.document = document or ProjectDocument.from_text(SAMPLE)
        self.status = "Unsaved — choose a location to save this project."
        self.result: SavedResult | None = None
        self.running = False
        self.recovery = recovery
        self._lease: RecoveryLease | None = None
        self._recovery_source = str(self.document.path) if self.document.path else None

    def replace(self, document: ProjectDocument) -> None:
        if self._lease is not None:
            self._lease.clear()
            self.release_recovery()
        self.document = document
        self.result = None
        self._recovery_source = str(document.path) if document.path else None
        self.status = f"Opened {document.path}" if document.path else "Unsaved project"

    def release_recovery(self) -> None:
        if self._lease is not None:
            lease, self._lease = self._lease, None
            lease.close()

    def restore_recovery(self, record_id: str) -> None:
        if self.recovery is None:
            raise ValueError("Draft recovery is not available.")
        lease = self.recovery.claim(record_id)
        try:
            record = lease.read()
            candidate = ProjectDocument.from_text(record.text)
            raw = candidate.raw()
            project = raw.get("project")
            if not isinstance(project, dict) or not isinstance(project.get("name"), str):
                raise ValueError("Recovery draft does not contain an editable project.")
            if not isinstance(raw.get("assembly", {}), dict) or not isinstance(
                raw.get("stock", {}), dict
            ):
                raise ValueError("Recovery draft does not contain editable tables.")
            for section in ("stock", "offcut", "param", "banding", "assembly"):
                entries = raw.get(section, {})
                if not isinstance(entries, dict) or any(
                    not isinstance(entry, dict) for entry in entries.values()
                ):
                    raise ValueError(f"Recovery draft has an invalid {section} table.")
            for assembly in raw.get("assembly", {}).values():
                parts = assembly.get("parts")
                if not isinstance(parts, list) or any(not isinstance(part, dict) for part in parts):
                    raise ValueError("Recovery draft has an invalid parts list.")
            self.replace(candidate)
        except (OSError, ValueError, TOMLKitError):
            lease.close()
            raise
        self._lease = lease
        self._recovery_source = record.source
        self.status = "Recovered unsaved draft — choose Save As to save it."

    def _write_recovery(self) -> str | None:
        if self.recovery is None:
            return None
        try:
            if self._lease is None:
                self._lease = self.recovery.create()
            self._lease.write(self.document.text, self._recovery_source)
        except (OSError, RecoveryBusyError) as error:
            return str(error)
        return None

    def _clear_recovery(self) -> str | None:
        if self._lease is None:
            return None
        try:
            self._lease.clear()
        except OSError as error:
            return str(error)
        return None

    def replace_text(self, text: str) -> None:
        candidate = ProjectDocument(tomlkit.parse(text))
        Workspace(candidate).validate()
        self.document.document = candidate.document
        self.autosave()

    def change_units(self, units: Literal["mm", "inch"]) -> None:
        self.validate()
        current = self.document.raw()["project"].get("units", "mm")
        if units == current:
            return
        candidate = copy.deepcopy(self.document.document)
        factor = MM_PER_INCH if units == "mm" else 1 / MM_PER_INCH
        _convert_units(candidate, factor)
        candidate["project"]["units"] = units
        Workspace(ProjectDocument(candidate)).validate()
        self.document.document = candidate
        self.autosave()

    def edit_options(self, changes: dict[str, Any]) -> None:
        if not changes:
            return
        if "options" not in self.document.document:
            self.document.document["options"] = tomlkit.table()
        for field, value in changes.items():
            path = ("options", field)
            if field == "min_reusable_side":
                self.document.remove_value(("options", "min_offcut_to_track"))
            if field == "max_reusable_side" and not str(value).strip():
                self.document.remove_value(path)
            else:
                self.document.set_value(path, value)
        self.autosave()

    def edit_assembly(self, assembly_id: str, changes: dict[str, Any]) -> None:
        if not changes:
            return
        for field, value in changes.items():
            path = ("assembly", assembly_id, field)
            if field == "stock" and not value.strip():
                self.document.remove_value(path)
            else:
                self.document.set_value(path, value)
        self.autosave()

    def edit_cell(self, path: tuple[str | int, ...], value: Any) -> None:
        field = path[-1]
        if (
            path[0] == "offcut"
            and field == "quantity"
            and (value is None or not str(value).strip())
        ):
            self.document.remove_value(path)
            self.autosave()
            return
        if path[0] == "param" and field in PARAM_FIELDS:
            if field == "step" and (value is None or not str(value).strip()):
                self.document.remove_value(path)
            else:
                self.document.set_value(path, coerce_dim(value))
            self.autosave()
            return
        if path[0] == "banding" and field == "name" and (value is None or not str(value).strip()):
            self.document.remove_value(path)
            self.autosave()
            return
        if field in OPTIONAL_FIELDS and (
            value is None or (isinstance(value, str) and not value.strip())
        ):
            self.document.remove_value(path)
            self.autosave()
            return
        if field in DIM_FIELDS or field == "cost":
            value = coerce_dim(value)
        elif field in ("quantity", "id"):
            try:
                value = int(str(value).strip())
            except ValueError:
                value = str(value).strip()
        else:
            value = str(value).strip()
        self.document.set_value(path, value)
        self.autosave()

    def autosave(self) -> None:
        recovery_error = self._write_recovery()
        try:
            self.validate()
            if self.document.path is None:
                self.status = "Unsaved — choose a location to save this project."
            else:
                self.document.save()
        except (ProjectError, OSError, SaveConflictError) as error:
            self.status = f"Unsaved: {error}"
        else:
            if self.document.path is not None:
                self.status = f"Saved to {self.document.path}"
                recovery_error = self._clear_recovery()
                if recovery_error:
                    self.status += f" — could not remove recovery copy: {recovery_error}"
                return
        if recovery_error:
            self.status += f" — draft recovery unavailable: {recovery_error}"

    def add_part(self, assembly_id: str) -> None:
        parts = self.document.document["assembly"][assembly_id]["parts"]
        assembly = self.document.raw()["assembly"][assembly_id]
        part = {"name": "", "length": "", "width": "", "quantity": 1}
        if not assembly.get("stock") and assembly.get("parts"):
            stock = assembly["parts"][0].get("stock")
            if stock:
                part["stock"] = stock
        parts.append(part)
        self.autosave()

    def delete_part(self, assembly_id: str, index: int) -> None:
        del self.document.document["assembly"][assembly_id]["parts"][index]
        self.autosave()

    def duplicate_part(self, assembly_id: str, index: int) -> None:
        part = copy.deepcopy(self.document.raw()["assembly"][assembly_id]["parts"][index])
        part.pop("id", None)
        self.document.document["assembly"][assembly_id]["parts"].append(part)
        self.autosave()

    def edit_part_oversize(self, assembly_id: str, index: int, value: Any) -> None:
        path = ("assembly", assembly_id, "parts", index, "oversize")
        if value is None:
            self.document.remove_value(path)
        else:
            self.document.set_value(path, value)
        self.autosave()

    def add_assembly(self, assembly_id: str) -> None:
        assembly_id = assembly_id.strip()
        if not assembly_id:
            raise ValueError("Enter an assembly ID.")
        if assembly_id in self.document.raw().get("assembly", {}):
            raise ValueError(f"Assembly {assembly_id!r} already exists.")
        if "assembly" not in self.document.document:
            self.document.document["assembly"] = tomlkit.table()
        self.document.document["assembly"][assembly_id] = {
            "quantity": 1,
            "parts": [{"name": "", "length": "", "width": "", "quantity": 1}],
        }
        self.autosave()

    def duplicate_assembly(self, assembly_id: str, new_id: str) -> None:
        new_id = new_id.strip()
        if not new_id:
            raise ValueError("Enter an assembly ID.")
        raw = self.document.raw()["assembly"]
        if new_id in raw:
            raise ValueError(f"Assembly {new_id!r} already exists.")
        duplicate = copy.deepcopy(raw[assembly_id])
        if "id" in duplicate:
            duplicate["id"] = new_id
        self.document.document["assembly"][new_id] = duplicate
        self.autosave()

    def rename_assembly(self, assembly_id: str, new_id: str) -> str:
        new_id = new_id.strip()
        if not new_id:
            raise ValueError("Enter an assembly ID.")
        if new_id == assembly_id:
            return new_id
        assemblies = self.document.document["assembly"]
        if new_id in self.document.raw()["assembly"]:
            raise ValueError(f"Assembly {new_id!r} already exists.")
        assembly = assemblies[assembly_id]
        if assembly.get("id") == assembly_id:
            assembly["id"] = new_id
        assemblies[new_id] = assembly
        del assemblies[assembly_id]
        self.autosave()
        return new_id

    def delete_assembly(self, assembly_id: str) -> None:
        del self.document.document["assembly"][assembly_id]
        self.autosave()

    def add_stock(self, stock_id: str) -> None:
        stocks = self.document.document["stock"]
        current = self.document.raw()["stock"]
        number = 1
        offcuts = self.document.raw().get("offcut", {})
        while f"stock{number}" in current or f"stock{number}" in offcuts:
            number += 1
        stock = copy.deepcopy(current[stock_id])
        stock.pop("id", None)
        stock["quantity"] = 1
        stocks[f"stock{number}"] = stock
        self.autosave()

    def delete_stock(self, stock_id: str) -> None:
        del self.document.document["stock"][stock_id]
        self.autosave()

    def create_inventory(self, section: Literal["stock", "offcut"], item_id: str) -> None:
        item_id = item_id.strip()
        if not item_id:
            raise ValueError("Enter an inventory ID.")
        raw = self.document.raw()
        if item_id in raw.get("stock", {}) or item_id in raw.get("offcut", {}):
            raise ValueError(f"Inventory ID {item_id!r} already exists.")
        if section not in self.document.document:
            self.document.document[section] = tomlkit.table()
        self.document.document[section][item_id] = {
            "material": "",
            "length": "",
            "width": "",
            "thickness": "",
            "quantity": 1,
        }
        self.autosave()

    def duplicate_offcut(self, offcut_id: str) -> None:
        raw = self.document.raw()
        number = 1
        while f"offcut{number}" in raw.get("stock", {}) or f"offcut{number}" in raw["offcut"]:
            number += 1
        self.document.document["offcut"][f"offcut{number}"] = copy.deepcopy(
            raw["offcut"][offcut_id]
        )
        self.autosave()

    def delete_offcut(self, offcut_id: str) -> None:
        del self.document.document["offcut"][offcut_id]
        self.autosave()

    def rename_entry(
        self, section: Literal["stock", "offcut", "param", "banding"], old: str, new: str
    ) -> None:
        new = new.strip()
        if not new:
            raise ValueError("Enter an ID.")
        raw = self.document.raw()
        entries = raw.get(section, {})
        if old not in entries:
            raise ValueError(f"{section.title()} {old!r} no longer exists.")
        if old == new:
            return
        sections = ("stock", "offcut") if section in ("stock", "offcut") else (section,)
        if any(new in raw.get(group, {}) for group in sections):
            raise ValueError(f"ID {new!r} already exists.")
        candidate = copy.deepcopy(self.document.document)
        entry = candidate[section][old]
        if entry.get("id") == old:
            entry["id"] = new
        candidate[section][new] = entry
        del candidate[section][old]
        if section == "param":
            _rename_parameter_references(candidate, old, new)
        elif section == "banding":
            for assembly in candidate.get("assembly", {}).values():
                for part in assembly.get("parts", []):
                    banding = part.get("banding")
                    if not isinstance(banding, MutableMapping):
                        continue
                    for edge, band in banding.items():
                        if band == old:
                            banding[edge] = new
        self.document.document = candidate
        self.autosave()

    def add_param(self, param_id: str) -> None:
        param_id = param_id.strip()
        if not param_id:
            raise ValueError("Enter a parameter ID.")
        if param_id in self.document.raw().get("param", {}):
            raise ValueError(f"Parameter {param_id!r} already exists.")
        if "param" not in self.document.document:
            self.document.document["param"] = tomlkit.table()
        self.document.document["param"][param_id] = {"value": "", "min": "", "max": ""}
        self.autosave()

    def delete_param(self, param_id: str) -> None:
        del self.document.document["param"][param_id]
        self.autosave()

    def add_banding(self, band_id: str) -> None:
        band_id = band_id.strip()
        if not band_id:
            raise ValueError("Enter a banding ID.")
        if band_id in self.document.raw().get("banding", {}):
            raise ValueError(f"Banding {band_id!r} already exists.")
        if "banding" not in self.document.document:
            self.document.document["banding"] = tomlkit.table()
        self.document.document["banding"][band_id] = {"thickness": ""}
        self.autosave()

    def delete_banding(self, band_id: str) -> None:
        del self.document.document["banding"][band_id]
        self.autosave()

    def edit_part_banding(
        self, assembly_id: str, index: int, changes: dict[str, str | None]
    ) -> None:
        if not changes:
            return
        path = ("assembly", assembly_id, "parts", index, "banding")
        part = self.document.raw()["assembly"][assembly_id]["parts"][index]
        if "banding" not in part:
            self.document.set_value(path, tomlkit.inline_table())
        for edge, band in changes.items():
            if band:
                self.document.set_value((*path, edge), band)
            else:
                self.document.remove_value((*path, edge))
        if not self.document.raw()["assembly"][assembly_id]["parts"][index]["banding"]:
            self.document.remove_value(path)
        self.autosave()

    def save_as(self, path: Path, *, overwrite: bool = False) -> None:
        self.validate()
        self.document.save(path, overwrite=overwrite)
        self._recovery_source = str(self.document.path)
        self.status = f"Saved to {self.document.path}"
        if error := self._clear_recovery():
            self.status += f" — could not remove recovery copy: {error}"

    def overwrite(self, path: Path, expected_current: bytes | None) -> None:
        self.validate()
        self.document.save(path, overwrite=True, expected_current=expected_current)
        self._recovery_source = str(self.document.path)
        self.status = f"Saved to {self.document.path}"
        if error := self._clear_recovery():
            self.status += f" — could not remove recovery copy: {error}"

    def save(self) -> None:
        self.validate()
        self.document.save()
        self.status = f"Saved to {self.document.path}"
        if error := self._clear_recovery():
            self.status += f" — could not remove recovery copy: {error}"

    def validate(self) -> Project:
        project = self.document.validate()
        if not project.project.name.strip():
            raise ProjectError("project: enter a name")
        for assembly_id, assembly in project.assembly.items():
            for index, part in enumerate(assembly.parts, 1):
                if not part.name.strip():
                    raise ProjectError(f"assembly {assembly_id!r}, part {index}: enter a name")
        return project

    def result_is_current(self, settings: RunOptions) -> bool:
        return (
            self.result is not None
            and self.result.document_text == self.document.text
            and self.result.settings == settings
        )

    def apply_parameter_values(self, settings: RunOptions) -> None:
        if not self.result_is_current(settings) or self.result is None:
            raise ValueError("Optimize the current project before applying parameter values.")
        outcome = self.result.result.parameter_result
        if outcome is None:
            raise ValueError("The current result does not contain a parameter search.")
        units = self.document.raw()["project"].get("units", "mm")
        candidate = ProjectDocument(copy.deepcopy(self.document.document))
        for param_id, value in outcome.best.values.items():
            candidate.set_value(("param", param_id, "value"), from_mm(value, units))
        Workspace(candidate).validate()
        self.document.document = candidate.document
        self.autosave()
