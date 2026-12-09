from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import copy
import hashlib
import json
import re
import shutil
from typing import Any, Generator

from rpp_py.component_slots import parse_component_slot_type
from rpp_common.helpers import restore_on_failure
from rpp_orchestrator.layout import ComponentLayout
from rpp_plugin_registrator.library_manager import LibraryManager

from .component_storage import (
    ComponentDataStore,
    ComponentParameterStore,
    ComponentRecord,
    LinkedComponentRecord
)
from .script_handle import (
    ScriptHandle,
    get_script_language_from_path,
    SCRIPT_LANGUAGES,
    DEFAULT_SCRIPT_LANGUAGE,
    language_spec,
    default_script_source
)

DEFAULT_CONFIGURATION_NAME = "Default"


def _unique_name(base_name: str, existing_names: set[str]) -> str:
    base = base_name.strip() or "Component"
    if base not in existing_names:
        return base
    index = 2
    while True:
        candidate = f"{base} ({index})"
        if candidate not in existing_names:
            return candidate
        index += 1

def _json_load(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _validate_script_parameters(parameters: Any) -> None:
    if not isinstance(parameters, dict):
        raise ValueError("Script parameters must be a JSON object.")
    if not isinstance(parameters.get("namespace", ""), str):
        raise ValueError("Script namespace must be a string.")


@dataclass(frozen=True)
class ScriptDescription:
    script_path: Path
    language: str
    configurations: dict[str, dict[str, Any]]
    active_configuration: str
    spec: dict[str, str]
    runtime_name: str = ""

    def to_dict(self) -> dict[str, Any]:
        description = {
            "ScriptPath": str(self.script_path),
            "Language": self.language,
            "Configurations": self.configurations,
            "ActiveConfiguration": self.active_configuration,
            "Spec": self.spec
        }
        if self.runtime_name:
            description["RuntimeName"] = self.runtime_name
        return description


class Workspace:
    script_dir_name: str = "scripts"
    script_descriptions_dir_name: str = "script_descriptions"
    parts_dir_name: str = "parts"
    data_dir_name: str = "data"
    builds_dir_name: str = "builds"
    logs_dir_name: str = "logs"
    default_script_language: str = DEFAULT_SCRIPT_LANGUAGE

    def __init__(self, root: Path, lib_manager: LibraryManager | None = None) -> None:
        self.root = root.expanduser().resolve()
        self.lib_manager = lib_manager or LibraryManager()
        self.component_data_store = ComponentDataStore(self.parts_path, lib_manager=self.lib_manager)
        self.part_records: dict[str, ComponentRecord] = {}
        self._load_part_records()


    @classmethod
    def workspace_exists(cls, root: Path) -> bool:
        rppws_folder = root / ".rppws"
        return rppws_folder.exists() and rppws_folder.is_dir()

    @classmethod
    def clear(cls, root: str | Path) -> None:
        # Clear the workspace by removing its .rppws folder
        root_path = Path(root).expanduser().resolve()
        rppws_folder = root_path / ".rppws"
        if rppws_folder.exists() and rppws_folder.is_dir():
            shutil.rmtree(rppws_folder)

    @property
    def rppws_folder(self) -> Path:
        return self.root / ".rppws"

    @property
    def component_parameter_store(self) -> ComponentParameterStore:
        return self.component_data_store.parameters

    @property
    def name(self) -> str:
        return self.root.name

    @property
    def script_descriptions_path(self) -> Path:
        return self.rppws_folder / self.script_descriptions_dir_name

    @property
    def parts_path(self) -> Path:
        return self.rppws_folder / self.parts_dir_name

    @property
    def data_path(self) -> Path:
        return self.rppws_folder / self.data_dir_name

    @property
    def builds_path(self) -> Path:
        return self.rppws_folder / self.builds_dir_name

    @property
    def logs_path(self) -> Path:
        return self.rppws_folder / self.logs_dir_name


    def get_component(self, component_id_or_name: str) \
            -> ComponentRecord | LinkedComponentRecord:
        if component_id_or_name in self.part_records:
            return self.part_records[component_id_or_name]
        for record in self.part_records.values():
            if record.name == component_id_or_name:
                return record
        raise ValueError(f"Component not found: {component_id_or_name}")

    def get_subcomponent(self, parent_component_id_or_name: str, slot_name: str) \
            -> ComponentRecord | LinkedComponentRecord | None:
        parent_record = self.get_component(parent_component_id_or_name)
        if not parent_record:
            raise ValueError(f"Parent component not found: {parent_component_id_or_name}")
        subcomponent_info = parent_record.subcomponents.get(slot_name)
        if not subcomponent_info:
            raise ValueError(f"Subcomponent not found: {slot_name}")
        if isinstance(subcomponent_info, list):
            return [self.get_component(sub.id) for sub in subcomponent_info]
        else:
            return self.get_component(subcomponent_info.id)

    def write_script(self, script_path: Path, source: str) -> Path:
        script_path.write_text(source, encoding="utf-8")
        return script_path

    def ensure_layout(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        self.script_descriptions_path.mkdir(parents=True, exist_ok=True)
        self.parts_path.mkdir(parents=True, exist_ok=True)
        self.data_path.mkdir(parents=True, exist_ok=True)
        self.builds_path.mkdir(parents=True, exist_ok=True)
        self.logs_path.mkdir(parents=True, exist_ok=True)

    def ensure_parts_layout(self) -> None:
        self.parts_path.mkdir(parents=True, exist_ok=True)

    def resolve_linked_folder(self,
            record_id: str) -> Path | None:
        record = self.get_component(record_id)
        if isinstance(record, ComponentRecord):
            return record.folder
        linked_record = self.get_component(record.linked_component_id)
        return linked_record.folder

    def list_scripts(self) -> list[ScriptHandle]:
        scripts = []
        script_descriptions_path = self.script_descriptions_path
        for script_file in script_descriptions_path.iterdir():
            if script_file.is_file() and script_file.suffix == ".json":
                json_data = _json_load(script_file)
                try:
                    script_path = self._resolve_description_script_path(json_data)
                except (KeyError, OSError, ValueError):
                    continue
                if not script_path.is_file():
                    continue
                language = json_data.get("Language")
                scripts.append(ScriptHandle(
                    path=script_path, ws=self, language=language,
                    description_path=script_file,
                ))
        return scripts

    def ensure_script_assignments(self, script_path: Path) -> None:
        assignments_path = self.get_script_description_path(script_path)
        if not assignments_path.exists():
            self.write_script_description(script_path, DEFAULT_SCRIPT_LANGUAGE, {}, {})

    def load_script(self, script_path: Path) -> ScriptHandle:
        if not script_path.exists():
            raise FileNotFoundError(f"Script file does not exist: {script_path}")
        language = next((lang for lang, spec in SCRIPT_LANGUAGES.items() if spec.extension == script_path.suffix), None)
        script_handle = ScriptHandle(path=script_path, ws=self, language=language)
        self._set_script_binding_metadata(
            script_handle, linked=True, script_name=str(script_path), library=None
        )
        return script_handle

    def link_registered_script(
        self,
        script_path: Path,
        script_name: str,
        library: str,
        language: str,
    ) -> ScriptHandle:
        script_path = script_path.expanduser().resolve()
        if not script_path.exists():
            raise FileNotFoundError(f"Script file does not exist: {script_path}")
        for description_path in self._matching_script_description_paths(script_path):
            existing = _json_load(description_path)
            same_registration = existing.get("ScriptLibrary") == library and existing.get("ScriptName") in (
                script_name, script_name.rsplit("::", 1)[-1]
            )
            if same_registration or (existing.get("Linked") and not existing.get("ScriptLibrary")):
                script_handle = ScriptHandle(
                    script_path, self, language=language,
                    description_path=description_path,
                )
                self._set_script_binding_metadata(
                    script_handle, linked=True,
                    script_name=script_name, library=library,
                )
                return script_handle

        description_path = self.get_linked_script_description_path(script_name)
        if description_path.exists():
            existing = _json_load(description_path)
            existing_path = self._resolve_description_script_path(existing)
            if existing_path != script_path:
                raise ValueError(f"Script identity collision for '{script_name}'.")
        else:
            description = self.build_assignments_payload(
                script_path,
                language,
                {DEFAULT_CONFIGURATION_NAME: {"Components": {}}},
                DEFAULT_CONFIGURATION_NAME,
                {},
            ).to_dict()
            description["Linked"] = True
            description["ScriptName"] = script_name
            description["ScriptLibrary"] = library
            description["ScriptPath"] = self._serialize_script_path(
                script_path, description
            )
            description_path.write_text(
                json.dumps(description, indent=4, sort_keys=False), encoding="utf-8"
            )
        script_handle = ScriptHandle(
            script_path, self, language=language,
            description_path=description_path,
        )
        self._set_script_binding_metadata(
            script_handle, linked=True, script_name=script_name, library=library
        )
        return script_handle

    def _set_script_binding_metadata(
        self,
        script_handle: ScriptHandle,
        *,
        linked: bool,
        script_name: str,
        library: str | None,
    ) -> None:
        description = script_handle.load_description()
        description["Linked"] = linked
        description["ScriptName"] = script_name
        description["ScriptLibrary"] = library
        description["Spec"] = script_handle.slots
        self._write_script_description_payload(
            description, script_handle.path, description_path=script_handle.description_path
        )

    def create_script(self,
            script_path_or_name: Path | str, source: str | None = None,
            language: str = DEFAULT_SCRIPT_LANGUAGE) -> ScriptHandle:

        script_path_or_name = Path(script_path_or_name)
        if not script_path_or_name.is_absolute():
            script_path = self.root / script_path_or_name
        else:
            script_path = script_path_or_name
        script_path = script_path.resolve()
        extension = script_path.suffix
        language = get_script_language_from_path(script_path) if extension else language
        if not extension:
            extension = language_spec(language).extension
            script_path = script_path.with_suffix(extension)


        try:
            script_path.relative_to(self.root.resolve())
        except ValueError as exc:
            raise ValueError(
                f"Script path must be within the workspace: {self.root}"
            ) from exc
        if extension:
            if extension not in {spec.extension for spec in SCRIPT_LANGUAGES.values()}:
                raise ValueError(f"Invalid script extension: {extension}")
            script_name = script_path.stem
        else:
            script_name = Path(script_name).stem
            extension = language_spec(language).extension
        if source is not None:
            script_path.write_text(source, encoding="utf-8")
        else:
            default_source = default_script_source(script_path=script_path)
            script_path.write_text(default_source, encoding="utf-8")
        self.write_script_description(script_path, language, {}, {})
        script_handle = ScriptHandle(path=script_path, ws=self, language=language)
        self._set_script_binding_metadata(
            script_handle,
            linked=False,
            script_name=script_path.stem,
            library=self.name,
        )
        return script_handle

    def remove_script(self, script_path: Path, *, description_path: Path | None = None) -> None:
        description_path = description_path or self.get_script_description_path(script_path)
        description = self.read_script_description(script_path, description_path=description_path)
        if description is None:
            return
        if (not description.get("Linked", False) and script_path.exists()
                and not self.script_source_is_shared(script_path, description_path)):
            script_path.unlink()
        if description_path.exists():
            description_path.unlink()


    def is_linked_component_valid(self, linked_record: LinkedComponentRecord) -> bool:
        #TODO: Implement support for cross-workspace linked components in the future.
        try:
            linked_component = self.get_part_record_by_id(linked_record.linked_component_id)
            if not linked_component:
                return False
            return True
        except ValueError:
            return False

    def create_component(
        self,
        component_name: str,
        plugin_name: str,
        *,
        overwrite: bool = False,
    ) -> ComponentRecord:
        self.ensure_parts_layout()
        unique_name = self.resolve_unique_component_name(component_name)
        info = self.lib_manager.get_plugin_info_from_lib(plugin_name)

        record = self.component_data_store.create_component_folder(
            unique_name, info,
            overwrite=overwrite
        )
        self.part_records[record.id] = record
        return record

    def create_subcomponent(
        self,
        parent_folder: Path,
        slot_name: str,
        component_name: str,
        plugin_name: str,
    ) -> ComponentRecord:

        parent_record = self.component_data_store.load_description(parent_folder)
        subcomponent_info = \
            self.lib_manager.get_plugin_info_from_lib(plugin_name)

        slot_type, allow_list, overwrite = \
            self._get_slot_type_from_plugin(parent_record.plugin_name, slot_name)

        # overwrite component if it is not specified as a list in COMPONENTS field of the parent plugin

        if slot_type != subcomponent_info["PluginType"]:
            raise ValueError(f"Plugin '{plugin_name}'"
                + f" has an invalid type for subcomponent field '{slot_name}'")

        component_name = self.resolve_unique_component_name(component_name)
        parent_record, child_record = \
            self.component_data_store.create_subcomponent_folder(
                parent_record.folder,
                slot_name,
                component_name=component_name,
                plugin_info_or_name=subcomponent_info,
                overwrite=overwrite,
                allow_list=allow_list
        )

        self.component_data_store.save_description(child_record.folder, child_record)
        self.component_data_store.save_description(parent_record.folder, parent_record)
        self.part_records[child_record.id] = child_record
        self.part_records[parent_record.id] = parent_record
        return child_record

    def assign_subcomponent_to_parent(self,
            parent_component_id_or_name: str, slot_name: str,
            subcomponent_id: str) -> None:

        parent_record = self.get_part_record_by_id(parent_component_id_or_name)
        if not parent_record:
            raise ValueError(
                f"Parent component with id '{parent_component_id_or_name}' not found.")
        child_record = self.get_part_record_by_id(subcomponent_id)
        if not child_record:
            raise ValueError(
                f"Subcomponent with id '{subcomponent_id}' not found.")

        slot_type, allow_list, overwrite = \
            self._get_slot_type_from_plugin(parent_record.plugin_name, slot_name)

        if slot_type != child_record.plugin_type:
            raise ValueError(f"Plugin '{child_record.plugin_name}'"
                + f" has an invalid type for subcomponent field '{slot_name}'"
                + f" of parent plugin '{parent_record.plugin_name}'")

        parent_subcomponent_spec = parent_record.subcomponent_spec
        if slot_name not in parent_subcomponent_spec:
            raise ValueError(
                f"Slot '{slot_name}' not found in parent component '{parent_record.id}'.")

        parent_subcomponent_info = parent_subcomponent_spec[slot_name]

        if not allow_list and isinstance(parent_subcomponent_info, list):
            raise ValueError(
                f"Slot '{slot_name}' in parent component '{parent_record.id}'"
                + " does not allow multiple subcomponents.")

        parent_record, new_child = \
            self.component_data_store.create_linked_subcomponent_folder(
                parent_record, slot_name, child_record, self.name,
                overwrite=overwrite, allow_list=allow_list
            )
        self.part_records[new_child.id] = new_child
        self.part_records[parent_record.id] = parent_record

        self.component_data_store.save_description(new_child.folder, new_child)
        self.component_data_store.save_description(parent_record.folder, parent_record)

        return parent_record, new_child

    def resolve_unique_component_name(self, requested_name: str) -> str:
        names = {record.name for record in self.part_records.values()}
        return _unique_name(requested_name, names)

    def read_part_descriptor(self, folder: Path) \
            -> ComponentRecord | LinkedComponentRecord:
        return self.component_data_store.load_description(folder)

    def write_part_descriptor(self, folder: Path,
            record: ComponentRecord) -> Path:
        description_path = self.component_data_store.save_description(
            folder, record
        )
        self.part_records[record.id] = record
        return description_path

    @classmethod
    def part_description_path(cls, folder: Path) -> Path:
        description_path = folder / ComponentLayout.description_filename
        if description_path.exists():
            return description_path
        return None

    def part_parameters_path(self, folder: Path) -> Path:
        return self.component_parameter_store.parameters_path(folder)

    def get_part_records(self) -> dict[str, ComponentRecord]:
        return self.part_records

    def get_linked_component(self,
            link_record: LinkedComponentRecord) -> ComponentRecord | None:
        return self.get_part_record_by_id(link_record.linked_component_id)


    def iterate_part_records(self, root_only: bool = False) \
            -> Generator[ComponentRecord, None, None]:
        for record in self.part_records.values():
            if record is not None \
                    and (not root_only or record.parent_component_info is None):
                yield record

    def get_part_record_by_id(self, part_id: str) -> ComponentRecord | None:
        return self.part_records.get(part_id)

    def rename_script(self,
            script_path: Path, new_name: str, language: str | None = None) -> Path:
        ext = language_spec(language or self.default_script_language).extension \
            if language else script_path.suffix
        target = script_path.with_name(f"{new_name}{ext}")
        if target.exists():
            raise FileExistsError(f"Target script already exists: {target}")
        script_path.rename(target)
        return target

    def get_script_description_path(self, script_path: Path) -> Path:
        self.script_descriptions_path.mkdir(parents=True, exist_ok=True)
        return next(
            self._matching_script_description_paths(script_path),
            self.script_descriptions_path / f"{script_path.stem}.json",
        )

    def script_source_is_shared(self, script_path: Path, description_path: Path) -> bool:
        return any(
            candidate != description_path
            for candidate in self._matching_script_description_paths(script_path)
        )

    def _matching_script_description_paths(self, script_path: Path) -> Generator[Path, None, None]:
        resolved_script_path = script_path.expanduser().resolve()
        for description_path in self.script_descriptions_path.glob("*.json"):
            try:
                description = _json_load(description_path)
                described_path = self._resolve_description_script_path(description)
            except (KeyError, OSError, ValueError, json.JSONDecodeError):
                continue
            if described_path == resolved_script_path:
                yield description_path

    def _description_script_root(self, description: dict[str, Any]) -> Path:
        library_name = description.get("ScriptLibrary")
        if isinstance(library_name, str) and library_name:
            library_path = self.lib_manager.get_library_path(library_name)
            if library_path is not None:
                return Path(library_path).expanduser().resolve()
        return self.root

    def _resolve_description_script_path(
        self, description: dict[str, Any]
    ) -> Path:
        script_path_value = description["ScriptPath"]
        if not isinstance(script_path_value, str) or not script_path_value:
            raise ValueError("ScriptPath must be a non-empty string.")

        stored_path = Path(script_path_value).expanduser()
        if stored_path.is_absolute():
            return stored_path.resolve()

        script_root = self._description_script_root(description)
        script_path = (script_root / stored_path).resolve()
        try:
            script_path.relative_to(script_root)
        except ValueError as exc:
            raise ValueError("ScriptPath must remain within its library.") from exc
        return script_path

    def _serialize_script_path(
        self, script_path: Path, description: dict[str, Any]
    ) -> str:
        resolved_script_path = script_path.expanduser().resolve()
        script_root = self._description_script_root(description)
        try:
            return resolved_script_path.relative_to(script_root).as_posix()
        except ValueError:
            return str(resolved_script_path)

    def get_linked_script_description_path(self, script_name: str) -> Path:
        digest = hashlib.sha256(script_name.encode("utf-8")).hexdigest()[:12]
        return self.script_descriptions_path / f"linked_{digest}.json"

    def read_script_description(
        self, script_path: Path, *, description_path: Path | None = None,
    ) -> dict[str, Any] | None:
        assignments_path = description_path or self.get_script_description_path(script_path)
        if assignments_path.exists():
            try:
                payload = json.loads(assignments_path.read_text(encoding="utf-8"))
                configurations = payload.get("Configurations")
                active_configuration = payload.get("ActiveConfiguration")
                if not isinstance(configurations, dict) or not configurations:
                    raise ValueError(
                        f"Script description '{assignments_path}' does not define configurations."
                    )
                if active_configuration not in configurations:
                    raise ValueError(
                        f"Active configuration '{active_configuration}' is not defined in "
                        f"'{assignments_path}'."
                    )
                for name, configuration in configurations.items():
                    if not isinstance(configuration, dict) or not isinstance(
                        configuration.get("Components"), dict
                    ):
                        raise ValueError(
                            f"Configuration '{name}' does not define Components."
                        )
                return payload
            except (json.JSONDecodeError, OSError):
                pass
        return None

    @staticmethod
    def active_script_components(description: dict[str, Any]) -> dict[str, Any]:
        active_configuration = description["ActiveConfiguration"]
        return description["Configurations"][active_configuration]["Components"]

    @staticmethod
    def script_configuration_components(
        description: dict[str, Any], configuration_name: str
    ) -> dict[str, Any]:
        try:
            return description["Configurations"][configuration_name]["Components"]
        except KeyError as exc:
            raise ValueError(
                f"Configuration '{configuration_name}' does not exist."
            ) from exc

    @staticmethod
    def script_parameters(configuration: dict[str, Any]) -> dict[str, Any]:
        parameters = configuration.get("ScriptParameters", {})
        _validate_script_parameters(parameters)
        return parameters

    def create_script_configuration(
        self,
        script_h: ScriptHandle,
        configuration_name: str,
        *, script_parameters: dict[str, Any] | None = None,
    ) -> None:
        name = configuration_name.strip()
        if not name:
            raise ValueError("Configuration name cannot be empty.")
        description = script_h.load_description()
        configurations = description["Configurations"]
        if name in configurations:
            raise ValueError(f"Configuration '{name}' already exists.")

        configurations[name] = {"Components": {}}
        if script_parameters is not None:
            _validate_script_parameters(script_parameters)
            json.dumps(script_parameters, allow_nan=False)
            configurations[name]["ScriptParameters"] = script_parameters
        self._write_script_description_payload(
            description, script_h.path, description_path=script_h.description_path
        )

    def set_script_configuration_namespace(
        self, script_h: ScriptHandle, configuration_name: str, namespace: str,
    ) -> None:
        self.set_script_settings(
            script_h, configuration_name, namespace=namespace
        )

    def set_script_settings(
        self, script_h: ScriptHandle, configuration_name: str, *,
        namespace: str, runtime_name: str | None = None,
        script_parameters: dict[str, Any] | None = None,
    ) -> None:
        description = script_h.load_description()
        if description is None:
            raise ValueError(f"Script description '{script_h.description_path}' is unavailable.")
        self.script_configuration_components(description, configuration_name)
        configuration = description["Configurations"][configuration_name]
        if script_parameters is None:
            parameters = self.script_parameters(configuration).copy()
        else:
            _validate_script_parameters(script_parameters)
            parameters = script_parameters.copy()
            if "namespace" in parameters:
                raise ValueError("Use the dedicated namespace field to set the script namespace.")
        json.dumps(parameters, allow_nan=False)
        namespace = namespace.strip()
        if namespace:
            parameters["namespace"] = namespace
        else:
            parameters.pop("namespace", None)
        if parameters:
            configuration["ScriptParameters"] = parameters
        else:
            configuration.pop("ScriptParameters", None)
        if runtime_name is not None:
            runtime_name = runtime_name.strip()
            if runtime_name:
                if not re.fullmatch(r"[a-zA-Z_][a-zA-Z_0-9]*", runtime_name):
                    raise ValueError(
                        "Runtime name must start with a letter or underscore "
                        "and contain only letters, digits, or underscores."
                    )
                description["RuntimeName"] = runtime_name
            else:
                description.pop("RuntimeName", None)
        self._write_script_description_payload(
            description, script_h.path, description_path=script_h.description_path
        )

    def duplicate_script_configuration(
        self,
        script_h: ScriptHandle,
        source_configuration_name: str,
        new_configuration_name: str,
    ) -> None:
        name = new_configuration_name.strip()
        if not name:
            raise ValueError("Configuration name cannot be empty.")
        description = script_h.load_description()
        configurations = description["Configurations"]
        if name in configurations:
            raise ValueError(f"Configuration '{name}' already exists.")

        self.script_configuration_components(description, source_configuration_name)
        configurations[name] = copy.deepcopy(configurations[source_configuration_name])
        self._write_script_description_payload(
            description, script_h.path, description_path=script_h.description_path
        )

    def rename_script_configuration(
        self,
        script_h: ScriptHandle,
        configuration_name: str,
        new_configuration_name: str,
    ) -> None:
        new_name = new_configuration_name.strip()
        if not new_name:
            raise ValueError("Configuration name cannot be empty.")
        description = script_h.load_description()
        configurations = description["Configurations"]
        if configuration_name not in configurations:
            raise ValueError(f"Configuration '{configuration_name}' does not exist.")
        if new_name != configuration_name and new_name in configurations:
            raise ValueError(f"Configuration '{new_name}' already exists.")
        if new_name == configuration_name:
            return

        description["Configurations"] = {
            new_name if name == configuration_name else name: configuration
            for name, configuration in configurations.items()
        }
        if description["ActiveConfiguration"] == configuration_name:
            description["ActiveConfiguration"] = new_name
        self._write_script_description_payload(
            description, script_h.path, description_path=script_h.description_path
        )

    def delete_script_configuration(
        self, script_h: ScriptHandle, configuration_name: str
    ) -> None:
        description = script_h.load_description()
        configurations = description["Configurations"]
        if configuration_name not in configurations:
            raise ValueError(f"Configuration '{configuration_name}' does not exist.")
        if len(configurations) == 1:
            raise ValueError("A script must have at least one configuration.")

        del configurations[configuration_name]
        if description["ActiveConfiguration"] == configuration_name:
            description["ActiveConfiguration"] = next(iter(configurations))
        self._write_script_description_payload(
            description, script_h.path, description_path=script_h.description_path
        )

    def set_active_script_configuration(
        self, script_h: ScriptHandle, configuration_name: str
    ) -> None:
        description = script_h.load_description()
        if configuration_name not in description["Configurations"]:
            raise ValueError(f"Configuration '{configuration_name}' does not exist.")
        description["ActiveConfiguration"] = configuration_name
        self._write_script_description_payload(
            description, script_h.path, description_path=script_h.description_path
        )

    def remove_component_from_script(self,
            script_h: ScriptHandle, component_id: str,
            component_key: str | None = None,
            configuration_name: str | None = None) -> None:
        removed_id = component_id.strip()
        if not removed_id:
            raise ValueError("Component ID to remove cannot be empty.")

        if component_key is not None:
            key = component_key.strip()
        else:
            key = None

        description = script_h.load_description()
        selected_configuration = configuration_name or description["ActiveConfiguration"]
        assignments = self.script_configuration_components(
            description, selected_configuration
        )
        if key is not None:
            assignments[key] = [item for item in assignments[key] if item["Id"] != removed_id]
            if not assignments[key]:
                assignments.pop(key, None)
        else:
            # Remove the component from all keys
            for k in list(assignments.keys()):
                assignments[k] = [item for item in assignments[k] if item["Id"] != removed_id]
                if not assignments[k]:
                    assignments.pop(k, None)

        self.write_script_description(
            script_h.path,
            script_h.language,
            assignments,
            script_h.slots,
            configuration_name=selected_configuration,
            description_path=script_h.description_path,
        )

    def remove_component(self, record_id: str) -> None:
        component_record = self.get_part_record_by_id(record_id)
        if not component_record:
            raise ValueError(f"Component with id '{record_id}' not found.")

        # if the component is not a subcomponent, remove it from scripts
        parent_component_info = component_record.parent_component_info
        is_subcomponent = parent_component_info is not None
        if is_subcomponent:
            return self.remove_subcomponent(
                parent_component_id_or_name=parent_component_info.id,
                slot_name=parent_component_info.slot_name,
                subcomponent_id=component_record.id,
                handle_parent_update=True
            )

        if not self.can_remove_component(record_id):
            raise ValueError(f"Cannot remove component '{record_id}' "
                + "because it is assigned to scripts or has subcomponents.")

        for script_h in self.list_scripts():
            description = script_h.load_description()
            for configuration_name in description["Configurations"]:
                self.remove_component_from_script(
                    script_h,
                    component_id=component_record.id,
                    component_key=None,
                    configuration_name=configuration_name,
                )

        for key, subcomponent in component_record.subcomponents.items():
            if not isinstance(subcomponent, list):
                subcomponent = [subcomponent]
            for subc in subcomponent:
                self.remove_subcomponent(
                    record_id, key, subc.id, handle_parent_update=False)
        self.component_data_store.remove_component_folder(component_record.folder)
        self.part_records.pop(component_record.id, None)

    def remove_subcomponent(self,
            parent_component_id_or_name: str, slot_name: str,
            subcomponent_id: str, handle_parent_update: bool = False) -> None:
        parent_component = self.get_part_record_by_id(parent_component_id_or_name)
        if not parent_component:
            raise ValueError(
                f"Parent component with id '{parent_component_id_or_name}' not found.")

        if slot_name not in parent_component.subcomponents:
            raise ValueError(
                f"Slot '{slot_name}' not found in parent component '{parent_component.id}'.")

        msg = f"Subcomponent with id '{subcomponent_id}' not found in slot" + \
                f"'{slot_name}' of parent component '{parent_component.id}'."
        if not self.check_subcomponent_in_slot(
                parent_component.subcomponents, slot_name, subcomponent_id):
            raise ValueError(msg)

        if handle_parent_update:
            parent_component.subcomponents = \
                self.remove_subcomponent_from_slot(
                    parent_component.subcomponents, slot_name, subcomponent_id)
            self.component_data_store.save_description(
                parent_component.folder, parent_component)

        self.component_data_store.remove_subcomponent_folder(
            self.get_part_record_by_id(subcomponent_id).folder)
        self.part_records.pop(subcomponent_id, None)

    def remove_subcomponent_from_slot(self,
            parent_subcomponents, slot_name, subcomponent_id: str) -> None:
        slot_subcomponents = parent_subcomponents[slot_name]
        if isinstance(slot_subcomponents, list):
            remaining_subcomponents = \
                [sub for sub in slot_subcomponents if sub.id != subcomponent_id]
            if remaining_subcomponents:
                parent_subcomponents[slot_name] = remaining_subcomponents
            else:
                parent_subcomponents.pop(slot_name, None)
        else:
            parent_subcomponents.pop(slot_name, None)
        return parent_subcomponents

    def check_subcomponent_in_slot(self,
            parent_subcomponents, slot_name, subcomponent_id: str) -> bool:
        slot_subcomponents = parent_subcomponents[slot_name]
        if isinstance(slot_subcomponents, list):
            if subcomponent_id in [sub.id for sub in slot_subcomponents]:
                return True
        else:
            return slot_subcomponents.id == subcomponent_id

    def duplicate_component(self, record_id: str, new_name: str = None) -> ComponentRecord:

        if not new_name:
            new_name = self.get_part_record_by_id(record_id).name + "_copy"
        new_name = self.resolve_unique_component_name(new_name)

        component_record = self.get_part_record_by_id(record_id)
        if not component_record:
            raise ValueError(f"Component with id '{record_id}' not found.")

        if isinstance(component_record, LinkedComponentRecord):
            raise ValueError(f"Cannot duplicate a linked component: {record_id}")

        duplicated_folder, duplicated_records = \
            self.component_data_store.duplicate_component_folder(component_record.folder, new_name)

        for k, v in duplicated_records.items():
            self.part_records[k] = v

        duplicated_record = self.component_data_store.load_description(duplicated_folder)
        return duplicated_record


    @staticmethod
    def _configuration_component_ids(
        components: dict[str, Any],
    ) -> list[str]:
        component_ids: list[str] = []
        for slot_name, assignment in components.items():
            assignments = (
                assignment if isinstance(assignment, list) else [assignment]
            )
            for item in assignments:
                if (
                    not isinstance(item, dict)
                    or not isinstance(item.get("Id"), str)
                ):
                    raise ValueError(
                        f"Configuration slot {slot_name} contains an invalid "
                        "component assignment."
                    )
                component_ids.append(item["Id"])
        return component_ids


    @staticmethod
    def _rewrite_configuration_component_ids(
        components: dict[str, Any], component_ids: dict[str, str]
    ) -> dict[str, Any]:
        rewritten = copy.deepcopy(components)
        for slot_name, assignment in rewritten.items():
            assignments = (
                assignment if isinstance(assignment, list) else [assignment]
            )
            for item in assignments:
                source_id = item["Id"]
                try:
                    item["Id"] = component_ids[source_id]
                except KeyError as exc:
                    raise ValueError(
                        f"Configuration slot {slot_name} references component "
                        f"{source_id}, which was not copied."
                    ) from exc
        return rewritten


    @staticmethod
    def _component_tree_records(
        source_workspace: "Workspace", root_component: ComponentRecord
    ) -> list[ComponentRecord]:
        records: list[ComponentRecord] = []
        pending = [root_component]
        seen_ids: set[str] = set()
        while pending:
            record = pending.pop()
            if record.id in seen_ids:
                continue
            seen_ids.add(record.id)
            if isinstance(record, LinkedComponentRecord):
                raise ValueError(
                    f"Cannot import linked component {record.name} "
                    f"({record.id})."
                )
            records.append(record)
            for subcomponent in record.subcomponents.values():
                subcomponents = (
                    subcomponent if isinstance(subcomponent, list)
                    else [subcomponent]
                )
                for child_info in subcomponents:
                    child_record = source_workspace.get_part_record_by_id(
                        child_info.id
                    )
                    if child_record is None:
                        raise ValueError(
                            f"Component {record.name} references missing "
                            f"subcomponent {child_info.id}."
                        )
                    pending.append(child_record)
        return records

    def import_script_configuration(
        self,
        source_workspace: "Workspace",
        source_script: ScriptHandle,
        source_configuration_name: str,
        target_script: ScriptHandle,
        target_configuration_name: str | None = None,
    ) -> dict[str, str]:
        """Deep-copy a source configuration and its component trees."""
        target_name = (
            target_configuration_name or source_configuration_name
        ).strip()
        if not target_name:
            raise ValueError("Configuration name cannot be empty.")

        source_description = source_script.load_description()
        source_components = self.script_configuration_components(
            source_description, source_configuration_name
        )
        target_description = target_script.load_description()
        target_configurations = target_description["Configurations"]
        if target_name in target_configurations:
            raise ValueError(
                f"Configuration {target_name} already exists in target script."
            )

        root_ids = self._configuration_component_ids(source_components)
        source_roots: list[ComponentRecord] = []
        source_tree_records: dict[str, ComponentRecord] = {}
        seen_root_ids: set[str] = set()
        for component_id in root_ids:
            if component_id in seen_root_ids:
                continue
            seen_root_ids.add(component_id)
            component = source_workspace.get_part_record_by_id(component_id)
            if component is None:
                raise ValueError(
                    f"Source configuration references missing component "
                    f"{component_id}."
                )
            if isinstance(component, LinkedComponentRecord):
                raise ValueError(
                    f"Cannot import linked component {component.name} "
                    f"({component.id})."
                )
            if component.parent_component_info is not None:
                raise ValueError(
                    f"Source configuration references nested component "
                    f"{component.name} ({component.id}) as a root."
                )
            source_roots.append(component)
            for record in self._component_tree_records(
                source_workspace, component
            ):
                source_tree_records[record.id] = record

        source_names = [record.name for record in source_tree_records.values()]
        if len(source_names) != len(set(source_names)):
            raise ValueError(
                "Source component tree contains duplicate component names."
            )
        target_names = {record.name for record in self.part_records.values()}
        collisions = sorted(set(source_names) & target_names)
        if collisions:
            raise ValueError(
                "Target workspace already contains component names: "
                + ", ".join(collisions)
            )

        copied_folders: list[Path] = []
        original_records = self.part_records.copy()
        copied_root_ids: dict[str, str] = {}
        try:
            with restore_on_failure(
                    files=[target_script.description_path], created_trees=copied_folders):
                for source_root in source_roots:
                    copied_folder, copied_records = (
                        self.component_data_store.duplicate_component_folder(
                            source_root.folder, source_root.name
                        )
                    )
                    copied_folders.append(copied_folder)
                    copied_root = self.component_data_store.load_description(
                        copied_folder
                    )
                    self.part_records.update(copied_records)
                    copied_root_ids[source_root.id] = copied_root.id

                source_name = source_configuration_name or source_description["ActiveConfiguration"]
                target_configurations[target_name] = copy.deepcopy(
                    source_description["Configurations"][source_name])
                target_configurations[target_name]["Components"] = self._rewrite_configuration_component_ids(
                    source_components, copied_root_ids)
                self._write_script_description_payload(
                    target_description, target_script.path,
                    description_path=target_script.description_path,
                )
        except Exception:
            self.part_records.clear()
            self.part_records.update(original_records)
            raise

        return copied_root_ids

    def write_script_description(self,
            script_path: Path, language: str,
            assignments: dict[str, list[str]],
            spec: dict[str, str],
            configuration_name: str | None = None, *, description_path: Path | None = None) -> None:
        existing = self.read_script_description(script_path, description_path=description_path)
        if existing is None:
            description = self.build_assignments_payload(
                script_path,
                language,
                {DEFAULT_CONFIGURATION_NAME: {"Components": assignments}},
                DEFAULT_CONFIGURATION_NAME,
                spec,
            ).to_dict()
        else:
            selected_configuration = configuration_name or existing["ActiveConfiguration"]
            self.script_configuration_components(
                existing, selected_configuration
            )
            existing["Configurations"][selected_configuration]["Components"] = assignments
            existing["Language"] = language
            existing["Spec"] = spec
            description = existing
        self._write_script_description_payload(description, script_path, description_path=description_path)

    def _write_script_description_payload(
        self, description: dict[str, Any], script_path: Path, *, description_path: Path | None = None
    ) -> None:
        description["ScriptPath"] = self._serialize_script_path(script_path, description)
        assignments_path = description_path or self.get_script_description_path(script_path)
        assignments_path.write_text(
            json.dumps(description, indent=4, sort_keys=False),
            encoding="utf-8",
        )

    def write_context(self, name: str, source: str, filename: str | None = None) -> Path:
        target = (self.root / (filename or name)).resolve()
        try:
            target.relative_to(self.root.resolve())
        except ValueError as exc:
            raise ValueError(
                f"Context path must be within the workspace: {self.root}"
            ) from exc
        target.write_text(source, encoding="utf-8")
        return target

    def assign_component_to_script(self,
            script_h: ScriptHandle, component_key: str, record_id: str,
            configuration_name: str | None = None) -> None:
        """
        Assign a component to a script by updating the COMPONENTS dict in the script file.
        Uses read_script_components and write_script_components helpers.
        """
        if not script_h.path.exists():
            raise FileNotFoundError(f"Script not found: {script_h.path}")

        description = script_h.load_description()
        # Append to list for this key, or create new list
        selected_configuration = configuration_name or description["ActiveConfiguration"]
        components = self.script_configuration_components(
            description, selected_configuration
        )
        existing = components.get(component_key)
        record = self.get_part_record_by_id(record_id)
        slot_spec = script_h.slots.get(component_key)
        if slot_spec is None:
            available_slots = ", ".join(sorted(script_h.slots)) or "none"
            raise ValueError(
                f"Slot {component_key} was not found in script "
                f"{script_h.path.name}. Available slots: {available_slots}."
            )
        slot = parse_component_slot_type(slot_spec)
        slot_type = slot.plugin_type
        allow_list = slot.accepts_component_list
        if record.plugin_type != slot_type:
            raise ValueError(f"Plugin type '{record.plugin_name}'"
                + f" does not match slot type '{slot_type}'"
                + f" for slot '{component_key}'.")

        new_item = {
            "Id": record.id,
            "PluginName": record.plugin_name,
        }

        if isinstance(existing, list) and allow_list:
            if not any(item.get("Id") == record.id for item in existing):
                existing.append(new_item)
            components[component_key] = existing
        elif existing is not None:
            # Convert single id to list
            if existing["Id"] == record.id:
                components[component_key] = [existing, new_item]
            else:
                components[component_key] = [existing]
        else:
            components[component_key] = [new_item]
        self.write_script_description(
            script_h.path,
            script_h.language,
            components,
            script_h.slots,
            configuration_name=selected_configuration,
            description_path=script_h.description_path,
        )

    def build_assignments_payload(self,
            script_path: Path, language: str,
            configurations: dict[str, dict[str, Any]],
            active_configuration: str,
            spec: dict[str, str]) -> ScriptDescription:
        return ScriptDescription(
            script_path=script_path,
            language=language,
            configurations=configurations,
            active_configuration=active_configuration,
            spec=spec
        )

    def can_remove_component(self, record_id: str) -> bool:
        for c in self.part_records.values():
            if isinstance(c, LinkedComponentRecord) and c.linked_component_id == record_id:
                return False
        return True



    def _get_slot_type_from_plugin(self, plugin_name: str, slot_name: str) -> str | None:
        parent_plugin_info = \
            self.lib_manager.get_plugin_info_from_lib(plugin_name)

        metadata = parent_plugin_info.get("PluginMetadata", {})
        components = metadata.get("Components", {})
        if slot_name not in components:
            raise ValueError(f"Plugin '{plugin_name}'"
                + f" does not have a component slot named '{slot_name}'")
        if slot_name not in components:
            raise ValueError(f"Plugin '{plugin_name}'"
                + f" does not have a component slot named '{slot_name}'")

        slot = parse_component_slot_type(components[slot_name])
        slot_type = slot.plugin_type
        allow_list = slot.accepts_component_list
        # If it's a list, we don't overwrite; if it's a single component, we can overwrite
        overwrite = not allow_list

        return slot_type, allow_list, overwrite

    def _load_part_records(self):
        self.ensure_parts_layout()
        for record_path in self.component_data_store.iter_component_description_files():
            if record_path.name != "description.json":
                continue
            component_record = self.component_data_store.load_description(record_path.parent)
            self.part_records[component_record.id] = component_record

def open_workspace(ws_path: str | Path, lib_manager: LibraryManager | None = None) -> Workspace:
    root_path = Path(ws_path).expanduser().resolve()
    if not root_path.exists() or not root_path.is_dir():
        raise FileNotFoundError(
            f"Workspace root does not exist or is not a directory: {root_path}")
    workspace = Workspace(root=root_path, lib_manager=lib_manager)
    return workspace

def create_workspace(root: str | Path,
        name: str | None = None, overwrite: bool = False,
        lib_manager: LibraryManager | None = None) -> Workspace:
    root_path = Path(root).expanduser().resolve()
    exists = Workspace.workspace_exists(root_path)
    if exists and not overwrite:
        raise FileExistsError(
            f"Workspace root already exists and is not empty: {root_path}"
        )
    if exists:
        Workspace.clear(root_path)
    root_path.mkdir(parents=True, exist_ok=True)
    workspace = Workspace(root=root_path, lib_manager=lib_manager)
    workspace.ensure_layout()
    default_script_name = name or f"new_{workspace.name}_script"
    extension = language_spec(workspace.default_script_language).extension
    default_script = workspace.root / f"{default_script_name}{extension}"
    if not default_script.exists():
        workspace.create_script(
            script_path_or_name=default_script,
            source=default_script_source(script_path=default_script),
            language=workspace.default_script_language,
        )
    return workspace
