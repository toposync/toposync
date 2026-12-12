"""Dependências de câmera permanecem sob o contrato de identidade da extensão."""
from __future__ import annotations

import copy
import json
import math
import re
from pathlib import Path, PurePosixPath
from fastapi import HTTPException

from .source_panorama import _identity, _geometry_identity, _artifact_identity_matches, PanoramaCrop

_EXTENSION = "com.toposync.cameras"
_IDENTIFIER = re.compile(r"^[a-f0-9]{32}$")


def _strings(value):
    if isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)
    elif isinstance(value, str):
        yield value


def _references(value, key):
    if isinstance(value, dict):
        identifier = value.get(key)
        if isinstance(identifier, str) and _IDENTIFIER.fullmatch(identifier):
            yield identifier
        for item in value.values():
            yield from _references(item, key)
    elif isinstance(value, list):
        for item in value:
            yield from _references(item, key)


def _record_files(record):
    yield from record.get("_files", {}).values()
    for capture in record.get("_captures") or record.get("_checkpoint", {}).get("captures", []):
        if isinstance(capture, dict) and isinstance(capture.get("path"), str):
            yield capture["path"]


class CameraCompositionPackage:
    def __init__(self, service):
        self.service = service

    def choices(self, request, config):
        choices = []
        for camera in config.settings.extensions.get(_EXTENSION, {}).get("devices", []):
            try:
                self.service._authorize(request, camera["id"], write=True)
            except HTTPException as exc:
                if exc.status_code == 403:
                    continue
                raise
            for source in camera.get("sources", []):
                choices.append({"id": f'{camera["id"]}/{source["id"]}',
                                "name": f'{camera.get("name", camera["id"])} / {source.get("name", source["id"])}'})
        return choices

    def portable_record(self, name, record):
        if not name.startswith("runtime/cameras/") or not name.endswith("/job.json"):
            return record
        directory = self.service.store.paths.data_dir / PurePosixPath(name).parent
        def relative(value):
            if isinstance(value, dict):
                return {key: relative(item) for key, item in value.items()}
            if isinstance(value, list):
                return [relative(item) for item in value]
            if isinstance(value, str) and Path(value).is_absolute() and Path(value).is_relative_to(directory):
                # O mesmo arquivo acompanha o pacote com hash; identidade óptica permanece intacta.
                return Path(value).relative_to(directory).as_posix()
            return value
        return relative(record)

    def export(self, request, config, composition):
        settings = config.settings.extensions.get(_EXTENSION, {})
        camera_ids = {element.props.get("camera_id") for element in composition.elements}
        dependencies, directories, files = [], set(), set()
        root = self.service.store.paths.data_dir
        panorama_root = root / "runtime/cameras/panorama"
        source_root = root / "runtime/cameras/source-panorama"
        known = {camera["id"] for camera in settings.get("devices", [])}
        if camera_ids - known - {None, ""}:
            raise ValueError("composition_camera_missing")
        for camera in settings.get("devices", []):
            if camera["id"] not in camera_ids:
                continue
            self.service._authorize(request, camera["id"])
            for source in camera.get("sources", []):
                pointer = copy.deepcopy(source.get("metadata", {}).get("panorama", {}))
                dependencies.append({
                    "camera_id": camera["id"], "source_id": source["id"],
                    "identity": _identity(camera, source), "geometry_identity": _geometry_identity(camera, source),
                    "panorama": pointer,
                })
                references = list(_strings(pointer))
                properties = [element.props for element in composition.elements if element.props.get("camera_id") == camera["id"]]
                references.extend(_strings(properties))
                for identifier in {
                    identifier for key in ("artifact_id", "source_artifact_id")
                    for identifier in _references([pointer, properties], key)
                }:
                    directory = source_root / "artifacts" / identifier
                    directories.add(directory)
                    files.add((directory / "artifact.json").relative_to(root).as_posix())
                for identifier in _references(properties, "job_id"):
                    directory = panorama_root / identifier
                    directories.add(directory)
                    files.add((directory / "job.json").relative_to(root).as_posix())
                for identifier in references:
                    if not _IDENTIFIER.fullmatch(identifier):
                        continue
                    for directory in [panorama_root / identifier, source_root / "artifacts" / identifier]:
                        if directory.is_dir():
                            directories.add(directory)
                            artifact_file = directory / "artifact.json"
                            if artifact_file.is_file():
                                artifact = json.loads(artifact_file.read_text())
                                job_id = artifact.get("_job_id", "")
                                if _IDENTIFIER.fullmatch(job_id):
                                    directories.add(source_root / "jobs" / job_id)
                                    files.add((source_root / "jobs" / job_id / "job.json").relative_to(root).as_posix())
        checked = set()
        while directories - checked:
            directory = next(iter(directories - checked))
            checked.add(directory)
            for path in directory.rglob("*"):
                if path.is_symlink():
                    raise ValueError("symbolic_link_not_allowed")
                if path.is_file():
                    if path.suffix.lower() not in {".json", ".png", ".jpg", ".jpeg", ".npz", ".npy"}:
                        raise ValueError("unsupported_panorama_file")
                    files.add(path.relative_to(root).as_posix())
                    if path.name in {"artifact.json", "job.json"}:
                        record = json.loads(path.read_text())
                        if record.get("status", record.get("state")) in {
                            "queued", "preparing", "exploring", "capturing", "returning", "processing", "stopping",
                        }:
                            raise ValueError("panorama_capture_must_finish_before_export")
                        for filename in _record_files(record):
                            if isinstance(filename, str):
                                files.add((directory / filename).relative_to(root).as_posix())
                        for identifier in _references(record, "source_artifact_id"):
                            referenced = source_root / "artifacts" / identifier
                            directories.add(referenced)
                            files.add((referenced / "artifact.json").relative_to(root).as_posix())
                        if path.name == "artifact.json" and isinstance(record.get("_job_id"), str) and _IDENTIFIER.fullmatch(record["_job_id"]):
                            referenced = source_root / "jobs" / record["_job_id"]
                            directories.add(referenced)
                            files.add((referenced / "job.json").relative_to(root).as_posix())
        return {"sources": dependencies}, files

    def validate(self, payload, composition, files, missing):
        pairs = {(item["camera_id"], item["source_id"]) for item in payload["sources"]}
        dependencies = {(item["camera_id"], item["source_id"]): item for item in payload["sources"]}
        pending = []
        references = [payload, [element.props for element in composition.elements]]
        roots = {f"runtime/cameras/source-panorama/artifacts/{identifier}"
                 for key in ("artifact_id", "source_artifact_id") for identifier in _references(references, key)}
        roots.update(f"runtime/cameras/panorama/{identifier}" for identifier in _references(references[1], "job_id"))
        checked = set()
        while roots - checked:
            directory = next(iter(roots - checked))
            checked.add(directory)
            source_artifact = "/source-panorama/artifacts/" in directory
            legacy = "/panorama/" in directory
            name = f"{directory}/{'artifact' if source_artifact else 'job'}.json"
            if name not in files:
                if name not in missing:
                    raise ValueError("package_panorama_record_missing")
                continue
            try:
                record = json.loads(files[name])
                if (not isinstance(record, dict) or record.get("id") != directory.rsplit("/", 1)[1]
                        or (record.get("camera_id"), record.get("source_id")) not in pairs):
                    raise ValueError("invalid_panorama_record")
                if record.get("status", record.get("state")) in {
                    "queued", "preparing", "exploring", "capturing", "returning", "processing", "stopping",
                }:
                    raise ValueError("panorama_capture_must_finish_before_export")
                if source_artifact:
                    if not isinstance(record.get("_files"), dict):
                        raise ValueError("invalid_panorama_record")
                    PanoramaCrop.model_validate(record["crop"])
                    job_id = record.get("_job_id")
                    if not isinstance(job_id, str) or not _IDENTIFIER.fullmatch(job_id):
                        raise ValueError("invalid_panorama_record")
                    roots.add(f"runtime/cameras/source-panorama/jobs/{job_id}")
                    self.service._public_artifact(record)
                    dependency = dependencies[(record["camera_id"], record["source_id"])]
                    if not _artifact_identity_matches(record, dependency["identity"], dependency["geometry_identity"]):
                        pending.append(f"source_calibration_already_divergent:{name}")
                elif legacy:
                    if (record.get("composition_id") != composition.id or
                            record.get("element_id") not in {item.id for item in composition.elements} or
                            type(record.get("revision")) is not int):
                        raise ValueError("invalid_panorama_record")
                    roots.update(f"runtime/cameras/source-panorama/artifacts/{identifier}"
                                 for identifier in _references(record, "source_artifact_id"))
                else:
                    if (type(record.get("created_at")) not in (int, float) or
                            not math.isfinite(record["created_at"])):
                        raise ValueError("invalid_panorama_record")
                    self.service._public_job(record)
                for filename in _record_files(record):
                    if not isinstance(filename, str) or PurePosixPath(filename).is_absolute() or ".." in PurePosixPath(filename).parts:
                        raise ValueError("invalid_panorama_record")
                    required = f"{directory}/{filename}"
                    if required not in files and required not in missing:
                        raise ValueError("package_panorama_file_missing")
            except (KeyError, TypeError, AttributeError) as exc:
                raise ValueError("invalid_panorama_record") from exc
        if any(name.startswith("runtime/") and not any(name.startswith(f"{root}/") for root in roots) for name in files):
            raise ValueError("unreferenced_panorama_record")
        return pending

    def prepare(self, request, payload, mapping, composition, config):
        pending = []
        settings = config.settings.extensions.get(_EXTENSION, {})
        targets = {}
        for camera in settings.get("devices", []):
            for source in camera.get("sources", []):
                targets[f'{camera["id"]}/{source["id"]}'] = (camera, source)
        camera_mapping = {}
        source_mapping = {}
        for dependency in payload["sources"]:
            pointer = dependency.get("panorama", {})
            if type(pointer.get("revision", 0)) is not int:
                raise ValueError("invalid_panorama_pointer")
            for name in ("active", "previous", "candidate"):
                reference = pointer.get(name)
                if reference is not None:
                    if not isinstance(reference, dict) or not _IDENTIFIER.fullmatch(str(reference.get("artifact_id", ""))):
                        raise ValueError("invalid_panorama_pointer")
                    if "crop" in reference:
                        PanoramaCrop.model_validate(reference["crop"])
            original = f'{dependency["camera_id"]}/{dependency["source_id"]}'
            selected = mapping.get(original)
            if not isinstance(selected, str) or selected not in targets:
                raise ValueError(f"explicit_source_mapping_required:{original}")
            camera, source = targets[selected]
            self.service._authorize(request, camera["id"], write=True)
            old_camera = dependency["camera_id"]
            if old_camera in camera_mapping and camera_mapping[old_camera] != camera["id"]:
                raise ValueError("source_mapping_camera_mismatch")
            camera_mapping[old_camera] = camera["id"]
            source_mapping[(old_camera, dependency["source_id"])] = source["id"]
            identity_matches = _artifact_identity_matches(
                {"_identity": dependency["identity"], "_geometry_identity": dependency["geometry_identity"]},
                _identity(camera, source), _geometry_identity(camera, source),
            )
            if not identity_matches:
                pending.append(f"calibration_identity_review:{original}")
            elif pointer:
                metadata = source.setdefault("metadata", {})
                existing = metadata.get("panorama")
                if existing and existing != pointer:
                    raise ValueError(f"panorama_pointer_collision:{selected}")
                metadata["panorama"] = copy.deepcopy(pointer)
        def remap(value, old_camera):
            if isinstance(value, dict):
                return {key: (camera_mapping.get(item, item) if key == "camera_id"
                              else source_mapping.get((old_camera, item), item) if key == "source_id"
                              else remap(item, old_camera)) for key, item in value.items()}
            if isinstance(value, list):
                return [remap(item, old_camera) for item in value]
            return value
        for element in composition.elements:
            old_camera = element.props.get("camera_id")
            if old_camera:
                element.props = remap(element.props, old_camera)
        # Assinaturas dos registros não são reescritas para validar outra geometria.
        return pending
