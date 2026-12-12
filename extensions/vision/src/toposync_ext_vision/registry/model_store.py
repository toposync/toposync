from __future__ import annotations

import json
import hashlib
import importlib.metadata
import sys
from functools import lru_cache
import os
import time
from pathlib import Path
from typing import Any

from .builtin_data import OFFICIAL_VISION_MODEL_IDS
from .manifests import ModelManifest, ModelRegistryError


RUNTIME_VALIDATED_TASKS = frozenset({"detection", "segmentation", "classification", "pose", "palm_detection", "hand_landmarks"})


def default_custom_manifest_dir(*, data_dir: str | Path | None = None) -> Path:
    if data_dir is not None:
        return Path(data_dir).expanduser().resolve() / "vision-manifests"

    env_data_dir = str(os.getenv("TOPOSYNC_DATA_DIR") or "").strip()
    if env_data_dir:
        return Path(env_data_dir).expanduser().resolve() / "vision-manifests"

    return (Path.cwd() / ".toposync-data" / "vision-manifests").resolve()


def parse_manifest_text(manifest_text: str) -> dict[str, Any]:
    text = str(manifest_text or "").strip()
    if not text:
        raise ModelRegistryError("manifest_text is required")
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        try:
            import yaml  # type: ignore
        except Exception as exc:  # noqa: BLE001
            raise ModelRegistryError("Manifest must be valid JSON (or install PyYAML for YAML support)") from exc
        payload = yaml.safe_load(text)
    if not isinstance(payload, dict):
        raise ModelRegistryError("Manifest payload must be an object")
    return dict(payload)


def is_official_model_id(model_id: str) -> bool:
    clean = str(model_id or "").strip().lower()
    return clean in OFFICIAL_VISION_MODEL_IDS


def validate_custom_manifest_payload(
    payload: dict[str, Any],
    *,
    artifact_path_override: str = "",
) -> ModelManifest:
    raw = dict(payload or {})
    override = str(artifact_path_override or "").strip()
    if override:
        raw["artifact_path"] = override

    manifest = ModelManifest.model_validate(raw)
    if is_official_model_id(manifest.model_id):
        raise ModelRegistryError(
            f"Custom manifest cannot override first-party model_id '{manifest.model_id}'"
        )
    if manifest.task not in {"detection", "segmentation", "classification", "pose"}:
        raise ModelRegistryError(
            f"Custom manifest task '{manifest.task}' is not supported by the current UI"
        )
    artifact = Path(str(manifest.artifact_path or "")).expanduser()
    if not artifact.is_absolute():
        artifact = (Path.cwd() / artifact).resolve()
    if not artifact.is_file():
        raise ModelRegistryError(f"Model artifact not found: {artifact}")

    raw["artifact_path"] = str(artifact)
    return ModelManifest.model_validate(raw)


def _validate_manifest_runtime(manifest: ModelManifest) -> None:
    if manifest.task in ("palm_detection", "hand_landmarks"):
        from ..processing.runtime_backends.mediapipe_hands import HandModelSession

        HandModelSession(manifest, palm=manifest.task == "palm_detection")
        return
    if manifest.task == "pose":
        from ..processing.runtime_backends import build_pose_backend

        build_pose_backend(manifest)
        return
    if str(manifest.runtime or "").strip().lower() != "onnxruntime":
        return
    if manifest.task == "detection":
        from ..processing.runtime_backends import build_detector_backend

        build_detector_backend(manifest)
        return
    if manifest.task == "segmentation":
        from ..processing.runtime_backends import build_segmenter_backend

        build_segmenter_backend(manifest)
        return
    if manifest.task == "classification":
        from ..processing.runtime_backends import build_classifier_backend

        build_classifier_backend(manifest)
        return
    raise ModelRegistryError(f"Unsupported custom manifest task: {manifest.task}")



def _runtime_identity() -> tuple[str, ...]:
    from ..processing.runtime_backends import available_onnxruntime_execution_providers, resolve_onnxruntime_execution_providers

    versions = []
    for package in ("onnxruntime", "onnxruntime-gpu", "onnxruntime-directml", "opencv-python", "mediapipe"):
        try:
            versions.append(f"{package}={importlib.metadata.version(package)}")
        except importlib.metadata.PackageNotFoundError:
            pass
    available = available_onnxruntime_execution_providers()
    resolved = resolve_onnxruntime_execution_providers()
    module = sys.modules.get("onnxruntime")
    return tuple(versions + [str(getattr(module, "__file__", "")), str(getattr(module, "__version__", ""))] + available + resolved)


