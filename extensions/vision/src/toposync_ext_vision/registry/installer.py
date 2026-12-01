from __future__ import annotations

import asyncio
import hashlib
import os
import re
import threading
import time
import uuid
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

import httpx

from .local_build import (
    BuildCancelledError,
    accepted_upstream_sources,
    cleanup_local_builder_workspace,
    cleanup_builder_environment,
    local_build_paths,
    probe_local_builder,
    run_local_builder,
    update_local_build_provenance,
)
from .model_store import require_valid_model, model_validation_receipt
from .manifests import ModelManifest, ModelRegistry, ModelRegistryError, build_default_model_registry


InstallStatus = Literal["queued", "downloading", "verifying", "installing", "canceling", "completed", "failed", "canceled"]


class InstallCancelledError(RuntimeError):
    pass


@lru_cache(maxsize=16)
def _artifact_set_matches(signature: tuple[tuple[str, int, int, int, str], ...]) -> bool:
    # Cache verification only, never sessions; inode replacement/content changes invalidate the signature.
    for path, _size, _modified, _changed, expected in signature:
        with Path(path).open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
                return False
    return True


def _default_data_dir() -> Path:
    raw = str(os.getenv("TOPOSYNC_DATA_DIR") or "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    return (Path.cwd() / ".toposync-data").resolve()


def _sanitize_model_id(model_id: str) -> str:
    return re.sub(r"[^A-Z0-9]+", "_", str(model_id or "").strip().upper()).strip("_")


def _env_for_model(model_id: str, prefix: str) -> str:
    token = _sanitize_model_id(model_id)
    return f"{prefix}_{token}" if token else prefix


def _is_http_url(value: str) -> bool:
    scheme = str(urlparse(value).scheme or "").strip().lower()
    return scheme in {"http", "https"}


def _looks_like_file_url(value: str) -> bool:
    scheme = str(urlparse(value).scheme or "").strip().lower()
    return scheme == "file"


def _file_url_to_path(value: str) -> Path:
    parsed = urlparse(value)
    return Path(parsed.path).expanduser().resolve()


def _coerce_source_value(raw: str) -> tuple[str, str]:
    value = str(raw or "").strip()
    if not value:
        return "", ""
    if _is_http_url(value):
        return "download", value
    if _looks_like_file_url(value):
        return "file_copy", str(_file_url_to_path(value))
    return "file_copy", str(Path(value).expanduser().resolve())


def _resolve_install_source(manifest: ModelManifest) -> tuple[bool, str, str, str]:
    model_id = manifest.model_id
    redistribution_allowed = bool(getattr(manifest.license, "redistribution_allowed", False))
    acquisition_mode = str(getattr(getattr(manifest, "acquisition", None), "mode", "guided_upload") or "guided_upload").strip().lower()
    if str(manifest.runtime or "").strip().lower() not in {"onnxruntime", "opencv_dnn"}:
        return False, "runtime_unsupported", "", ""
    if str(manifest.artifact_format or "").strip().lower() != "onnx":
        return False, "artifact_format_unsupported", "", ""
    if not str(manifest.sha256 or "").strip():
        return False, "checksum_missing", "", ""
    if acquisition_mode == "local_build_assisted":
        return False, "local_build_required", "", ""
    if acquisition_mode != "auto_download":
        return False, "guided_upload_required", "", ""

    specific_source = str(os.getenv(_env_for_model(model_id, "TOPOSYNC_VISION_MODEL_SOURCE")) or "").strip()
    if specific_source:
        source_kind, source_value = _coerce_source_value(specific_source)
        if source_kind == "download" and not redistribution_allowed:
            return False, "license_restricted", source_kind, source_value
        if source_kind == "file_copy" and not Path(source_value).is_file():
            return False, "source_missing", source_kind, source_value
        return True, "configured_source", source_kind, source_value

    specific_url = str(os.getenv(_env_for_model(model_id, "TOPOSYNC_VISION_MODEL_URL")) or "").strip()
    if specific_url:
        if not _is_http_url(specific_url):
            return False, "source_invalid", "download", specific_url
        if not redistribution_allowed:
            return False, "license_restricted", "download", specific_url
        return True, "configured_source", "download", specific_url

    specific_path = str(os.getenv(_env_for_model(model_id, "TOPOSYNC_VISION_MODEL_PATH")) or "").strip()
    if specific_path:
        source_path = Path(specific_path).expanduser().resolve()
        if not source_path.is_file():
            return False, "source_missing", "file_copy", str(source_path)
        return True, "configured_source", "file_copy", str(source_path)

    manifest_source = str(getattr(getattr(manifest, "acquisition", None), "source_url", "") or "").strip()
    if manifest_source:
        source_kind, source_value = _coerce_source_value(manifest_source)
        if source_kind == "download" and not redistribution_allowed:
            return False, "license_restricted", source_kind, source_value
        if source_kind == "file_copy" and not Path(source_value).is_file():
            return False, "source_missing", source_kind, source_value
        return True, "manifest_source", source_kind, source_value

    artifact_name = manifest.resolve_artifact_path().name
    base_dir = str(os.getenv("TOPOSYNC_VISION_OFFICIAL_MODEL_SOURCE_DIR") or "").strip()
    if base_dir:
        source_path = Path(base_dir).expanduser().resolve() / artifact_name
        if source_path.is_file():
            return True, "configured_source", "file_copy", str(source_path)
        return False, "source_missing", "file_copy", str(source_path)

    base_url = str(os.getenv("TOPOSYNC_VISION_OFFICIAL_MODEL_BASE_URL") or "").strip().rstrip("/")
    if base_url:
        if not redistribution_allowed:
            return False, "license_restricted", "download", base_url
        return True, "configured_source", "download", f"{base_url}/{artifact_name}"

    return False, "source_not_configured", "", ""


def _normalize_requested_by(raw: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, Any] = {}
    for key in ("user_id", "username", "display_name", "role"):
        value = str(raw.get(key) or "").strip()
        if value:
            out[key] = value
    if "bypass" in raw:
        out["bypass"] = bool(raw.get("bypass"))
    return out


class VisionModelInstallManager:
    def __init__(self, *, data_dir: str | Path | None = None) -> None:
        self._data_dir = Path(data_dir).expanduser().resolve() if data_dir is not None else _default_data_dir()
        self._lock = threading.Lock()
        self._jobs: dict[str, dict[str, Any]] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._cancel_flags: dict[str, threading.Event] = {}

    def snapshot_jobs(self) -> list[dict[str, Any]]:
        with self._lock:
            jobs = [dict(job) for job in self._jobs.values()]
        jobs.sort(key=lambda item: (-float(item.get("updated_at") or 0.0), str(item.get("model_id") or "")))
        return jobs

    def get_job(self, model_id: str) -> dict[str, Any] | None:
        key = str(model_id or "").strip().lower()
        if not key:
            return None
        with self._lock:
            job = self._jobs.get(key)
            return dict(job) if job is not None else None

    def validation_info(self, manifest: ModelManifest) -> dict[str, Any]:
        return model_validation_receipt(manifest, data_dir=self._data_dir)

    def installation_info(self, manifest: ModelManifest) -> dict[str, Any]:
        return self.acquisition_info(manifest)

    def acquisition_info(
        self,
        manifest: ModelManifest,
        *,
        system_info: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        supported, reason, source_kind, source_value = _resolve_install_source(manifest)
        job = self.get_job(manifest.model_id)
        acquisition = getattr(manifest, "acquisition", None)
        acquisition_mode = str(getattr(acquisition, "mode", "guided_upload") or "guided_upload").strip().lower()
        artifact_source = str(getattr(acquisition, "artifact_source", "onnx_ready") or "onnx_ready").strip().lower()
        checkpoint_url = str(getattr(acquisition, "checkpoint_url", "") or "").strip()
        source_url = str(getattr(acquisition, "source_url", "") or "").strip()
        local_build_source_label = checkpoint_url or source_url
        runtime_id = str(manifest.runtime or "").strip().lower()
        artifact_format = str(manifest.artifact_format or "").strip().lower()
        upload_supported = runtime_id == "onnxruntime" and artifact_format == "onnx"
        guided_upload_reason = "guided_upload_ready"
        if runtime_id != "onnxruntime":
            guided_upload_reason = "runtime_unsupported"
        elif artifact_format != "onnx":
            guided_upload_reason = "artifact_format_unsupported"
        local_build_reason = "local_build_info_only"
        local_build = probe_local_builder(manifest, system_info=system_info, data_dir=self._data_dir)
        artifact_set_complete, artifact_set_reason = None, ""
        if manifest.acquisition.auxiliary_artifacts:
            try:
                paths = [(manifest.resolve_artifact_path(), manifest.sha256)] + [
                    (path, asset.sha256) for path, asset in manifest.resolve_auxiliary_artifacts(self._data_dir)
                ]
                signature = []
                missing = False
                for path, expected in paths:
                    try:
                        stat = path.stat()
                    except FileNotFoundError:
                        missing = True
                        continue
                    signature.append((str(path), stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, expected))
                intact = _artifact_set_matches(tuple(signature))
                artifact_set_complete = intact and not missing
                artifact_set_reason = "artifact_checksum_mismatch" if not intact else "artifact_missing" if missing else "ok"
            except (OSError, ValueError):
                artifact_set_complete, artifact_set_reason = False, "artifact_missing"
        return {
            "artifact_set_complete": artifact_set_complete,
            "artifact_set_reason": artifact_set_reason,
            "acquisition_mode": acquisition_mode or "guided_upload",
            "acquisition_supported": (
                bool(upload_supported)
                if acquisition_mode == "guided_upload"
                else (False if acquisition_mode == "local_build_assisted" else bool(supported))
            ),
            "acquisition_reason": (
                guided_upload_reason
                if acquisition_mode == "guided_upload"
                else (local_build_reason if acquisition_mode == "local_build_assisted" else reason)
            ),
            "acquisition_source_kind": source_kind,
            "acquisition_source_label": source_value,
            "acquisition_artifact_source": artifact_source or "onnx_ready",
            "acquisition_job": job,
            "install_supported": bool(supported),
            "install_reason": reason,
            "install_source_kind": source_kind,
            "install_source_label": source_value,
            "install_job": job,
            "local_build_cost": {key: local_build.get(key) for key in ("minimum_disk_free_bytes", "disk_free_bytes", "environment_bytes", "environment_present", "environment_reusable", "cache_policy")},
            "local_build_supported": bool(local_build.get("supported")),
            "local_build_reason": str(local_build.get("reason") or "").strip(),
            "local_build_backend": str(local_build.get("backend") or "").strip(),
            "local_build_runtime": str(local_build.get("container_runtime") or "").strip(),
            "local_build_source_label": local_build_source_label,
            "local_build_missing_tools": [
                str(item or "").strip()
                for item in list(local_build.get("missing_tools") or [])
                if str(item or "").strip()
            ],
        }

    def cleanup_builder(self, *, model_id: str, acknowledge_cleanup: bool = False,
                        model_registry: ModelRegistry | None = None) -> dict[str, Any]:
        if not acknowledge_cleanup:
            raise ModelRegistryError("Confirm cleanup: future preparation downloads and installs dependencies again")
        registry = model_registry if isinstance(model_registry, ModelRegistry) else build_default_model_registry()
        manifest = registry.get_manifest(model_id)
        if manifest is None or not manifest.model_id.startswith("rfdetr_"):
            raise ModelRegistryError("Cleanup is available only for the shared RF-DETR builder")
        paths = local_build_paths(manifest, data_dir=self._data_dir, job_id="cleanup")
        return cleanup_builder_environment(paths["env_dir"])

    def start_install(
        self,
        *,
        model_id: str,
        force: bool = False,
        mode: str | None = None,
        acknowledge_upstream_terms: bool = False,
        requested_by: dict[str, Any] | None = None,
        model_registry: ModelRegistry | None = None,
    ) -> dict[str, Any]:
        registry = model_registry if isinstance(model_registry, ModelRegistry) else build_default_model_registry()
        manifest = registry.get_manifest(model_id)
        if manifest is None:
            raise ModelRegistryError(f"Unknown vision model_id: {model_id}")
        if manifest.acquisition.explicit_consent_required and not acknowledge_upstream_terms:
            raise ModelRegistryError(f"Model '{manifest.model_id}' requires explicit consent before preparation can start")
        requested_by_payload = _normalize_requested_by(requested_by)

        requested_mode = str(mode or "").strip().lower() or "install"
        if requested_mode == "local_build":
            local_build = probe_local_builder(manifest, data_dir=self._data_dir)
            if not bool(local_build.get("supported")):
                raise ModelRegistryError(
                    f"Model '{manifest.model_id}' cannot be built locally on this machine: "
                    f"{str(local_build.get('reason') or 'unsupported')}"
                )
            return self._start_local_build(manifest=manifest, force=force, requested_by=requested_by_payload)

        supported, reason, source_kind, source_value = _resolve_install_source(manifest)
        if not supported:
            raise ModelRegistryError(f"Model '{manifest.model_id}' cannot be installed automatically: {reason}")

        key = manifest.model_id
        existing_artifact = manifest.resolve_artifact_path().is_file()
        active_statuses = {"queued", "downloading", "verifying", "installing", "canceling"}

        with self._lock:
            existing = self._jobs.get(key)
            if existing is not None and str(existing.get("status") or "") in active_statuses:
                return dict(existing)
            now = time.time()
            job = {
                "job_id": uuid.uuid4().hex,
                "model_id": manifest.model_id,
                "display_name": manifest.display_name,
                "artifact_path": str(manifest.resolve_artifact_path()),
                "status": "queued",
                "phase": "queued",
                "progress_pct": 0.0,
                "bytes_completed": 0,
                "bytes_total": 0,
                "source_kind": source_kind,
                "upstream_terms_acknowledged": bool(acknowledge_upstream_terms),
                "source_label": source_value,
                "requested_by": requested_by_payload,
                "error": None,
                "started_at": now,
                "updated_at": now,
                "finished_at": None,
            }
            self._jobs[key] = job
            self._cancel_flags[key] = threading.Event()
            task = asyncio.create_task(
                self._run_install(manifest=manifest, source_kind=source_kind, source_value=source_value,
                                  reuse_existing=existing_artifact and not force, force=force),
                name=f"vision-model-install:{manifest.model_id}",
            )
            self._tasks[key] = task
            task.add_done_callback(lambda _task, model_key=key: self._mark_task_finished(model_key))
            return dict(job)

    def _start_local_build(self, *, manifest: ModelManifest, force: bool, requested_by: dict[str, Any]) -> dict[str, Any]:
        key = manifest.model_id
        checkpoint_url = str(getattr(getattr(manifest, "acquisition", None), "checkpoint_url", "") or "").strip()
        source_url = str(getattr(getattr(manifest, "acquisition", None), "source_url", "") or "").strip()
        source_label = checkpoint_url or source_url
        existing_artifact = manifest.resolve_artifact_path().is_file()
        active_statuses = {"queued", "downloading", "verifying", "installing", "canceling"}

        with self._lock:
            existing = self._jobs.get(key)
            if existing is not None and str(existing.get("status") or "") in active_statuses:
                return dict(existing)
            if existing_artifact and not force:
                require_valid_model(manifest, data_dir=self._data_dir)
                ready = self._jobs.get(key) or {}
                job_id = str(ready.get("job_id") or uuid.uuid4().hex)
                paths = local_build_paths(manifest, data_dir=self._data_dir, job_id=job_id)
                ready.update(
                    {
                        "job_id": job_id,
                        "model_id": manifest.model_id,
                        "display_name": manifest.display_name,
                        "artifact_path": str(manifest.resolve_artifact_path()),
                        "status": "completed",
                        "phase": "already_ready",
                        "progress_pct": 100.0,
                        "bytes_completed": int(ready.get("bytes_completed") or 0),
                        "bytes_total": int(ready.get("bytes_total") or 0),
                        "source_kind": "local_build",
                        "source_label": source_label,
                        "accepted_source_labels": list(ready.get("accepted_source_labels") or accepted_upstream_sources(manifest)),
                        "requested_by": dict(ready.get("requested_by") or requested_by),
                        "provenance_path": str(ready.get("provenance_path") or paths["provenance_path"]),
                        "build_log_path": str(ready.get("build_log_path") or paths["build_log_path"]),
                        "export_log_path": str(ready.get("export_log_path") or paths["export_log_path"]),
                        "output_sha256": str(ready.get("output_sha256") or "").strip(),
                        "error": None,
                        "started_at": float(ready.get("started_at") or time.time()),
                        "updated_at": float(time.time()),
                        "finished_at": float(time.time()),
                    }
                )
                self._jobs[key] = ready
                return dict(ready)

            now = time.time()
            job_id = uuid.uuid4().hex
            paths = local_build_paths(manifest, data_dir=self._data_dir, job_id=job_id)
            job = {
                "job_id": job_id,
                "model_id": manifest.model_id,
                "display_name": manifest.display_name,
                "artifact_path": str(manifest.resolve_artifact_path()),
                "status": "queued",
                "phase": "queued",
                "progress_pct": 0.0,
                "bytes_completed": 0,
                "bytes_total": 0,
                "source_kind": "local_build",
                "upstream_terms_acknowledged": True,
                "source_label": source_label,
                "accepted_source_labels": accepted_upstream_sources(manifest),
                "requested_by": requested_by,
                "provenance_path": str(paths["provenance_path"]),
                "build_log_path": str(paths["build_log_path"]),
                "export_log_path": str(paths["export_log_path"]),
                "output_sha256": "",
                "error": None,
                "started_at": now,
                "updated_at": now,
                "finished_at": None,
            }
            self._jobs[key] = job
            self._cancel_flags[key] = threading.Event()
            task = asyncio.create_task(
                self._run_local_build(manifest=manifest, job_id=job["job_id"], requested_by=requested_by),
                name=f"vision-model-local-build:{manifest.model_id}",
            )
            self._tasks[key] = task
            task.add_done_callback(lambda _task, model_key=key: self._mark_task_finished(model_key))
            return dict(job)

    def _mark_task_finished(self, model_id: str) -> None:
        with self._lock:
            self._tasks.pop(str(model_id or "").strip().lower(), None)
            self._cancel_flags.pop(str(model_id or "").strip().lower(), None)

    def _cancel_flag(self, model_id: str) -> threading.Event | None:
        key = str(model_id or "").strip().lower()
        if not key:
            return None
        with self._lock:
            return self._cancel_flags.get(key)

    def cancel_install(
        self,
        *,
        model_id: str,
        requested_by: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        key = str(model_id or "").strip().lower()
        if not key:
            raise ModelRegistryError("model_id is required")
        active_statuses = {"queued", "downloading", "verifying", "installing", "canceling"}
        with self._lock:
            job = dict(self._jobs.get(key) or {})
            if not job:
                raise ModelRegistryError(f"No install job exists for model '{model_id}'")
            if str(job.get("status") or "") not in active_statuses:
                raise ModelRegistryError(f"Model '{model_id}' has no active install job to cancel")
            cancel_flag = self._cancel_flags.get(key)
            if cancel_flag is not None:
                cancel_flag.set()
            job["status"] = "canceling"
            job["phase"] = "cancel_requested"
            job["requested_cancel_by"] = _normalize_requested_by(requested_by)
            job["updated_at"] = float(time.time())
            self._jobs[key] = job
            return dict(job)

    def retry_install(
        self,
        *,
        model_id: str,
        requested_by: dict[str, Any] | None = None,
        model_registry: ModelRegistry | None = None,
    ) -> dict[str, Any]:
        registry = model_registry if isinstance(model_registry, ModelRegistry) else build_default_model_registry()
        manifest = registry.get_manifest(model_id)
        if manifest is None:
            raise ModelRegistryError(f"Unknown vision model_id: {model_id}")
        existing = self.get_job(model_id) or {}
        status = str(existing.get("status") or "").strip()
        if status in {"queued", "downloading", "verifying", "installing", "canceling"}:
            raise ModelRegistryError(f"Model '{model_id}' already has an active install job")
        if status not in {"failed", "canceled"}:
            raise ModelRegistryError("Retry requires a failed or canceled install job")
        retry_mode = "local_build" if str(existing.get("source_kind") or "").strip() == "local_build" else ""
        if not retry_mode and str(getattr(getattr(manifest, "acquisition", None), "mode", "") or "").strip().lower() == "local_build_assisted":
            retry_mode = "local_build"
        if (retry_mode == "local_build" or manifest.acquisition.explicit_consent_required) and not existing.get("upstream_terms_acknowledged"):
            raise ModelRegistryError("Local build retry requires previously acknowledged upstream terms")
        return self.start_install(
            model_id=model_id,
            force=True,
            mode=retry_mode,
            acknowledge_upstream_terms=bool(existing.get("upstream_terms_acknowledged")),
            requested_by=_normalize_requested_by(requested_by) or dict(existing.get("requested_by") or {}),
            model_registry=registry,
        )

    def _update_job(self, model_id: str, **patch: Any) -> None:
        key = str(model_id or "").strip().lower()
        if not key:
            return
        with self._lock:
            current = dict(self._jobs.get(key) or {})
            if "progress_pct" in patch and int(current.get("files_total") or 1) > 1:
                total = int(current["files_total"])
                index = int(patch.get("file_index", current.get("file_index", 0)))
                patch["progress_pct"] = min(100.0, (index * 100.0 + float(patch["progress_pct"])) / total)
            if "progress_mode" not in patch:
                phase = str(patch.get("phase", current.get("phase", "")))
                patch["progress_mode"] = "determinate" if phase in {"completed", "already_ready"} or (phase in {"downloading", "copying", "verifying", "verifying_output"} and int(patch.get("bytes_total", current.get("bytes_total", 0)) or 0) > 0) else "indeterminate"
            if int(patch.get("bytes_completed", 0)) > int(current.get("bytes_completed", 0)):
                patch["last_activity_at"] = time.time()
                patch["activity_kind"] = "bytes"
            current.update(patch)
            current["updated_at"] = float(time.time())
            self._jobs[key] = current

    def _ensure_not_cancelled(self, model_id: str) -> None:
        flag = self._cancel_flag(model_id)
        if flag is not None and flag.is_set():
            raise InstallCancelledError(f"Install canceled for {model_id}")

    async def _run_install(self, *, manifest: ModelManifest, source_kind: str, source_value: str, reuse_existing: bool = False, force: bool = False) -> None:
        temp_path = None
        try:
            artifacts = [(manifest, source_kind, source_value, reuse_existing)]
            for target, asset in manifest.resolve_auxiliary_artifacts(self._data_dir):
                kind, source = _coerce_source_value(asset.source_url)
                if kind == "download" and not manifest.license.redistribution_allowed:
                    raise ModelRegistryError("Auxiliary artifact download is license restricted")
                candidate = manifest.model_copy(update={"artifact_path": str(target), "sha256": asset.sha256, "task": "embedding"})
                artifacts.append((candidate, kind, source, target.is_file() and not force))
            self._update_job(manifest.model_id, files_total=len(artifacts), files_completed=0, file_index=0)
            all_reused = True
            for index, (candidate, kind, source, reuse) in enumerate(artifacts):
                all_reused = all_reused and reuse
                self._ensure_not_cancelled(manifest.model_id)
                target_path = candidate.resolve_artifact_path()
                temp_path = target_path.with_name(f"{target_path.name}.{uuid.uuid4().hex}.part")
                target_path.parent.mkdir(parents=True, exist_ok=True)
                self._update_job(manifest.model_id, file_index=index)
                if not reuse:
                    self._update_job(manifest.model_id,
                        status="downloading" if kind == "download" else "installing",
                        phase="downloading" if kind == "download" else "copying", progress_pct=1.0)
                    if kind == "download":
                        await self._download_file(source, temp_path, manifest.model_id)
                    else:
                        await asyncio.to_thread(self._copy_file, Path(source), temp_path, manifest.model_id)
                self._ensure_not_cancelled(manifest.model_id)
                self._update_job(manifest.model_id, status="verifying", phase="verifying", progress_pct=85.0)
                candidate_path = target_path if reuse else temp_path
                digest = await asyncio.to_thread(self._sha256_file, candidate_path, manifest.model_id)
                expected = str(candidate.sha256 or "").strip().lower()
                if expected and digest.lower() != expected:
                    raise RuntimeError(f"Checksum mismatch for {candidate_path.name}: expected {expected}, got {digest.lower()}")
                if candidate.task in {"detection", "segmentation", "classification", "pose", "palm_detection", "hand_landmarks"}:
                    from .model_store import _validate_manifest_runtime
                    await asyncio.to_thread(_validate_manifest_runtime,
                        candidate.model_copy(update={"artifact_path": str(candidate_path.resolve())}))
                self._ensure_not_cancelled(manifest.model_id)
                self._update_job(manifest.model_id, status="installing", phase="finalizing", progress_pct=97.0)
                if not reuse:
                    os.replace(temp_path, target_path)
                self._update_job(manifest.model_id, files_completed=index + 1, progress_pct=100.0)
            if manifest.task in {"detection", "segmentation", "classification", "pose"}:
                await asyncio.to_thread(require_valid_model, manifest, data_dir=self._data_dir)
            self._update_job(manifest.model_id, status="completed",
                phase="already_ready" if all_reused else "completed", progress_pct=100.0,
                finished_at=float(time.time()), error=None)
        except InstallCancelledError:
            self._update_job(
                manifest.model_id,
                status="canceled",
                phase="canceled",
                error="Canceled by user",
                finished_at=float(time.time()),
            )
            try:
                if temp_path is not None and temp_path.exists():
                    temp_path.unlink()
            except Exception:
                pass
        except Exception as exc:  # noqa: BLE001
            self._update_job(
                manifest.model_id,
                status="failed",
                phase="failed",
                error=str(exc),
                finished_at=float(time.time()),
            )
            try:
                if temp_path is not None and temp_path.exists():
                    temp_path.unlink()
            except Exception:
                pass

    async def _run_local_build(self, *, manifest: ModelManifest, job_id: str, requested_by: dict[str, Any]) -> None:
        target_path = manifest.resolve_artifact_path()
        workspace_dir = ""
        provenance_path = ""
        try:
            self._ensure_not_cancelled(manifest.model_id)
            target_path.parent.mkdir(parents=True, exist_ok=True)

            def _progress(patch: dict[str, Any]) -> None:
                clean = {key: value for key, value in dict(patch or {}).items() if value is not None}
                self._update_job(manifest.model_id, **clean)

            result = await asyncio.to_thread(
                run_local_builder,
                manifest,
                data_dir=self._data_dir,
                job_id=job_id,
                requested_by=requested_by,
                on_progress=_progress,
                cancel_check=lambda: bool(self._cancel_flag(manifest.model_id) and self._cancel_flag(manifest.model_id).is_set()),
            )
            workspace_dir = str(result.get("workspace_dir") or "").strip()
            existing_job = self.get_job(manifest.model_id) or {}
            provenance_path = str(result.get("provenance_path") or existing_job.get("provenance_path") or "").strip()
            self._update_job(
                manifest.model_id,
                provenance_path=provenance_path,
                build_log_path=str(result.get("build_log_path") or existing_job.get("build_log_path") or "").strip(),
                export_log_path=str(result.get("export_log_path") or existing_job.get("export_log_path") or "").strip(),
            )
            built_path = Path(str(result.get("output_path") or "")).expanduser().resolve()
            if not built_path.is_file():
                raise FileNotFoundError(f"Local build output not found for {manifest.model_id}: {built_path}")

            self._ensure_not_cancelled(manifest.model_id)
            self._update_job(manifest.model_id, status="verifying", phase="verifying_output", progress_pct=88.0)
            digest = await asyncio.to_thread(self._sha256_file, built_path, manifest.model_id)
            expected = str(manifest.sha256 or "").strip().lower()
            if expected and digest.lower() != expected:
                raise RuntimeError(
                    f"Checksum mismatch for {manifest.model_id}: expected {expected}, got {digest.lower()}"
                )
            await asyncio.to_thread(require_valid_model, manifest.model_copy(update={"artifact_path": str(built_path)}), data_dir=self._data_dir)
            self._update_job(manifest.model_id, output_sha256=digest.lower())
            if provenance_path:
                await asyncio.to_thread(
                    update_local_build_provenance,
                    provenance_path,
                    {
                        "requested_by": requested_by,
                        "output_sha256": digest.lower(),
                        "verified_at": float(time.time()),
                    },
                )

            self._ensure_not_cancelled(manifest.model_id)
            self._update_job(manifest.model_id, status="installing", phase="registering_artifact", progress_pct=97.0)
            os.replace(built_path, target_path)
            await asyncio.to_thread(require_valid_model, manifest, data_dir=self._data_dir)
            self._update_job(manifest.model_id, status="installing", phase="cleaning_up", progress_pct=99.0)
            if workspace_dir:
                await asyncio.to_thread(cleanup_local_builder_workspace, workspace_dir)
            if provenance_path:
                await asyncio.to_thread(
                    update_local_build_provenance,
                    provenance_path,
                    {
                        "final_artifact_path": str(target_path),
                        "registered_at": float(time.time()),
                        "status": "completed",
                    },
                )
            self._update_job(
                manifest.model_id,
                status="completed",
                phase="completed",
                progress_pct=100.0,
                finished_at=float(time.time()),
                error=None,
            )
        except (InstallCancelledError, BuildCancelledError):
            if provenance_path:
                try:
                    await asyncio.to_thread(
                        update_local_build_provenance,
                        provenance_path,
                        {
                            "status": "canceled",
                            "error": "Canceled by user",
                            "finished_at": float(time.time()),
                        },
                    )
                except Exception:
                    pass
            self._update_job(
                manifest.model_id,
                status="canceled",
                phase="canceled",
                error="Canceled by user",
                finished_at=float(time.time()),
            )
            if workspace_dir:
                try:
                    await asyncio.to_thread(cleanup_local_builder_workspace, workspace_dir)
                except Exception:
                    pass
        except Exception as exc:  # noqa: BLE001
            if provenance_path:
                try:
                    await asyncio.to_thread(
                        update_local_build_provenance,
                        provenance_path,
                        {
                            "status": "failed",
                            "error": str(exc),
                            "finished_at": float(time.time()),
                        },
                    )
                except Exception:
                    pass
            self._update_job(
                manifest.model_id,
                status="failed",
                phase="failed",
                error=str(exc),
                finished_at=float(time.time()),
            )
            if workspace_dir:
                try:
                    await asyncio.to_thread(cleanup_local_builder_workspace, workspace_dir)
                except Exception:
                    pass

    async def _download_file(self, url: str, target_path: Path, model_id: str) -> None:
        async with httpx.AsyncClient(follow_redirects=True, timeout=None) as client:
            async with client.stream("GET", url) as response:
                if response.status_code >= 300:
                    raise RuntimeError(f"Download failed: {response.status_code} {response.text}")
                total = int(response.headers.get("content-length") or 0)
                completed = 0
                self._update_job(model_id, bytes_total=total, bytes_completed=0, progress_pct=2.0)
                with target_path.open("wb") as handle:
                    async for chunk in response.aiter_bytes():
                        self._ensure_not_cancelled(model_id)
                        if not chunk:
                            continue
                        handle.write(chunk)
                        completed += len(chunk)
                        progress = 2.0
                        if total > 0:
                            progress = min(82.0, 2.0 + (float(completed) / float(total)) * 80.0)
                        self._update_job(
                            model_id,
                            bytes_total=total,
                            bytes_completed=completed,
                            progress_pct=progress,
                        )

    def _copy_file(self, source_path: Path, target_path: Path, model_id: str) -> None:
        if not source_path.is_file():
            raise FileNotFoundError(f"Install source not found: {source_path}")
        total = int(source_path.stat().st_size or 0)
        completed = 0
        self._update_job(model_id, bytes_total=total, bytes_completed=0, progress_pct=2.0)
        with source_path.open("rb") as src, target_path.open("wb") as dst:
            while True:
                self._ensure_not_cancelled(model_id)
                chunk = src.read(1024 * 1024)
                if not chunk:
                    break
                dst.write(chunk)
                completed += len(chunk)
                progress = 2.0
                if total > 0:
                    progress = min(82.0, 2.0 + (float(completed) / float(total)) * 80.0)
                self._update_job(
                    model_id,
                    bytes_total=total,
                    bytes_completed=completed,
                    progress_pct=progress,
                )

    def _sha256_file(self, target_path: Path, model_id: str) -> str:
        hasher = hashlib.sha256()
        total = int(target_path.stat().st_size or 0)
        completed = 0
        with target_path.open("rb") as handle:
            while True:
                self._ensure_not_cancelled(model_id)
                chunk = handle.read(1024 * 1024)
                if not chunk:
                    break
                hasher.update(chunk)
                completed += len(chunk)
                progress = 85.0
                if total > 0:
                    progress = min(96.0, 85.0 + (float(completed) / float(total)) * 11.0)
                self._update_job(
                    model_id,
                    bytes_total=total,
                    bytes_completed=completed,
                    progress_pct=progress,
                )
        return hasher.hexdigest()


_DEFAULT_MANAGERS: dict[str, VisionModelInstallManager] = {}


def get_default_model_install_manager(*, data_dir: str | Path | None = None) -> VisionModelInstallManager:
    base_dir = Path(data_dir).expanduser().resolve() if data_dir is not None else _default_data_dir()
    key = str(base_dir)
    manager = _DEFAULT_MANAGERS.get(key)
    if manager is None:
        manager = VisionModelInstallManager(data_dir=base_dir)
        _DEFAULT_MANAGERS[key] = manager
    return manager


def install_model_via_default_manager(
    *,
    model_id: str,
    force: bool = False,
    mode: str | None = None,
    acknowledge_upstream_terms: bool = False,
    requested_by: dict[str, Any] | None = None,
    data_dir: str | Path | None = None,
    model_registry: ModelRegistry | None = None,
) -> dict[str, Any]:
    manager = get_default_model_install_manager(data_dir=data_dir)
    return manager.start_install(
        model_id=model_id,
        force=force,
        mode=mode,
        acknowledge_upstream_terms=acknowledge_upstream_terms,
        requested_by=requested_by,
        model_registry=model_registry,
    )
