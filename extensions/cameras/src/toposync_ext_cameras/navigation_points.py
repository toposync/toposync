"""Camera-owned point catalog and durable preparation intents, without device I/O."""

from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import math
import os
from pathlib import Path
import threading
import time
from typing import Any, Literal
import uuid

from pydantic import BaseModel, ConfigDict, Field, model_validator


_LOCKS: dict[Path, threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()
_ACTIVE = {"queued", "running", "stopping"}
_ITEM_TERMINAL = {"ready", "failed", "unlocated", "interrupted", "removed"}
_SECRET_KEYS = {"password", "username", "credentials", "authorization", "rtsp_url", "url"}


class NavigationPointError(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class PointBinding(_Input):
    artifact_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    artifact_revision: int = Field(ge=1, strict=True)
    geometry: dict[str, Any]
    source_identity: dict[str, Any]

    @model_validator(mode="after")
    def identified(self) -> PointBinding:
        if not self.geometry or not self.source_identity:
            raise ValueError("A point requires identified geometry and source")
        return self


class PointDraft(_Input):
    id: str = Field(pattern=r"^[a-f0-9]{32}$")
    name: str | None = Field(default=None, max_length=128)
    persistence: Literal["preset", "absolute", "visual"]
    u: float = Field(ge=0, lt=1)
    v: float = Field(ge=0, le=1)
    ray: tuple[float, float, float]

    @model_validator(mode="after")
    def unit_ray(self) -> PointDraft:
        if not math.isclose(sum(value * value for value in self.ray), 1, abs_tol=1e-6):
            raise ValueError("A point requires a canonical unit ray")
        return self


def _identifier(value: str) -> str:
    if not isinstance(value, str) or not value or len(value) > 256 or any(ord(c) < 32 for c in value):
        raise NavigationPointError("point_identity_invalid")
    return value


def _finite(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _safe_document(value: Any) -> None:
    if isinstance(value, dict):
        if any(str(key).lower() in _SECRET_KEYS for key in value):
            raise NavigationPointError("point_secret_forbidden")
        for child in value.values():
            _safe_document(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            _safe_document(child)


def _destination(value: dict) -> dict:
    if not isinstance(value, dict) or value.get("kind") not in {"preset", "absolute", "visual"}:
        raise NavigationPointError("point_destination_invalid")
    _safe_document(value)
    if value["kind"] == "preset":
        _identifier(value.get("preset_token"))
    elif value["kind"] == "absolute":
        if not all(_finite(value.get(axis)) for axis in ("pan", "tilt")) or not value.get("space"):
            raise NavigationPointError("point_destination_invalid")
        if value.get("zoom") is not None and (not _finite(value["zoom"]) or not value.get("zoom_space")):
            raise NavigationPointError("point_destination_invalid")
    return deepcopy(value)


def _inventory_preset(value: dict) -> dict:
    token = _identifier(value.get("token"))
    position = {}
    for axis in ("pan", "tilt", "zoom"):
        coordinate = value.get(axis)
        if coordinate is not None and not _finite(coordinate):
            raise NavigationPointError("point_inventory_invalid")
        position[axis] = coordinate
    return {"token": token, "name": str(value.get("name") or ""), "position": {
        **position, "pan_tilt_space": str(value.get("pan_tilt_space") or ""),
        "zoom_space": str(value.get("zoom_space") or ""),
    }}


def _node_key(node: dict) -> str:
    token = node.get("node_token")
    if token is not None:
        return "node:" + _identifier(token)
    profiles = node.get("profile_tokens")
    if not isinstance(profiles, list) or len(profiles) != 1:
        raise NavigationPointError("point_node_unidentified")
    return "profile:" + _identifier(profiles[0])


def _invalidate(point: dict, reason: str) -> None:
    for observations in point["bindings"].values():
        for binding in observations.values():
            binding.update(status="needs_revalidation", reason=reason)
    if point["bindings"]:
        point["status"] = "needs_revalidation"
    point["revision"] += 1


def _blocks_motion(job: dict) -> bool:
    recovery = job.get("recovery")
    uncertain = any(item.get("creation") and item["creation"]["status"] != "resolved" for item in job["items"])
    return uncertain or bool(recovery and (recovery["state"] != "returned" or not recovery.get("cleanup_confirmed"))) or job["status"] in _ACTIVE | {"recovery_required"} or (
        job["status"] == "interrupted" and job["physical_state"] != "stopped")


def _configuration_pending(state: dict, source_id: str) -> bool:
    return (any((point.get("deletion") or {}).get("status") == "pending" for point in state["points"].values())
            or any(application["source_id"] == source_id and application["status"] in {"applying", "uncertain"}
                   for application in state.get("applications", {}).values()))


def _resource_matches_binding(point: dict, binding: dict) -> bool:
    resource = point.get("resource")
    if not resource:
        return True
    identity = binding["source_identity"]
    expected_node, resource_node = identity.get("node_token"), resource.get("node_token")
    if expected_node is not None and resource_node is not None:
        return expected_node == resource_node
    profile = identity.get("profile_token")
    return bool(profile and profile in point.get("profile_tokens", []))


def _temporary_recovery_tokens(state: dict, node_token: str | None, presets: list[dict]) -> set[str]:
    """Keep original-return resources in inventory without promoting them to pins.

    A name alone is insufficient: the durable original intent must identify this
    node, a new token outside its baseline, and a unique consistent observation.
    """
    tokens = set()
    if node_token is None:
        return tokens
    for job in state["jobs"].values():
        recovery = job.get("recovery") or {}
        pending = recovery.get("pending") or {}
        if (recovery.get("cleanup_confirmed") is True or recovery.get("node_token") != node_token
                or pending.get("kind") != "pending_preset" or pending.get("role") != "original"
                or pending.get("owner_id") != recovery.get("owner_id")
                or not isinstance(pending.get("baseline_tokens"), list)):
            continue
        matches = [preset for preset in presets if preset["name"] == pending.get("preset_name")]
        if len(matches) != 1 or matches[0]["token"] in pending["baseline_tokens"]:
            continue
        token = matches[0]["token"]
        resolved = recovery.get("resolved_token")
        destination = recovery.get("destination")
        if resolved is not None and resolved != token:
            continue
        if destination and (destination.get("kind") != "preset" or destination.get("role") != "original"
                            or destination.get("owner_id") != recovery["owner_id"]
                            or destination.get("preset_token") != token):
            continue
        tokens.add(token)
    return tokens


def _resolved_point_creation(state: dict, point_id: str) -> tuple[dict, dict] | None:
    point = state["points"].get(point_id) or {}
    resource = point.get("resource") or {}
    if point.get("ownership") != "toposync" or resource.get("present") is not True:
        return None
    for job in reversed(list(state["jobs"].values())):
        for item in job["items"]:
            creation = item.get("creation") or {}
            if (item["point_id"] == point_id and creation.get("status") == "resolved"
                    and creation.get("resolved_token") == resource.get("token")
                    and creation.get("node_token") == resource.get("node_token")
                    and (creation.get("preset") or {}).get("name") == resource.get("name")
                    and (creation.get("pending") or {}).get("preset_name") == resource.get("name")):
                return job, item
    return None


def created_resource_destination(state: dict, point_id: str) -> dict | None:
    """Recover ownership of a reconciled final preset without certifying arrival."""
    match = _resolved_point_creation(state, point_id)
    if match is None:
        return None
    creation = match[1]["creation"]
    destination = {key: deepcopy(value) for key, value in creation["pending"].items()
                   if key not in {"kind", "baseline_tokens", "idempotency_key", "error_code", "resolved_token"}}
    destination.update(kind="preset", preset_token=creation["resolved_token"])
    return _destination(destination)


def unqualified_creation_target(state: dict, point_id: str, source_id: str, binding: dict) -> dict | None:
    """Allow retaining the frozen target of an owned creation, never invent a pin."""
    match = _resolved_point_creation(state, point_id)
    if match is None:
        return None
    job, item = match
    if (job["kind"] != "prepare" or job["source_id"] != source_id or job["binding"] != binding
            or item["input"].get("persistence") != "preset"):
        return None
    return deepcopy(item["input"])


class NavigationPointStore:
    """One backend's catalog; shared locks also serialize same-process instances.

    Call ``recover_interrupted`` once at backend startup, before admitting jobs.
    Loading another reader must not interrupt a live worker.
    """

    def __init__(self, root: Path):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._job_status_cache: dict[str, tuple[tuple[int, ...], dict[str, str]]] = {}
        with _LOCKS_GUARD:
            self._lock = _LOCKS.setdefault(self.root, threading.RLock())

    def _path(self, camera_id: str) -> Path:
        return self.root / (hashlib.sha256(_identifier(camera_id).encode()).hexdigest() + ".json")

    def _read(self, camera_id: str) -> dict:
        path = self._path(camera_id)
        if not path.exists():
            return {"schema_version": 2, "camera_id": camera_id, "revision": 0,
                    "points": {}, "inventories": {}, "drafts": {}, "jobs": {}, "applications": {}, "cancelled_requests": {}}
        try:
            value = json.loads(path.read_text())
            if (not isinstance(value, dict) or value.get("schema_version") != 2
                    or value.get("camera_id") != camera_id or type(value.get("revision")) is not int
                    or any(not isinstance(value.get(key), dict) for key in ("points", "inventories", "drafts", "jobs"))):
                raise ValueError
            _safe_document(value)
            if any(not isinstance(value.get(key, {}), dict) for key in ("applications", "cancelled_requests")):
                raise ValueError
            return value
        except (ValueError, OSError) as error:
            raise NavigationPointError("point_store_unreadable") from error

    def _write(self, state: dict) -> None:
        _safe_document(state)
        state["revision"] += 1
        state["updated_at"] = time.time()
        path = self._path(state["camera_id"])
        temporary = path.with_suffix(".tmp")
        try:
            with temporary.open("w", encoding="utf-8") as handle:
                os.chmod(temporary, 0o600)
                handle.write(json.dumps(state, ensure_ascii=False, allow_nan=False))
                handle.flush()
                os.fsync(handle.fileno())
                written = os.fstat(handle.fileno())
            temporary.replace(path)
            stat = path.stat()
            if (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns) == (
                    written.st_dev, written.st_ino, written.st_size, written.st_mtime_ns):
                # The durable write already validated this state; guards still check file identity.
                self._job_status_cache[state["camera_id"]] = (
                    (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns),
                    {key: job["status"] for key, job in state["jobs"].items()})
        finally:
            temporary.unlink(missing_ok=True)

    @staticmethod
    def _revision(state: dict, expected: int) -> None:
        if type(expected) is not int or state["revision"] != expected:
            raise NavigationPointError("point_revision_conflict")

    @staticmethod
    def _point(state: dict, point_id: str) -> dict:
        try:
            return state["points"][point_id]
        except KeyError:
            raise NavigationPointError("point_unavailable") from None

    @staticmethod
    def _job(state: dict, job_id: str, expected_revision: int | None = None) -> dict:
        try:
            job = state["jobs"][job_id]
        except KeyError:
            raise NavigationPointError("point_job_unavailable") from None
        if expected_revision is not None and (type(expected_revision) is not int or job["revision"] != expected_revision):
            raise NavigationPointError("point_job_revision_conflict")
        return job

    @staticmethod
    def _touch_job(job: dict) -> None:
        job["revision"] += 1
        job["updated_at"] = time.time()
        job["counts"] = {status: sum(item["status"] == status for item in job["items"])
                         for status in ("pending", "running", "ready", "failed", "unlocated", "interrupted", "removed")}

    @staticmethod
    def _item(job: dict, point_id: str) -> dict:
        matches = [item for item in job["items"] if item["point_id"] == point_id]
        if len(matches) != 1:
            raise NavigationPointError("point_job_item_unavailable")
        return matches[0]

    def snapshot(self, camera_id: str) -> dict:
        with self._lock:
            return self._read(camera_id)

    def begin_deletion(self, camera_id: str, point_ids: list[str], *, expected_revision: int) -> dict:
        with self._lock:
            state = self._read(camera_id)
            self._revision(state, expected_revision)
            if (any(_blocks_motion(job) for job in state["jobs"].values())
                    or any(value["status"] in {"applying", "uncertain"}
                           for value in state.get("applications", {}).values())):
                raise NavigationPointError("point_preparation_busy")
            selected = [self._point(state, identifier) for identifier in point_ids]
            for point in selected:
                previous = point.get("deletion")
                previous = previous if previous and previous["status"] == "pending" else None
                point["deletion"] = {"status": "pending", "error": None,
                    "resource": deepcopy(previous["resource"] if previous else point.get("resource"))}
                _invalidate(point, "point_deletion_pending")
            self._write(state)
            return deepcopy(state)

    def finish_deletion(self, camera_id: str, point_id: str, *, error: str | None = None) -> dict:
        with self._lock:
            state = self._read(camera_id)
            point = self._point(state, point_id)
            if not point.get("deletion"):
                raise NavigationPointError("point_deletion_pending")
            if error:
                point["deletion"].update(status="failed", error=error)
            else:
                del state["points"][point_id]
                for draft in state["drafts"].values():
                    remaining = [item for item in draft["points"] if item["id"] != point_id]
                    if len(remaining) != len(draft["points"]):
                        draft.update(points=remaining, revision=draft["revision"] + 1, updated_at=time.time())
                # Completed jobs are history, but must never recreate an explicitly deleted point.
                for job in state["jobs"].values():
                    for item in job["items"]:
                        if item["point_id"] == point_id:
                            item.update(status="removed", phase="removed", error=None)
                            self._touch_job(job)
            self._write(state)
            return deepcopy(state)

    def job_status(self, camera_id: str, job_id: str) -> str:
        """Check the file on every guard without parsing unchanged observation history."""
        with self._lock:
            try:
                stat = self._path(camera_id).stat()
            except FileNotFoundError:
                self._job_status_cache.pop(camera_id, None)
                raise NavigationPointError("point_job_unavailable") from None
            except OSError as error:
                raise NavigationPointError("point_store_unreadable") from error
            fingerprint = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
            cached = self._job_status_cache.get(camera_id)
            if cached is None or cached[0] != fingerprint:
                state = self._read(camera_id)
                cached = (fingerprint, {key: job["status"] for key, job in state["jobs"].items()})
                self._job_status_cache[camera_id] = cached
            try:
                return cached[1][job_id]
            except KeyError:
                raise NavigationPointError("point_job_unavailable") from None

    def prepared_references(self, camera_id: str, source_id: str, binding: dict) -> list[dict]:
        """Project prepared views; callers still own motion admission and dispatch."""
        from .processing.panorama_mapping import _rotation_basis
        from .panorama_navigation import MAXIMUM_LIVE_CENTER_ERROR_PIXELS

        references = []
        for point in self.snapshot(camera_id)["points"].values():
            linked = point.get("bindings", {}).get(source_id, {}).get(binding["artifact_id"])
            destination = (linked or {}).get("destination")
            if (point.get("deletion") or not linked or linked.get("status") != "ready" or not destination
                    or destination["kind"] not in {"absolute", "preset"}
                    or any(linked.get(key) != value for key, value in binding.items())
                    or not _resource_matches_binding(point, binding)
                    or point.get("resource") and point["resource"].get("present") is not True):
                continue
            evidence = linked.get("evidence") or {}
            measurement = evidence.get("measurement") or {}
            error = measurement.get("center_error_pixels") if isinstance(measurement, dict) else None
            if (evidence.get("state") != "observed" or evidence.get("physical_state") != "stopped"
                    or evidence.get("departure_observed") is not True or evidence.get("return_observed") is not True
                    or evidence.get("purpose") == "approach" or evidence.get("verified") is False
                    or evidence.get("arrival_verified") is False or not _finite(error)
                    or not 0 <= error <= MAXIMUM_LIVE_CENTER_ERROR_PIXELS
                    or destination.get("preserve_zoom") is not True):
                continue
            rotation = evidence.get("native_rotation_matrix")
            try:
                ray = _rotation_basis(rotation)[:, 2].tolist()
            except (TypeError, ValueError):
                continue
            references.append({"id": point["id"], "camera_id": camera_id, "source_id": source_id,
                               "name": point.get("name") or (point.get("resource") or {}).get("name"),
                               "revision": point["revision"], "binding": deepcopy(binding),
                               "destination": destination, "rotation_matrix": rotation, "ray": ray})
        return references

    def estimate_bindings(self, camera_id: str, source_id: str, *, expected_revision: int,
                          binding: dict, estimates: dict[str, dict]) -> dict:
        """Store display hints without creating destinations or replacing verified observations."""
        context = PointBinding.model_validate(binding).model_dump(mode="json")
        with self._lock:
            state = self._read(camera_id)
            self._revision(state, expected_revision)
            if any(_blocks_motion(job) for job in state["jobs"].values()) or _configuration_pending(state, source_id):
                return deepcopy(state)
            changed = False
            for point in state["points"].values():
                observations = point["bindings"].get(source_id, {})
                previous = observations.get(context["artifact_id"])
                is_estimate = bool(previous and (previous.get("evidence") or {}).get("kind") == "native_projection")
                if previous and not is_estimate:
                    continue
                resource = point.get("resource") or {}
                estimate = estimates.get(point["id"])
                if (not resource.get("present") or not _resource_matches_binding(point, context)
                        or context["source_identity"].get("profile_token") not in point.get("profile_tokens", [])):
                    estimate = None
                projected = None
                if estimate is not None:
                    position = PointDraft.model_validate({"id": point["id"], "persistence": "preset",
                        **{key: estimate[key] for key in ("u", "v", "ray")}})
                    evidence = estimate.get("evidence") or {}
                    if evidence.get("kind") != "native_projection":
                        raise NavigationPointError("point_estimate_invalid")
                    projected = {**deepcopy(context), "u": position.u, "v": position.v, "ray": list(position.ray),
                                 "status": "estimated", "evidence": deepcopy(evidence)}
                comparable = {key: value for key, value in previous.items() if key != "estimated_at"} if previous else None
                if comparable == projected:
                    continue
                if projected is None:
                    observations.pop(context["artifact_id"], None)
                    if not observations:
                        point["bindings"].pop(source_id, None)
                else:
                    projected["estimated_at"] = time.time()
                    point["bindings"].setdefault(source_id, {})[context["artifact_id"]] = projected
                point.update(status="needs_revalidation", revision=point["revision"] + 1)
                changed = True
            if changed:
                self._write(state)
            return deepcopy(state)

    def invalidate_reference(self, reference: dict, reason: str) -> bool:
        """A delayed failure cannot invalidate a newer observation or another source."""
        with self._lock:
            state = self._read(reference["camera_id"])
            point = state["points"].get(reference["id"])
            linked = (point or {}).get("bindings", {}).get(reference["source_id"], {}).get(reference["binding"]["artifact_id"])
            if (not point or point["revision"] != reference["revision"] or not linked
                    or any(linked.get(key) != value for key, value in reference["binding"].items())
                    or linked.get("destination") != reference["destination"]):
                return False
            linked.update(status="needs_revalidation", reason=reason)
            point["revision"] += 1
            if not any(item.get("status") == "ready" for observations in point["bindings"].values()
                       for item in observations.values()):
                point["status"] = "needs_revalidation"
            self._write(state)
            return True

    def merge_inventory(self, camera_id: str, nodes: list[dict]) -> dict:
        """Only complete reads can establish disappearance; names never grant ownership."""
        with self._lock:
            state = self._read(camera_id)
            grouped = {}
            for raw in nodes:
                node = deepcopy(raw)
                key = _node_key(node)
                if key in grouped:
                    previous = grouped[key]
                    if previous.get("presets") != node.get("presets") or previous.get("maximum_count") != node.get("maximum_count"):
                        previous["status"] = "contradictory"
                    previous["profile_tokens"] = sorted(set(previous.get("profile_tokens", [])) | set(node.get("profile_tokens", [])))
                    previous["configuration_tokens"] = sorted(set(previous.get("configuration_tokens", [])) | set(node.get("configuration_tokens", [])))
                else:
                    grouped[key] = node
            for key, node in grouped.items():
                prior = state["inventories"].get(key, {})
                metadata = {"profile_tokens": sorted(set(node.get("profile_tokens", prior.get("profile_tokens", [])))),
                            "configuration_tokens": sorted(set(node.get("configuration_tokens", prior.get("configuration_tokens", [])))),
                            "capabilities_by_profile": deepcopy(node.get("capabilities_by_profile", prior.get("capabilities_by_profile", {}))),
                            "queried_at": node.get("queried_at", prior.get("queried_at")),
                            "valid_until": node.get("valid_until", prior.get("valid_until"))}
                if node.get("status") != "consulted" or not isinstance(node.get("presets"), list):
                    state["inventories"][key] = {**prior, **metadata, "node_token": node.get("node_token"),
                        "status": node.get("status", "unknown"), "stale": True, "attempted_at": time.time()}
                    continue
                presets = [_inventory_preset(item) for item in node["presets"]]
                tokens = {item["token"] for item in presets}
                maximum = node.get("maximum_count")
                if (len(tokens) != len(presets) or maximum is not None and
                        (type(maximum) is not int or maximum < len(presets))):
                    raise NavigationPointError("point_inventory_invalid")
                state["inventories"][key] = {
                    **metadata, "node_token": node.get("node_token"),
                    "status": "consulted", "stale": False, "observed_at": time.time(),
                    "maximum_count": maximum, "used_count": len(presets),
                    "available_count": None if maximum is None else maximum - len(presets), "presets": presets,
                }
                # A retired token can coexist with its later, separately owned reuse.
                indexed = {point["resource"]["token"]: point for point in sorted(state["points"].values(),
                           key=lambda value: (value.get("resource") or {}).get("present") is True)
                           if point.get("resource") and point["resource"].get("node_key") == key}
                temporary_tokens = _temporary_recovery_tokens(state, node.get("node_token"), presets)
                for preset in presets:
                    if preset["token"] in temporary_tokens:
                        continue
                    point = indexed.get(preset["token"])
                    if (point is not None and point["resource"].get("present") is False
                            and point["resource"]["name"] != preset["name"]):
                        point = None
                    resource = {**preset, "node_key": key, "node_token": node.get("node_token"), "present": True}
                    if point is None:
                        point_id = uuid.uuid4().hex
                        point = {"id": point_id, "revision": 1, "name": None, "origin": "camera_existing",
                                 "ownership": "external", "status": "unlocated", "bindings": {}, "destination": None}
                        state["points"][point_id] = point
                    elif point["resource"] != resource:
                        _invalidate(point, "preset_changed")
                        if point["resource"].get("present") is not True:
                            point.update(ownership="external", origin="camera_existing", destination=None)
                    point.update(resource=resource,
                                 profile_tokens=state["inventories"][key]["profile_tokens"],
                                 configuration_tokens=state["inventories"][key]["configuration_tokens"])
                for token, point in indexed.items():
                    if token not in tokens and point["resource"].get("present") is True:
                        point["resource"]["present"] = False
                        _invalidate(point, "preset_missing")
            self._write(state)
            return deepcopy(state)

    def save_draft(self, camera_id: str, source_id: str, *, expected_revision: int,
                   binding: dict, points: list[dict], crop: dict | None = None,
                   names: dict[str, str | None] | None = None) -> dict:
        source_id = _identifier(source_id)
        context = PointBinding.model_validate(binding).model_dump(mode="json")
        drafts = [PointDraft.model_validate(point).model_dump(mode="json") for point in points]
        if len({point["id"] for point in drafts}) != len(drafts):
            raise NavigationPointError("point_draft_duplicate")
        names = dict(names or {})
        if any(name is not None and (not isinstance(name, str) or len(name) > 128) for name in names.values()):
            raise NavigationPointError("point_name_invalid")
        if any(point["id"] in names and names[point["id"]] != point["name"] for point in drafts):
            raise NavigationPointError("point_name_conflict")
        if crop is not None:
            from .source_panorama import PanoramaCrop
            crop = PanoramaCrop.model_validate(crop).model_dump(mode="json")
        with self._lock:
            state = self._read(camera_id)
            self._revision(state, expected_revision)
            if _configuration_pending(state, source_id):
                raise NavigationPointError("point_configuration_busy")
            if any(_blocks_motion(job) for job in state["jobs"].values()):
                raise NavigationPointError("point_preparation_busy")
            previous = state["drafts"].get(source_id, {})
            for point_id, name in names.items():
                point = self._point(state, point_id)
                point.update(name=name, revision=point["revision"] + 1)
            for draft in drafts:
                point = state["points"].setdefault(draft["id"], {
                    "id": draft["id"], "revision": 0, "origin": None, "ownership": "none",
                    "status": "draft", "resource": None, "destination": None, "bindings": {},
                    "profile_tokens": [], "configuration_tokens": [],
                })
                point.update(name=draft["name"], revision=point["revision"] + 1)
            state["drafts"][source_id] = {"revision": previous.get("revision", 0) + 1,
                "binding": context, "crop": crop, "points": drafts, "updated_at": time.time()}
            self._write(state)
            return deepcopy(state)

    def begin_configuration(self, camera_id: str, source_id: str, *, expected_revision: int,
                            expected_crop_revision: int, idempotency_key: str,
                            binding: dict, pointer: dict) -> dict:
        """Freeze editing before the separate configuration store can be written.

        The application is an intent and receipt, not a second effective crop. A
        retry must reconcile the source pointer before dispatching ``save_crop``.
        """
        source_id, idempotency_key = _identifier(source_id), _identifier(idempotency_key)
        context = PointBinding.model_validate(binding).model_dump(mode="json")
        if type(expected_crop_revision) is not int or expected_crop_revision < 1:
            raise NavigationPointError("point_configuration_request_invalid")
        request = {"source_id": source_id, "expected_revision": expected_revision,
                   "expected_crop_revision": expected_crop_revision, "binding": context}
        with self._lock:
            state = self._read(camera_id)
            applications = state.setdefault("applications", {})
            for application in applications.values():
                if application["idempotency_key"] == idempotency_key:
                    if application["request"] != request:
                        raise NavigationPointError("point_idempotency_conflict")
                    return deepcopy(application)
            self._revision(state, expected_revision)
            if _configuration_pending(state, source_id):
                raise NavigationPointError("point_configuration_busy")
            if any(_blocks_motion(job) for job in state["jobs"].values()):
                raise NavigationPointError("point_preparation_busy")
            draft = state["drafts"].get(source_id)
            if not draft or draft["binding"] != context or not draft.get("crop"):
                raise NavigationPointError("point_draft_binding_changed")
            selected = next((key for key in ("active", "candidate")
                             if isinstance(pointer.get(key), dict)
                             and pointer[key].get("artifact_id") == context["artifact_id"]), None)
            if selected is None or pointer[selected].get("crop_revision") != expected_crop_revision:
                raise NavigationPointError("point_configuration_conflict")
            now = time.time()
            application = {"id": uuid.uuid4().hex, "camera_id": camera_id, "source_id": source_id,
                           "status": "applying", "idempotency_key": idempotency_key, "request": request,
                           "draft_revision": draft["revision"], "binding": context, "crop": deepcopy(draft["crop"]),
                           "expected_crop_revision": expected_crop_revision, "selected": selected,
                           "baseline_pointer": deepcopy(pointer), "receipt": None, "error": None,
                           "created_at": now, "updated_at": now}
            applications[application["id"]] = application
            self._write(state)
            return deepcopy(application)

    def reconcile_configuration(self, camera_id: str, application_id: str, *, pointer: dict,
                                binding: dict | None = None) -> dict:
        """Observe the authoritative pointer; never write a crop or infer rollback."""
        with self._lock:
            state = self._read(camera_id)
            application = state.get("applications", {}).get(application_id)
            if application is None:
                raise NavigationPointError("point_configuration_unavailable")
            if application["status"] in {"applied", "conflict"}:
                return deepcopy(application)
            reference = pointer.get(application["selected"])
            expected = {**application["baseline_pointer"][application["selected"]],
                        "crop": application["crop"], "crop_revision": application["expected_crop_revision"] + 1}
            if binding is not None and binding != application["binding"]:
                application.update(status="conflict", error="point_draft_binding_changed")
            elif reference == expected:
                application.update(status="applied", error=None, receipt={
                    "reference": deepcopy(reference), "observed_at": time.time()})
            elif pointer != application["baseline_pointer"]:
                application.update(status="conflict", error="point_configuration_conflict")
            else:
                return deepcopy(application)
            application["updated_at"] = time.time()
            self._write(state)
            return deepcopy(application)

    def configuration_uncertain(self, camera_id: str, application_id: str) -> dict:
        with self._lock:
            state = self._read(camera_id)
            application = state.get("applications", {}).get(application_id)
            if application is None:
                raise NavigationPointError("point_configuration_unavailable")
            if application["status"] == "applying":
                application.update(status="uncertain", error="point_configuration_uncertain", updated_at=time.time())
                self._write(state)
            return deepcopy(application)

    def recover_configurations(self) -> list[dict]:
        """After restart, require readback before retrying any configuration write."""
        recovered = []
        with self._lock:
            for path in self.root.glob("*.json"):
                try:
                    camera_id = json.loads(path.read_text())["camera_id"]
                except (KeyError, ValueError, OSError) as error:
                    raise NavigationPointError("point_store_unreadable") from error
                if path != self._path(camera_id):
                    raise NavigationPointError("point_store_unreadable")
                state = self._read(camera_id)
                pending = [application for application in state.get("applications", {}).values()
                           if application["status"] == "applying"]
                for application in pending:
                    application.update(status="uncertain", error="point_configuration_uncertain", updated_at=time.time())
                    recovered.append(deepcopy(application))
                if pending:
                    self._write(state)
        return recovered

    def cancel_job_request(self, camera_id: str, source_id: str, idempotency_key: str) -> dict | None:
        source_id, idempotency_key = _identifier(source_id), _identifier(idempotency_key)
        with self._lock:
            state = self._read(camera_id)
            job = next((job for job in state["jobs"].values() if job["idempotency_key"] == idempotency_key), None)
            cancelled = state.setdefault("cancelled_requests", {})
            previous = cancelled.get(idempotency_key)
            if (job and job["source_id"] != source_id) or (previous and previous["source_id"] != source_id):
                raise NavigationPointError("point_job_unavailable")
            changed = previous is None
            if changed:
                cancelled[idempotency_key] = {"source_id": source_id, "cancelled_at": time.time()}
            if job and job["status"] in {"queued", "running"}:
                job.update(status="stopping", phase="stopping")
                self._touch_job(job)
                changed = True
            if changed:
                self._write(state)
            return deepcopy(job)

    def create_job(self, camera_id: str, source_id: str, *, expected_revision: int,
                   idempotency_key: str, kind: Literal["recognize", "prepare"],
                   binding: dict, point_ids: list[str],
                   validation_departure: Literal["negative_pan", "positive_pan"] | None = None) -> dict:
        source_id, idempotency_key = _identifier(source_id), _identifier(idempotency_key)
        context = PointBinding.model_validate(binding).model_dump(mode="json")
        if (kind not in {"recognize", "prepare"} or not point_ids or len(set(point_ids)) != len(point_ids)
                or type(expected_revision) is not int):
            raise NavigationPointError("point_job_request_invalid")
        request = {"source_id": source_id, "kind": kind, "binding": context,
                   "point_ids": point_ids, "expected_revision": expected_revision}
        if validation_departure is not None:
            if kind != "recognize" or validation_departure not in ("negative_pan", "positive_pan"):
                raise NavigationPointError("point_job_request_invalid")
            request["validation_departure"] = validation_departure
        with self._lock:
            state = self._read(camera_id)
            for job in state["jobs"].values():
                if job["idempotency_key"] == idempotency_key:
                    if job["request"] != request:
                        raise NavigationPointError("point_idempotency_conflict")
                    return deepcopy(job)
            cancelled = state.get("cancelled_requests", {}).get(idempotency_key)
            if cancelled:
                raise NavigationPointError("point_interrupted" if cancelled["source_id"] == source_id
                                           else "point_idempotency_conflict")
            self._revision(state, expected_revision)
            if _configuration_pending(state, source_id):
                raise NavigationPointError("point_configuration_busy")
            if any(_blocks_motion(job) for job in state["jobs"].values()):
                raise NavigationPointError("point_preparation_busy")
            draft = state["drafts"].get(source_id)
            if kind == "prepare" and (not draft or draft["binding"] != context):
                raise NavigationPointError("point_draft_binding_changed")
            inputs = {point["id"]: point for point in draft["points"]} if draft else {}
            items = []
            for point_id in point_ids:
                point = self._point(state, point_id)
                if point.get("deletion"):
                    raise NavigationPointError("point_deletion_pending")
                if not _resource_matches_binding(point, context):
                    raise NavigationPointError("point_node_binding_changed")
                if kind == "prepare" and point_id not in inputs:
                    raise NavigationPointError("point_draft_unavailable")
                if kind == "recognize" and (not point.get("resource") or point["resource"].get("present") is not True):
                    raise NavigationPointError("point_preset_unavailable")
                frozen = deepcopy(inputs.get(point_id) if kind == "prepare" else point)
                if kind == "recognize":
                    observation = point["bindings"].get(source_id, {}).get(context["artifact_id"], {})
                    frozen["destination"] = deepcopy(observation.get("destination"))
                items.append({"point_id": point_id, "point_revision": point["revision"], "status": "pending",
                              "phase": "pending", "input": frozen,
                              "creation": None, "result": None, "error": None})
            now = time.time()
            job = {"id": uuid.uuid4().hex, "revision": 0, "camera_id": camera_id, "source_id": source_id,
                   "kind": kind, "status": "queued", "phase": "queued", "physical_state": "unknown",
                   "idempotency_key": idempotency_key, "request": request, "binding": context,
                   "draft_revision": draft["revision"] if draft else None, "items": items,
                   "crop": deepcopy(draft.get("crop")) if draft else None,
                   "current_point_id": None, "created_at": now, "updated_at": now,
                   "last_observation_at": None, "error": None}
            self._touch_job(job)
            state["jobs"][job["id"]] = job
            self._write(state)
            return deepcopy(job)

    def update_job(self, camera_id: str, job_id: str, *, expected_revision: int,
                   status: str, phase: str, physical_state: str,
                   current_point_id: str | None = None, last_observation_at: float | None = None,
                   error: str | None = None) -> dict:
        if status not in _ACTIVE | {"interrupted", "completed", "partial", "failed", "recovery_required"}:
            raise NavigationPointError("point_job_state_invalid")
        if physical_state not in {"unknown", "moving", "settling", "stopped", "stop_unconfirmed"}:
            raise NavigationPointError("point_physical_state_invalid")
        if last_observation_at is not None and not _finite(last_observation_at):
            raise NavigationPointError("point_observation_invalid")
        with self._lock:
            state = self._read(camera_id)
            job = self._job(state, job_id, expected_revision)
            if job["status"] not in _ACTIVE:
                raise NavigationPointError("point_job_not_running")
            if job["status"] == "stopping" and status in {"queued", "running"}:
                raise NavigationPointError("point_job_stopping")
            if job["status"] == "running" and status == "queued":
                raise NavigationPointError("point_job_state_invalid")
            if current_point_id is not None:
                self._item(job, current_point_id)
            if status in {"completed", "partial"}:
                recovery = job.get("recovery")
                if recovery and (recovery["state"] != "returned" or not recovery.get("cleanup_confirmed")):
                    raise NavigationPointError("point_recovery_pending")
                if physical_state != "stopped" or any(item["status"] not in _ITEM_TERMINAL for item in job["items"]):
                    raise NavigationPointError("point_job_incomplete")
                all_ready = all(item["status"] == "ready" for item in job["items"])
                if (status == "completed") != all_ready:
                    raise NavigationPointError("point_job_incomplete")
            if status in {"failed", "interrupted"} and physical_state != "stopped":
                status = "recovery_required"
            job.update(status=status, phase=_identifier(phase), physical_state=physical_state,
                       current_point_id=current_point_id, last_observation_at=last_observation_at, error=error)
            self._touch_job(job)
            self._write(state)
            return deepcopy(job)

    def update_item(self, camera_id: str, job_id: str, point_id: str, *, expected_revision: int,
                    status: str, phase: str, error: str | None = None) -> dict:
        if status not in _ITEM_TERMINAL | {"pending", "running"} or status == "ready":
            raise NavigationPointError("point_item_state_invalid")
        with self._lock:
            state = self._read(camera_id)
            job = self._job(state, job_id, expected_revision)
            if job["status"] not in _ACTIVE:
                raise NavigationPointError("point_job_not_running")
            item = self._item(job, point_id)
            if item["status"] == "ready":
                raise NavigationPointError("point_item_already_ready")
            item.update(status=status, phase=_identifier(phase), error=error)
            self._touch_job(job)
            self._write(state)
            return deepcopy(job)

    def begin_creation(self, camera_id: str, job_id: str, point_id: str, *, expected_revision: int,
                       pending: dict, node_token: str, baseline_presets: list[dict]) -> dict:
        """The returned dispatch flag is true only for the first durable intent."""
        _safe_document(pending)
        if pending.get("kind") != "pending_preset":
            raise NavigationPointError("point_creation_unqualified")
        _identifier(pending.get("idempotency_key"))
        _identifier(pending.get("owner_id"))
        name = _identifier(pending.get("preset_name"))
        baseline = [_inventory_preset(value) for value in baseline_presets]
        if any(value["name"] == name for value in baseline):
            raise NavigationPointError("point_creation_name_conflict")
        with self._lock:
            state = self._read(camera_id)
            job = self._job(state, job_id)
            item = self._item(job, point_id)
            intent = item["creation"]
            if intent is not None:
                if intent["pending"] != pending or intent["node_token"] != node_token:
                    raise NavigationPointError("point_creation_conflict")
                return {**deepcopy(intent), "dispatch_allowed": False}
            self._job(state, job_id, expected_revision)
            identity = job["binding"]["source_identity"]
            if (identity.get("node_token") != node_token and (identity.get("node_token") is not None
                    or not identity.get("profile_token")
                    or (pending.get("binding") or {}).get("profile_token") != identity["profile_token"])):
                raise NavigationPointError("point_node_binding_changed")
            if (job["status"] != "running" or job["physical_state"] != "stopped"
                    or item["status"] != "running" or job["kind"] != "prepare"
                    or item["input"]["persistence"] != "preset"):
                raise NavigationPointError("point_creation_unqualified")
            intent = {"status": "uncertain", "pending": deepcopy(pending), "node_token": _identifier(node_token),
                      "baseline_tokens": [value["token"] for value in baseline], "created_at": time.time(),
                      "resolved_token": None}
            item["creation"] = intent
            self._touch_job(job)
            self._write(state)
            return {**deepcopy(intent), "dispatch_allowed": True}

    def reconcile_creation(self, camera_id: str, job_id: str, point_id: str, *,
                           presets: list[dict], receipt_token: str | None = None) -> dict:
        inventory = [_inventory_preset(value) for value in presets]
        with self._lock:
            state = self._read(camera_id)
            job = self._job(state, job_id)
            intent = self._item(job, point_id)["creation"]
            if not intent:
                raise NavigationPointError("point_creation_unavailable")
            matches = [preset for preset in inventory if preset["name"] == intent["pending"]["preset_name"]]
            known = intent.get("resolved_token")
            expected = known or receipt_token
            if (len(matches) != 1 or matches[0]["token"] in intent["baseline_tokens"]
                    or known is not None and receipt_token is not None and receipt_token != known
                    or expected is not None and matches[0]["token"] != expected):
                intent["status"] = "unresolved"
                job.update(status="recovery_required", phase="reconciling", error="point_creation_unresolved")
            else:
                intent.update(status="resolved", resolved_token=matches[0]["token"], preset=matches[0])
                # SetPreset's reconciled identity proves resource existence and
                # ownership, not a visual location or a successful return.
                point = self._point(state, point_id)
                previous_point = deepcopy(point)
                resource = {**intent["preset"], "node_token": intent["node_token"],
                            "node_key": "node:" + intent["node_token"], "present": True}
                previous_resource = point.get("resource") or {}
                same_resource = (previous_resource.get("node_key"), previous_resource.get("token")) == (
                    resource["node_key"], resource["token"])
                if point.get("destination") is not None and not same_resource:
                    # A replacement stays in the durable item until validated;
                    # its creation does not invalidate an already ready point.
                    self._touch_job(job)
                    self._write(state)
                    return deepcopy(intent)
                duplicates = [other for other in state["points"].values() if other["id"] != point_id
                              and other.get("resource") and other["resource"].get("present") is True
                              and other["resource"]["node_key"] == resource["node_key"]
                              and other["resource"]["token"] == resource["token"]]
                for duplicate in duplicates:
                    if (duplicate["resource"] != resource or duplicate["bindings"]
                            or duplicate["ownership"] != "external" or duplicate.get("name") is not None):
                        raise NavigationPointError("point_resource_conflict")
                    del state["points"][duplicate["id"]]
                if point.get("resource") != resource:
                    if point.get("resource") and not same_resource:
                        retained = deepcopy(point)
                        retained["id"] = uuid.uuid4().hex
                        state["points"][retained["id"]] = retained
                    _invalidate(point, "destination_changed")
                    point.update(resource=resource, destination=None,
                                 status="needs_revalidation" if point["bindings"] else "unlocated")
                physical = intent["pending"].get("binding") or {}
                inventory_node = state["inventories"].get(resource["node_key"], {})
                point.update(origin="toposync_created", ownership="toposync",
                    profile_tokens=sorted(set(inventory_node.get("profile_tokens", [])) |
                                          ({physical["profile_token"]} if physical.get("profile_token") else set()) |
                                          ({job["binding"]["source_identity"]["profile_token"]}
                                           if job["binding"]["source_identity"].get("profile_token") else set())),
                    configuration_tokens=sorted(set(inventory_node.get("configuration_tokens", [])) |
                                                ({physical["configuration_token"]} if physical.get("configuration_token") else set())))
                if point != previous_point and point["revision"] == previous_point["revision"]:
                    point["revision"] += 1
            self._touch_job(job)
            self._write(state)
            return deepcopy(intent)

    def confirm_binding(self, camera_id: str, job_id: str, point_id: str, *, expected_revision: int,
                        position: dict, destination: dict, evidence: dict) -> dict:
        from .panorama_navigation import MAXIMUM_LIVE_CENTER_ERROR_PIXELS
        target = PointDraft.model_validate({"id": point_id, "persistence": destination.get("kind"), **position})
        destination = _destination(destination)
        measurement = evidence.get("measurement")
        error = measurement.get("center_error_pixels") if isinstance(measurement, dict) else None
        native = evidence.get("native_measurement")
        native_error = native.get("center_error_pixels") if isinstance(native, dict) else None
        if (evidence.get("state") != "observed" or evidence.get("physical_state") != "stopped"
                or evidence.get("purpose") == "approach" or evidence.get("verified") is False
                or evidence.get("arrival_verified") is False
                or evidence.get("departure_observed") is not True or evidence.get("return_observed") is not True
                or not _finite(error) or not 0 <= error <= MAXIMUM_LIVE_CENTER_ERROR_PIXELS
                or destination["kind"] != "visual" and (not _finite(native_error) or native_error < 0)):
            raise NavigationPointError("point_return_unconfirmed")
        with self._lock:
            state = self._read(camera_id)
            job = self._job(state, job_id, expected_revision)
            item = self._item(job, point_id)
            point = self._point(state, point_id)
            if job["status"] != "running" or item["status"] != "running":
                raise NavigationPointError("point_job_not_running")
            resource = point.get("resource")
            if not _resource_matches_binding(point, job["binding"]):
                raise NavigationPointError("point_node_binding_changed")
            destination_identity = destination.get("binding") or {}
            for key in ("node_token", "profile_token", "configuration_token"):
                expected = job["binding"]["source_identity"].get(key)
                if expected is not None and destination_identity.get(key) is not None and destination_identity[key] != expected:
                    raise NavigationPointError("point_node_binding_changed")
            if job["kind"] == "prepare" and item["input"]["persistence"] != destination["kind"]:
                raise NavigationPointError("point_destination_kind_changed")
            if job["kind"] == "prepare":
                frozen = item["input"]
                if (not math.isclose(target.u, frozen["u"], abs_tol=1e-9)
                        or not math.isclose(target.v, frozen["v"], abs_tol=1e-9)
                        or any(not math.isclose(value, wanted, abs_tol=1e-6) for value, wanted in zip(target.ray, frozen["ray"]))):
                    raise NavigationPointError("point_target_changed")
            if destination["kind"] == "preset":
                intent = item["creation"]
                if intent is not None:
                    if intent["status"] != "resolved" or intent["resolved_token"] != destination["preset_token"]:
                        raise NavigationPointError("point_creation_unresolved")
                    resource = {**intent["preset"], "node_token": intent["node_token"],
                                "node_key": "node:" + intent["node_token"], "present": True}
                elif (not resource or resource["token"] != destination["preset_token"] or not resource["present"]
                      or resource["name"] != destination.get("preset_name")):
                    raise NavigationPointError("point_preset_unavailable")
            else:
                resource = None
            if point.get("resource") and (resource is None or
                    (point["resource"]["node_key"], point["resource"]["token"]) != (resource["node_key"], resource["token"])):
                # Replacing a point does not erase the separately existing camera resource.
                retained = deepcopy(point)
                retained["id"] = uuid.uuid4().hex
                state["points"][retained["id"]] = retained
            if resource is not None:
                duplicates = [other for other in state["points"].values() if other["id"] != point_id
                              and other.get("resource") and other["resource"].get("present") is True
                              and other["resource"]["node_key"] == resource["node_key"]
                              and other["resource"]["token"] == resource["token"]]
                for duplicate in duplicates:
                    if (duplicate["resource"] != resource or duplicate["bindings"]
                            or duplicate["ownership"] != "external"):
                        raise NavigationPointError("point_resource_conflict")
                    del state["points"][duplicate["id"]]
            previous_destination = deepcopy(point.get("destination"))
            physical_destination = deepcopy(destination)
            # Each panorama qualifies its own visual optics without changing the physical preset.
            for value in (previous_destination, physical_destination):
                if value and isinstance(value.get("optical_validation"), dict):
                    value["optical_validation"].pop("model_sha256", None)
            if previous_destination != physical_destination:
                _invalidate(point, "destination_changed")
            if item["creation"] is not None:
                point.update(origin="toposync_created", ownership="toposync")
            elif destination["kind"] != "preset":
                point.update(origin="local_position", ownership="none")
            draft = state["drafts"].get(job["source_id"])
            observations_by_artifact = point["bindings"].setdefault(job["source_id"], {})
            previous = observations_by_artifact.get(job["binding"]["artifact_id"])
            if job["kind"] == "recognize" and draft and draft["binding"] == job["binding"]:
                for entry in draft["points"]:
                    if (entry["id"] == point_id and entry["persistence"] == "preset"
                            and previous and previous["status"] == "ready"
                            and previous["observed_at"] <= draft["updated_at"]
                            and all(previous.get(key) == value for key, value in job["binding"].items())
                            and all(abs(entry[key] - previous[key]) <= 1e-9 for key in ("u", "v"))):
                        # Reobserving the same immutable preset updates its location, not the user's edit revision.
                        entry.update(u=target.u, v=target.v, ray=list(target.ray))
            point.update(resource=resource, destination=destination, status="ready", revision=point["revision"] + 1)
            observations_by_artifact[job["binding"]["artifact_id"]] = {**deepcopy(job["binding"]),
                "u": target.u, "v": target.v, "ray": list(target.ray), "status": "ready",
                "destination": deepcopy(destination), "evidence": deepcopy(evidence), "observed_at": time.time()}
            item.update(status="ready", phase="complete",
                        result=deepcopy(observations_by_artifact[job["binding"]["artifact_id"]]), error=None)
            job.update(physical_state="stopped", last_observation_at=time.time())
            self._touch_job(job)
            self._write(state)
            return deepcopy(job)

    def save_recovery(self, camera_id: str, job_id: str, *, expected_revision: int, record: dict) -> dict:
        """Persist the original framing before a session can leave it."""
        _safe_document(record)
        if (not isinstance(record, dict) or set(record) - {"owner_id", "reference", "destination"}
                or not isinstance(record.get("reference"), dict) or not record["reference"]):
            raise NavigationPointError("point_recovery_invalid")
        owner_id = _identifier(record.get("owner_id"))
        with self._lock:
            state = self._read(camera_id)
            job = self._job(state, job_id, expected_revision)
            previous = job.get("recovery")
            if previous and previous["owner_id"] == owner_id and previous["reference"] == record["reference"]:
                if record.get("destination") is not None and record["destination"] != previous["destination"]:
                    raise NavigationPointError("point_recovery_conflict")
                return deepcopy(job)
            if previous and (previous["state"] != "returned" or previous.get("cleanup_confirmed") is not True):
                raise NavigationPointError("point_recovery_pending")
            if job["status"] != "running" or job["physical_state"] != "stopped":
                raise NavigationPointError("point_recovery_unqualified")
            recovery = {"owner_id": owner_id, "reference": deepcopy(record["reference"]),
                        "pending": None, "node_token": None, "creation_status": None,
                        "destination": None, "state": "preparing", "physical_state": "stopped",
                        "observed_at": None, "evidence": None, "error": None,
                        "checkpoint": {}, "cleanup_confirmed": False, "created_at": time.time()}
            if record.get("destination") is not None:
                recovery["destination"] = self._recovery_destination(job, recovery, record["destination"])
                recovery["state"] = "prepared"
            if previous:
                job.setdefault("recovery_history", []).append(deepcopy(previous))
            job["recovery"] = recovery
            self._touch_job(job)
            self._write(state)
            return deepcopy(job)

    @staticmethod
    def _recovery_destination(job: dict, recovery: dict, destination: dict) -> dict:
        destination = _destination(destination)
        if destination["kind"] not in {"absolute", "preset"} or destination.get("role") != "original":
            raise NavigationPointError("point_recovery_destination_invalid")
        identity = job["binding"]["source_identity"]
        actual = destination.get("binding")
        if not isinstance(actual, dict) or not actual:
            raise NavigationPointError("point_recovery_destination_invalid")
        for key in ("node_token", "profile_token", "configuration_token"):
            if identity.get(key) is not None and actual.get(key) is not None and identity[key] != actual[key]:
                raise NavigationPointError("point_node_binding_changed")
        if destination["kind"] == "preset":
            pending = recovery.get("pending") or {}
            if (recovery.get("creation_status") != "resolved"
                    or destination["preset_token"] != recovery.get("resolved_token")
                    or destination.get("owner_id") != recovery["owner_id"]
                    or any(destination.get(key) != pending.get(key)
                           for key in ("binding", "preset_name", "zoom", "optical_state", "preserve_zoom"))):
                raise NavigationPointError("point_recovery_unresolved")
        return destination

    def begin_recovery_creation(self, camera_id: str, job_id: str, *, expected_revision: int,
                                pending: dict, node_token: str, baseline_presets: list[dict]) -> dict:
        """Authorize one original-preset dispatch only after its intent is durable."""
        _safe_document(pending)
        if not isinstance(pending, dict) or pending.get("kind") != "pending_preset" or pending.get("role") != "original":
            raise NavigationPointError("point_recovery_invalid")
        if not isinstance(pending.get("binding"), dict) or not pending["binding"]:
            raise NavigationPointError("point_recovery_invalid")
        _identifier(pending.get("idempotency_key"))
        name = _identifier(pending.get("preset_name"))
        node_token = _identifier(node_token)
        baseline = [_inventory_preset(value) for value in baseline_presets]
        tokens = [value["token"] for value in baseline]
        if any(value["name"] == name for value in baseline):
            raise NavigationPointError("point_creation_name_conflict")
        pending_tokens = pending.get("baseline_tokens")
        if (not isinstance(pending_tokens, list) or any(not isinstance(value, str) for value in pending_tokens)
                or len(set(tokens)) != len(tokens) or sorted(pending_tokens) != sorted(tokens)):
            raise NavigationPointError("point_recovery_invalid")
        with self._lock:
            state = self._read(camera_id)
            job = self._job(state, job_id)
            recovery = job.get("recovery")
            if not recovery or pending.get("owner_id") != recovery["owner_id"]:
                raise NavigationPointError("point_recovery_conflict")
            if recovery["pending"] is not None:
                if recovery["pending"] != pending or recovery["node_token"] != node_token:
                    raise NavigationPointError("point_recovery_conflict")
                return {**deepcopy(recovery), "dispatch_allowed": False}
            self._job(state, job_id, expected_revision)
            identity = job["binding"]["source_identity"]
            if pending["binding"].get("node_token") not in {None, node_token}:
                raise NavigationPointError("point_node_binding_changed")
            for key in ("node_token", "profile_token", "configuration_token"):
                if (identity.get(key) is not None and pending["binding"].get(key) is not None
                        and identity[key] != pending["binding"][key]):
                    raise NavigationPointError("point_node_binding_changed")
            if (identity.get("node_token") != node_token and (identity.get("node_token") is not None
                    or not identity.get("profile_token")
                    or (pending.get("binding") or {}).get("profile_token") != identity["profile_token"])):
                raise NavigationPointError("point_node_binding_changed")
            if (job["status"] != "running" or job["physical_state"] != "stopped"
                    or recovery["destination"] is not None or recovery["state"] != "preparing"):
                raise NavigationPointError("point_recovery_unqualified")
            recovery.update(pending=deepcopy(pending), node_token=node_token, creation_status="uncertain",
                            resolved_token=None)
            self._touch_job(job)
            self._write(state)
            return {**deepcopy(recovery), "dispatch_allowed": True}

    def reconcile_recovery_creation(self, camera_id: str, job_id: str, *, presets: list[dict],
                                    receipt_token: str | None = None) -> dict:
        """Reconcile the saved original intent; this method never authorizes a write."""
        inventory = [_inventory_preset(value) for value in presets]
        if receipt_token is not None:
            _identifier(receipt_token)
        with self._lock:
            state = self._read(camera_id)
            job = self._job(state, job_id)
            recovery = job.get("recovery")
            if not recovery or not recovery["pending"]:
                raise NavigationPointError("point_recovery_unavailable")
            pending = recovery["pending"]
            matches = [value for value in inventory if value["name"] == pending["preset_name"]]
            known = recovery.get("resolved_token")
            expected = known or receipt_token
            if (len(matches) != 1 or matches[0]["token"] in pending["baseline_tokens"]
                    or known is not None and receipt_token is not None and known != receipt_token
                    or expected is not None and matches[0]["token"] != expected):
                recovery.update(creation_status="unresolved", error="point_recovery_unresolved")
                job.update(status="recovery_required", phase="reconciling", error="point_recovery_unresolved")
            else:
                recovery.update(creation_status="resolved", resolved_token=matches[0]["token"], error=None)
                destination = {key: deepcopy(value) for key, value in pending.items()
                               if key not in {"kind", "baseline_tokens", "idempotency_key", "error_code", "resolved_token"}}
                destination.update(kind="preset", preset_token=matches[0]["token"])
                recovery["destination"] = self._recovery_destination(job, recovery, destination)
                if recovery["state"] == "preparing":
                    recovery["state"] = "prepared"
            self._touch_job(job)
            self._write(state)
            return deepcopy(recovery)

    def set_recovery_destination(self, camera_id: str, job_id: str, *, expected_revision: int,
                                 destination: dict) -> dict:
        """Record the adapter's exact destination before any departure."""
        with self._lock:
            state = self._read(camera_id)
            job = self._job(state, job_id, expected_revision)
            recovery = job.get("recovery")
            if not recovery:
                raise NavigationPointError("point_recovery_unavailable")
            destination = self._recovery_destination(job, recovery, destination)
            if recovery["destination"] is not None:
                if recovery["destination"] != destination:
                    raise NavigationPointError("point_recovery_conflict")
                return deepcopy(job)
            if (job["status"] != "running" or job["physical_state"] != "stopped"
                    or recovery["pending"] is not None):
                raise NavigationPointError("point_recovery_unqualified")
            recovery.update(destination=destination, state="prepared")
            self._touch_job(job)
            self._write(state)
            return deepcopy(job)

    def observe_recovery(self, camera_id: str, job_id: str, *, expected_revision: int,
                         state: str | None = None, physical_state: str | None = None,
                         observed_at: float | None = None, evidence: dict | None = None,
                         error: str | None = None, checkpoint: dict | None = None) -> dict:
        """Journal cleanup even for a blocked job without making it runnable."""
        from .panorama_navigation import MAXIMUM_LIVE_CENTER_ERROR_PIXELS
        from .panorama_scan import _return_confirmed
        if state is not None and state not in {"returning", "returned", "stopped", "interrupted"}:
            raise NavigationPointError("point_recovery_state_invalid")
        if physical_state is not None and physical_state not in {"unknown", "moving", "settling", "stopped", "stop_unconfirmed"}:
            raise NavigationPointError("point_physical_state_invalid")
        if checkpoint is not None and not isinstance(checkpoint, dict):
            raise NavigationPointError("point_recovery_invalid")
        _safe_document(checkpoint)
        _safe_document(evidence)
        if observed_at is not None and not _finite(observed_at):
            raise NavigationPointError("point_observation_invalid")
        if state in {"returned", "stopped"}:
            if (physical_state != "stopped" or not _finite(observed_at)
                    or not 0 <= time.time() - observed_at <= 5
                    or not isinstance(evidence, dict) or evidence.get("state") != "observed"
                    or evidence.get("physical_state") != "stopped"):
                raise NavigationPointError("point_stop_observation_required")
            if state == "returned":
                measurement = evidence.get("measurement")
                if (evidence.get("return_observed") is not True or not isinstance(measurement, dict)
                        or not _return_confirmed(measurement, MAXIMUM_LIVE_CENTER_ERROR_PIXELS)):
                    raise NavigationPointError("point_return_unconfirmed")
        with self._lock:
            document = self._read(camera_id)
            job = self._job(document, job_id, expected_revision)
            recovery = job.get("recovery")
            if not recovery:
                raise NavigationPointError("point_recovery_unavailable")
            if job["status"] not in _ACTIVE | {"recovery_required", "interrupted"}:
                raise NavigationPointError("point_job_not_running")
            blocked = _blocks_motion(job)
            if state in {"returning", "returned"} and (not recovery["destination"]
                    or recovery["pending"] and recovery["creation_status"] != "resolved"):
                raise NavigationPointError("point_recovery_unresolved")
            if checkpoint is not None:
                recovery["checkpoint"] = deepcopy(checkpoint)
            if state is not None:
                recovery.update(state=state, error=error)
            if physical_state is not None:
                recovery["physical_state"] = physical_state
                job["physical_state"] = physical_state
            if observed_at is not None:
                recovery["observed_at"] = observed_at
                job["last_observation_at"] = observed_at
            if evidence is not None:
                recovery["evidence"] = deepcopy(evidence)
            if state == "interrupted" and physical_state != "stopped":
                job.update(status="recovery_required", error=error or "point_recovery_unconfirmed")
            if blocked and not _blocks_motion(job):
                # Observing a recovered process at rest is not authorization
                # to release its pending return/cleanup or admit another job.
                job.update(status="recovery_required", error=job.get("error") or "point_recovery_pending")
            self._touch_job(job)
            self._write(document)
            return deepcopy(job)

    def complete_recovery_cleanup(self, camera_id: str, job_id: str, *, expected_revision: int) -> dict:
        """Record a caller-verified cleanup; no resource is deleted by the store."""
        with self._lock:
            state = self._read(camera_id)
            job = self._job(state, job_id, expected_revision)
            recovery = job.get("recovery")
            if (not recovery or recovery["state"] != "returned" or recovery["physical_state"] != "stopped"
                    or recovery["pending"] and recovery["creation_status"] != "resolved"):
                raise NavigationPointError("point_recovery_unconfirmed")
            if recovery["cleanup_confirmed"]:
                return deepcopy(job)
            blocked = _blocks_motion(job)
            recovery.update(cleanup_confirmed=True, cleaned_at=time.time())
            if blocked and not _blocks_motion(job):
                job.update(status="recovery_required", error=job.get("error") or "point_recovery_pending")
            self._touch_job(job)
            self._write(state)
            return deepcopy(job)

    def invalidate_bindings(self, camera_id: str, source_id: str, binding: dict) -> dict:
        context = PointBinding.model_validate(binding).model_dump(mode="json")
        with self._lock:
            state = self._read(camera_id)
            changed = False
            for point in state["points"].values():
                current = point["bindings"].get(source_id, {}).get(context["artifact_id"])
                if current and any(current.get(key) != value for key, value in context.items()):
                    current.update(status="needs_revalidation", reason="geometry_or_source_changed")
                    point.update(status="needs_revalidation", revision=point["revision"] + 1)
                    changed = True
            if changed:
                self._write(state)
            return deepcopy(state)

    def recover_interrupted(self) -> list[dict]:
        """Persist uncertainty at startup; never schedule or dispatch a camera operation."""
        recovered = []
        with self._lock:
            for path in self.root.glob("*.json"):
                try:
                    identity = json.loads(path.read_text())["camera_id"]
                except (KeyError, ValueError, OSError) as error:
                    raise NavigationPointError("point_store_unreadable") from error
                if path != self._path(identity):
                    raise NavigationPointError("point_store_unreadable")
                state = self._read(identity)
                changed = False
                for job in state["jobs"].values():
                    resuming = (job.get("resumption") or {}).get("status") == "running"
                    if job["status"] not in _ACTIVE and not resuming:
                        continue
                    uncertain = any(item["creation"] and item["creation"]["status"] != "resolved" for item in job["items"])
                    job.update(status="recovery_required" if uncertain or resuming else "interrupted", phase="interrupted",
                               physical_state="unknown", error="process_interrupted")
                    if resuming:
                        job["resumption"].update(status="interrupted", finished_at=time.time())
                    for item in job["items"]:
                        if item["status"] in {"pending", "running"}:
                            item.update(status="interrupted", phase="interrupted")
                    self._touch_job(job)
                    recovered.append(deepcopy(job))
                    changed = True
                if changed:
                    self._write(state)
        return recovered

    def begin_resumption(self, camera_id: str, job_id: str, *, expected_revision: int) -> dict:
        """Expose and fence a deliberate recovery before it acquires camera control."""
        with self._lock:
            state = self._read(camera_id)
            job = self._job(state, job_id, expected_revision)
            if job["status"] not in {"interrupted", "partial", "failed", "recovery_required"}:
                raise NavigationPointError("point_job_not_resumable")
            if any(other["id"] != job_id and _blocks_motion(other) for other in state["jobs"].values()):
                raise NavigationPointError("point_preparation_busy")
            job.update(status="recovery_required", phase="recovering", error=None,
                       resumption={"id": uuid.uuid4().hex, "status": "running", "started_at": time.time()})
            self._touch_job(job)
            self._write(state)
            return deepcopy(job)

    def fail_resumption(self, camera_id: str, job_id: str, *, error: str) -> dict:
        with self._lock:
            state = self._read(camera_id)
            job = self._job(state, job_id)
            resumption = job.get("resumption")
            if resumption and resumption["status"] == "running":
                resumption.update(status="failed", finished_at=time.time())
                job.update(status="recovery_required", phase="recovery_required", error=_identifier(error))
                self._touch_job(job)
                self._write(state)
            return deepcopy(job)

    def resume_job(self, camera_id: str, job_id: str, *, expected_revision: int,
                   binding: dict, stopped_observation_at: float,
                   point_ids: list[str] | None = None) -> dict:
        context = PointBinding.model_validate(binding).model_dump(mode="json")
        if not _finite(stopped_observation_at) or not 0 <= time.time() - stopped_observation_at <= 5:
            raise NavigationPointError("point_stop_observation_required")
        with self._lock:
            state = self._read(camera_id)
            job = self._job(state, job_id, expected_revision)
            if job["status"] not in {"interrupted", "partial", "failed", "recovery_required"}:
                raise NavigationPointError("point_job_not_resumable")
            if job["binding"] != context:
                raise NavigationPointError("point_draft_binding_changed")
            recovery = job.get("recovery")
            if recovery and (recovery["state"] != "returned" or not recovery.get("cleanup_confirmed")):
                raise NavigationPointError("point_recovery_pending")
            if any(other["id"] != job_id and _blocks_motion(other)
                   for other in state["jobs"].values()):
                raise NavigationPointError("point_preparation_busy")
            available = {item["point_id"] for item in job["items"] if item["status"] not in {"ready", "removed"}}
            selected = available if point_ids is None else set(point_ids)
            if (not selected <= available
                    or point_ids is not None and len(selected) != len(point_ids)):
                raise NavigationPointError("point_job_request_invalid")
            for item in job["items"]:
                if item["creation"] and item["creation"]["status"] != "resolved":
                    raise NavigationPointError("point_creation_unresolved")
                if item["point_id"] in selected:
                    item.update(status="pending", phase="pending", error=None)
            job.update(status="queued", phase="queued", physical_state="stopped",
                       current_point_id=None, last_observation_at=stopped_observation_at, error=None)
            if point_ids == []:
                job.update(status="interrupted" if available else "completed",
                           phase="interrupted" if available else "complete")
            if job.get("resumption"):
                job["resumption"].update(status="completed", finished_at=time.time())
            self._touch_job(job)
            self._write(state)
            return deepcopy(job)