@lru_cache(maxsize=64)
def _validation_receipt(manifest_json: str, signature: tuple, runtime_identity: tuple[str, ...]) -> dict[str, Any]:
    # O recibo guarda resultados, nunca sessões; arquivo, manifesto e runtime invalidam a chave.
    manifest = ModelManifest.model_validate_json(manifest_json)
    try:
        primary_digest = ""
        for index, (path, _size, _modified, _changed, expected) in enumerate(signature):
            expected = expected.strip().lower()
            with Path(path).open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            if index == 0:
                primary_digest = digest
            if expected and digest != expected:
                raise ModelRegistryError(f"Checksum mismatch for {Path(path).name}")
        _validate_manifest_runtime(manifest)
        return {"state": "verified", "reason": "ok", "checked_at": time.time(),
                "scope": "artifact_integrity_and_runtime_session", "runtime_identity": list(runtime_identity),
                "sha256": primary_digest, "checksum_source": "upstream_compared" if manifest.sha256.strip() else "locally_computed",
                "artifact_bytes": sum(item[1] for item in signature)}
    except Exception as exc:
        return {"state": "invalid", "reason": str(exc), "checked_at": time.time(),
                "scope": "artifact_integrity_and_runtime_session"}


def model_validation_receipt(manifest: ModelManifest, *, data_dir: str | Path | None = None) -> dict[str, Any]:
    try:
        paths = [(manifest.resolve_artifact_path(), manifest.sha256)]
        paths.extend((path, asset.sha256) for path, asset in manifest.resolve_auxiliary_artifacts(data_dir))
        signature = []
        for path, expected in paths:
            stat = path.stat()
            signature.append((str(path), stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, expected))
        if manifest.task not in RUNTIME_VALIDATED_TASKS or (manifest.runtime != "onnxruntime" and manifest.task != "pose"):
            return {"state": "unverified", "reason": "runtime_validation_unavailable"}
        resolved = manifest.model_copy(update={"artifact_path": str(manifest.resolve_artifact_path())})
        return dict(_validation_receipt(resolved.model_dump_json(), tuple(signature), _runtime_identity()))
    except OSError:
        return {"state": "missing", "reason": "artifact_missing"}


def require_valid_model(manifest: ModelManifest, *, data_dir: str | Path | None = None) -> dict[str, Any]:
    receipt = model_validation_receipt(manifest, data_dir=data_dir)
    if receipt["state"] != "verified":
        raise ModelRegistryError(str(receipt["reason"]))
    return receipt

def _load_existing_manifest(path: Path) -> ModelManifest | None:
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    try:
        return ModelManifest.model_validate(payload)
    except Exception:
        return None


def _provenance_diff(previous: ModelManifest | None, current: ModelManifest) -> dict[str, Any]:
    before = previous.provenance.model_dump(mode="json") if isinstance(previous, ModelManifest) else {}
    after = current.provenance.model_dump(mode="json")
    diff: dict[str, Any] = {}
    for key in sorted(set(before) | set(after)):
        old_value = before.get(key)
        new_value = after.get(key)
        if old_value == new_value:
            continue
        diff[key] = {"before": old_value, "after": new_value}
    return diff


def import_custom_manifest(
    *,
    manifest_text: str,
    artifact_path_override: str = "",
    data_dir: str | Path | None = None,
    replace_existing: bool = False,
    imported_by: dict[str, Any] | None = None,
    imported_via: str = "",
) -> dict[str, Any]:
    manifest = validate_custom_manifest_payload(
        parse_manifest_text(manifest_text),
        artifact_path_override=artifact_path_override,
    )
    if not str(manifest.provenance.origin or "").strip():
        manifest.provenance.origin = "custom_manifest"
    if not str(manifest.provenance.imported_via or "").strip():
        manifest.provenance.imported_via = str(imported_via or "").strip() or "manual_manifest_import"
    if not float(manifest.provenance.imported_at or 0.0):
        manifest.provenance.imported_at = float(time.time())
    if not dict(manifest.provenance.imported_by or {}):
        manifest.provenance.imported_by = dict(imported_by or {})
    if not str(manifest.provenance.source_url or "").strip():
        manifest.provenance.source_url = str(manifest.acquisition.source_url or "").strip()
    _validate_manifest_runtime(manifest)

    target_dir = default_custom_manifest_dir(data_dir=data_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    target_path = target_dir / f"{manifest.model_id}.json"
    existed_before = target_path.exists()
    previous_manifest = _load_existing_manifest(target_path)
    if existed_before and not bool(replace_existing):
        raise ModelRegistryError(
            f"Custom manifest '{manifest.model_id}' already exists. Use replace_existing=true to overwrite it."
        )
    payload = manifest.model_dump(mode="json")
    target_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return {
        "model_id": manifest.model_id,
        "display_name": manifest.display_name,
        "task": manifest.task,
        "runtime": manifest.runtime,
        "artifact_path": str(manifest.resolve_artifact_path()),
        "artifact_exists": manifest.resolve_artifact_path().is_file(),
        "manifest_path": str(target_path),
        "custom": True,
        "replaced": bool(replace_existing and existed_before),
        "provenance": manifest.provenance.model_dump(mode="json"),
        "provenance_diff": _provenance_diff(previous_manifest, manifest)
        if replace_existing and existed_before
        else {},
    }
