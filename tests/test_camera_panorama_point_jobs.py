"""Preparation orchestration against durable state; no camera hardware is contacted."""

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
import json
import zipfile
from functools import wraps
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import numpy as np
import pytest

from toposync_ext_cameras.navigation_points import NavigationPointError, NavigationPointStore
from toposync_ext_cameras.panorama_capture import PanoramaCaptureError
from toposync_ext_cameras.panorama_point_jobs import PanoramaPointJobs
from toposync_ext_cameras.panorama_scan import _Stopped
from test_camera_navigation_points import binding, draft


def async_test(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        return asyncio.run(function(*args, **kwargs))
    return wrapped


class Camera:
    def __init__(self, world, **kwargs):
        self.world = world
        self.owner_id = kwargs["job_id"]
        self.dispatch_guard = None
        self.closed = False
        world["cameras"].append(self)

    async def discover(self):
        return {"motion_automation": {}}

    async def acquire(self):
        self.world["acquires"] += 1

    async def close(self):
        self.closed = True

    async def stop(self):
        self.world["stops"] += 1
        self.world["release"].set()

    async def _preset_inventory(self):
        return deepcopy(self.world["presets"])

    def native_binding(self):
        return {"profile_token": "profile-1", "node_token": "node-1"}

    async def save_return(self, role="original", *, before_create=None, destination_kind="auto", **kwargs):
        self.dispatch_guard()
        if role == "original" or destination_kind == "absolute":
            return {"kind": "absolute", "role": role, "pan": .1, "tilt": .2, "zoom": None,
                    "space": "native", "binding": self.native_binding(), "preserve_zoom": role == "reference"}
        pending = {"kind": "pending_preset", "role": role, "owner_id": self.owner_id,
                   "preset_name": "Pano " + self.owner_id, "idempotency_key": self.owner_id + "-create",
                   "binding": self.native_binding(), "zoom": None, "preserve_zoom": True}
        await before_create(pending)
        self.dispatch_guard()
        self.world["creates"] += 1
        token = str(len(self.world["presets"]) + 1)
        self.world["presets"].append({"token": token, "name": pending["preset_name"]})
        if self.world["lose_receipt"]:
            self.world["lose_receipt"] = False
            raise PanoramaCaptureError("return_creation_unconfirmed")
        return {**pending, "kind": "preset", "preset_token": token}

    async def bind_reference_destination(self, saved, **kwargs):
        self.world["bound"].append(saved)

    async def external_preset_reference(self, preset_token, expected_name, **kwargs):
        return {"kind": "preset", "role": "reference", "ownership": "external", "preset_token": preset_token,
                "preset_name": expected_name, "binding": self.native_binding(), "preserve_zoom": True}

    async def verify_return_optical_state(self, saved):
        if self.world["bad_optics"]:
            raise PanoramaCaptureError("return_optical_state_mismatch")

    async def return_to(self, saved):
        self.dispatch_guard()
        self.world["returns"].append(saved)

    async def remove_return(self, saved):
        self.world["removed"].append(saved)


class Scan:
    def __init__(self, camera, directory, progress, cancelled, checkpoint):
        self.camera, self.directory, self.progress, self.cancelled = camera, Path(directory), progress, cancelled
        self.directory.mkdir(parents=True, exist_ok=True)
        self.checkpoint = checkpoint
        self.point_session_id = None
        self.physical_state = "unknown"
        self.acquired = self.returning = False
        self.last_frame = {"image": np.zeros((8, 8, 3), dtype=np.uint8)}
        self.last_pose = {}
        self.saved_return = None
        self.stops = 0

    def _check(self):
        if self.cancelled():
            raise _Stopped

    async def _persist(self):
        await self.progress({})

    async def _confirm_stop(self, **kwargs):
        self.stops += 1
        self.physical_state = "stop_unconfirmed" if self.camera.world["uncertain_stop"] and self.stops > 1 else "stopped"

    async def _reference_window(self):
        self._check()
        return self.last_frame

    async def _move(self, command, **kwargs):
        self._check()
        await command()
        transition = self.camera.world.get("native_transition")
        if transition in {"motion_not_observed", "stability_timeout", "return_command_uncertain"}:
            self.physical_state = "unknown"
            raise PanoramaCaptureError(transition)
        self.physical_state = "stopped"
        if transition == "stationary":
            return {"frame": self.last_frame, "pose": {}, "stable": False, "stationary": True}
        return {"frame": self.last_frame, "pose": {}, "stable": True}

    async def _restore(self, *, direction_provider, maximum_error_pixels=3):
        self._check()
        assert direction_provider.__self__.scanner is self
        assert direction_provider.__func__ is Navigator.return_probe_direction
        self.camera.world["original_returns"] += 1
        self.camera.world["return_tolerance"] = maximum_error_pixels
        self.camera.world.setdefault("return_epochs", []).append(self.checkpoint.get("return_epoch"))
        await self.camera.return_to(self.saved_return)
        if self.camera.world["fail_original"]:
            raise PanoramaCaptureError("point_original_return_unconfirmed")
        self.physical_state = "restored"
        (self.directory / "return-validation.json").write_text(json.dumps({"displacement": 11.8, "verified": True, "overlap": .99}))


class Navigator:
    def __init__(self, scanner, localizer):
        self.scanner, self.localizer, self.departed = scanner, localizer, False
        from toposync_ext_cameras.processing.panorama_localization_replay import LocalizationReplay
        self.localization_replay = LocalizationReplay()

    async def return_probe_direction(self, axis, frame, matching):
        return None

    async def locate(self):
        self.scanner._check()
        if self.scanner.camera.world["ambiguous"]:
            raise PanoramaCaptureError("panorama_visual_localization_failed")
        return {"rotation_matrix": np.eye(3).tolist()}

    async def aim(self, ray, **kwargs):
        self.scanner._check()
        world = self.scanner.camera.world
        world["aims"] += 1
        if world["block_aim"]:
            world["entered"].set()
            await world["release"].wait()
            self.scanner._check()
        self.departed = False
        return {"verified": True, "kind": "visual_aim_verified", "measurement": {"center_error_pixels": 1}}

    async def _pulse(self, *args):
        self.scanner._check()
        self.departed = True
        self.scanner.camera.world["departures"] += 1
        self.scanner.camera.world.setdefault("pulses", []).append(args)

    async def _target_measurement(self, *args):
        return {"center_error_pixels": 30 if self.departed else 1}

    def _reserve_command(self):
        pass

    async def observe_native_reference(self, destination):
        from toposync_ext_cameras.panorama_navigation import VisualNavigator
        return await VisualNavigator.observe_native_reference(self, destination)

    async def approach_reference(self, destination, ray, *, purpose="destination"):
        await self.scanner.camera.verify_return_optical_state(destination)
        await self.scanner.camera.return_to(destination)
        self.departed = purpose == "approach"
        return {"state": "observed", "verified": True, "arrival_verified": True, "purpose": "destination",
                "measurement": {"center_error_pixels": 1}, "native_measurement": {"center_error_pixels": 20},
                "native_rotation_matrix": np.eye(3).tolist()}


@asynccontextmanager
async def hold(*args, **kwargs):
    yield


def setup(tmp_path, monkeypatch, *, kind="prepare", count=1, persistence="preset", validation_departure=None):
    import toposync_ext_cameras.panorama_point_jobs as module
    monkeypatch.setattr(module, "_Scan", Scan)
    monkeypatch.setattr(module, "VisualNavigator", Navigator)
    monkeypatch.setattr(module, "require_motion_automation", lambda *args: None)
    world = {"cameras": [], "presets": [], "bound": [], "returns": [], "removed": [], "acquires": 0,
             "stops": 0, "creates": 0, "aims": 0, "departures": 0, "original_returns": 0,
             "lose_receipt": False, "bad_optics": False, "uncertain_stop": False, "fail_original": False,
             "ambiguous": False, "block_aim": False, "entered": asyncio.Event(), "release": asyncio.Event()}
    store = NavigationPointStore(tmp_path / "points")
    points = [draft(persistence=persistence) for _ in range(count)]
    state = store.save_draft("camera", "main", expected_revision=0, binding=binding(), points=points)
    if kind == "recognize":
        world["presets"] = [{"token": "external" if index == 0 else f"external-{index}",
                             "name": "User's own preset"} for index in range(count)]
        state = store.merge_inventory("camera", [{"node_token": "node-1", "profile_tokens": ["profile-1"],
            "configuration_tokens": [], "status": "consulted", "presets": world["presets"]}])
        points = [point for point in state["points"].values() if point.get("resource")]
    panorama = SimpleNamespace(root=tmp_path / "panorama", services=None,
        app=SimpleNamespace(state=SimpleNamespace()), reference_coordinator=SimpleNamespace(hold=hold),
        reference_localizer=AsyncMock(return_value=SimpleNamespace(model_digest="a" * 64, lens={"width": 8, "height": 8},
            target_reference=lambda ray: {"id": "covered"} if kind == "recognize" else None)),
        camera_factory=lambda **kwargs: Camera(world, **kwargs),
        _read=lambda path: json.loads(path.read_text()) if path.exists() else None)
    service = SimpleNamespace(store=store, panorama=panorama)
    worker = PanoramaPointJobs(service)
    worker._binding = AsyncMock(return_value=({}, {}, {}))
    job = store.create_job("camera", "main", expected_revision=state["revision"], idempotency_key="start",
                           kind=kind, binding=binding(), point_ids=[point["id"] for point in points],
                           validation_departure=validation_departure)
    return worker, store, job, points, world


async def run(worker, job):
    worker.schedule(job)
    return await worker.wait("camera", job["id"])


def test_public_job_reports_latest_resumption_without_rewriting_creation(tmp_path, monkeypatch):
    worker, _, job, _, _ = setup(tmp_path, monkeypatch)
    created_at = job["created_at"]
    assert worker.public(job)["resumed_at"] is None
    for status in ("running", "completed", "failed"):
        job["resumption"] = {"id": "attempt", "status": status, "started_at": created_at + 100}
        public = worker.public(job)
        assert public["resumed_at"] == created_at + 100
        assert public["created_at"] == job["created_at"] == created_at
        assert "resumption" not in public


@async_test
@pytest.mark.parametrize("physical", ["moving", "stopped"])
async def test_progress_persists_recovery_and_physical_state_once(tmp_path, monkeypatch, physical):
    worker, store, job, points, _ = setup(tmp_path, monkeypatch)
    job = store.update_job("camera", job["id"], expected_revision=job["revision"],
                           status="running", phase="preparing", physical_state="unknown")
    async with worker._session(job, points[0]["id"]) as (camera, scanner, _):
        await worker._save_original(job, points[0]["id"], camera, scanner)
        before = worker.get("camera", job["id"])
        write = Mock(wraps=store._write)
        monkeypatch.setattr(store, "_write", write)
        scanner.physical_state = physical
        scanner.checkpoint["progress_marker"] = {"sequence": 17}
        await scanner._persist()
        after = worker.get("camera", job["id"])
        assert after["physical_state"] == after["recovery"]["physical_state"] == physical
        assert after["recovery"]["checkpoint"]["progress_marker"] == {"sequence": 17}
        assert after["status"] == before["status"] and after["phase"] == before["phase"]
        assert after["last_observation_at"] >= before["last_observation_at"]
        if physical == "moving":
            assert after["last_observation_at"] == before["last_observation_at"]
        scanner.checkpoint["progress_marker"]["sequence"] = 18
        assert worker.get("camera", job["id"])["recovery"]["checkpoint"]["progress_marker"]["sequence"] == 17
        assert write.call_count == 1


@async_test
async def test_preparation_reuses_bound_return_comparator_before_native_measurement(tmp_path, monkeypatch):
    from toposync_ext_cameras.panorama_scan import _return_match

    worker, _, job, points, _ = setup(tmp_path, monkeypatch)
    localizer = worker.panorama.reference_localizer.return_value
    recovered = {"verified": True, "overlap": .99, "displacement": 8.0}
    localizer.compare_reference = Mock(return_value=recovered)
    async with worker._session(job, points[0]["id"]) as (_, scanner, navigator):
        reference = scanner.last_frame["image"]
        image = reference.copy()
        comparison = await _return_match(scanner, reference, image,
            matcher=lambda *_: {"verified": False, "code": "insufficient_correspondences"})
        assert comparison["displacement"] == 8.0
        assert comparison["verified"] is True
        assert navigator.localizer is localizer
        localizer.compare_reference.assert_called_once_with(reference, image)
        assert await _return_match(scanner, reference, image, matcher=lambda *_: recovered) == recovered
        assert localizer.compare_reference.call_count == 2


@async_test
@pytest.mark.parametrize("persistence", ["preset", "absolute", "visual"])
async def test_preparation_observes_departure_return_and_original_before_ready(tmp_path, monkeypatch, persistence):
    worker, store, job, points, world = setup(tmp_path, monkeypatch, persistence=persistence)
    result = await run(worker, job)
    assert result["status"] == "completed", result
    assert result["recovery"]["state"] == "returned" and result["recovery"]["cleanup_confirmed"]
    assert world["departures"] == world["original_returns"] == 1
    assert world["return_tolerance"] == 12
    point = store.snapshot("camera")["points"][points[0]["id"]]
    assert point["status"] == "ready" and point["destination"]["kind"] == persistence
    assert point["bindings"]["main"][binding()["artifact_id"]]["evidence"]["observed_rotation_matrix"] == np.eye(3).tolist()
    assert all(camera.closed for camera in world["cameras"])
    assert world["creates"] == (1 if persistence == "preset" else 0)


@async_test
@pytest.mark.parametrize("reference", ["none", "compatible", "different_zoom"])
async def test_retry_recalls_its_created_preset_before_refining_and_still_verifies_round_trip(tmp_path, monkeypatch, reference):
    native_departure = reference == "compatible"
    worker, store, job, points, world = setup(tmp_path, monkeypatch)
    depart = worker._depart
    monkeypatch.setattr(worker, "_depart", AsyncMock(side_effect=PanoramaCaptureError("panorama_visual_localization_failed")))
    result = await run(worker, job)
    assert result["status"] == "partial" and world["creates"] == 1
    monkeypatch.setattr(worker, "_depart", depart)
    approach = AsyncMock(side_effect=AssertionError("Retry must use its reconciled preset"))
    monkeypatch.setattr(worker, "_approach", approach)
    if reference != "none":
        destination = deepcopy(result["items"][0]["creation"]["pending"])
        destination.update(kind="preset", preset_token="nearby")
        if reference == "different_zoom":
            optics = dict(source="ONVIF.GetStatus", space="urn:zoom", position=.9)
            destination["optical_state"] = dict(optics, position=.4)
            monkeypatch.setattr(Camera, "navigation_optical_state", AsyncMock(return_value=optics), raising=False)
        monkeypatch.setattr(store, "prepared_references", lambda *args: [{"id": "nearby", "ray": [0, .1, .995], "destination": destination}])
    before = len(world["returns"])
    resumed = await worker.resume("camera", job["id"], SimpleNamespace(expected_revision=result["revision"], point_ids=None))
    result = await worker.wait("camera", resumed["id"])
    assert result["status"] == "completed", result
    assert world["creates"] == 1 and world["departures"] == (0 if native_departure else 1)
    assert [destination["kind"] for destination in world["returns"][before:]] == ["preset"] * (3 if native_departure else 2) + ["absolute"]
    approach.assert_not_awaited()


@async_test
async def test_existing_resource_is_recognized_without_creation_ownership_or_deletion(tmp_path, monkeypatch):
    worker, store, job, points, world = setup(tmp_path, monkeypatch, kind="recognize")
    result = await run(worker, job)
    assert result["status"] == "completed", result
    point = store.snapshot("camera")["points"][points[0]["id"]]
    assert point["ownership"] == "external" and point["resource"]["token"] == "external"
    assert point["bindings"]["main"][binding()["artifact_id"]]["u"] == pytest.approx(.5)
    assert world["creates"] == 0 and world["removed"] == []


@async_test
@pytest.mark.parametrize("write_failure", [False, True])
async def test_preparation_preserves_exact_localization_inputs_after_camera_release(tmp_path, monkeypatch, caplog, write_failure):
    from toposync_ext_cameras.processing.panorama_localization_replay import LocalizationReplay

    worker, _, job, points, world = setup(tmp_path, monkeypatch, kind="recognize")
    original_locate, original_preserve = Navigator.locate, LocalizationReplay.preserve
    image = np.arange(192, dtype=np.uint8).reshape(8, 8, 3)
    writes = []

    async def locate(self):
        result = await original_locate(self)
        self.localization_replay.observe({"image": image, "capture_evidence": {"sequence": 17},
            "received_monotonic": 10.}, result)
        return result

    def preserve(self, directory, operation):
        assert all(camera.closed for camera in world["cameras"])
        assert job["id"] not in worker.sessions
        assert world["original_returns"] == 1
        writes.append(operation)
        if write_failure:
            raise OSError("private diagnostic must not enter public errors")
        original_preserve(self, directory, operation)

    monkeypatch.setattr(Navigator, "locate", locate)
    monkeypatch.setattr(LocalizationReplay, "preserve", preserve)
    result = await run(worker, job)
    assert result["status"] == "completed" and result["physical_state"] == "stopped"
    assert len(writes) == 1
    assert writes[0]["job_id"] == job["id"] and writes[0]["point_id"] == points[0]["id"]
    assert writes[0]["model_sha256"] == "a" * 64
    if write_failure:
        assert "localization_replay_write_failed" in caplog.text
        assert "private diagnostic" not in caplog.text
    else:
        archives = list((tmp_path / "navigation-point-localization").glob("*.zip"))
        assert len(archives) == 1
        with zipfile.ZipFile(archives[0]) as archive:
            metadata = json.loads(archive.read("manifest.json"))
            assert metadata["operation"] == writes[0]
            assert metadata["frames"][0]["capture_evidence"] == {"sequence": 17}
            with archive.open("frame-0.npy") as stream:
                np.testing.assert_array_equal(np.load(stream, allow_pickle=False), image)


@async_test
@pytest.mark.parametrize("reason,status", [
    ("panorama_visual_localization_failed", "unlocated"),
    ("panorama_visual_localization_ambiguous", "unlocated"),
    ("panorama_visual_support_insufficient", "unlocated"),
    ("panorama_frame_not_recent", "failed"),
    ("control_lost", "failed"),
])
async def test_recognition_distinguishes_unlocated_preset_and_continues_after_return(tmp_path, monkeypatch, reason, status):
    worker, store, job, points, world = setup(tmp_path, monkeypatch, kind="recognize", count=2)
    inventory = deepcopy(world["presets"])
    original_locate = Navigator.locate

    async def locate(self):
        current = worker.get("camera", job["id"])
        if current["current_point_id"] == points[0]["id"] and current["phase"] == "visiting":
            raise PanoramaCaptureError(reason)
        return await original_locate(self)

    monkeypatch.setattr(Navigator, "locate", locate)
    result = await run(worker, job)
    assert result["status"] == "partial" and result["physical_state"] == "stopped"
    assert [item["status"] for item in result["items"]] == [status, "ready"]
    assert result["items"][0]["error"] == reason
    assert result["counts"][status] == 1 and result["counts"]["ready"] == 1
    assert world["original_returns"] == 2
    assert result["recovery"]["state"] == "returned" and result["recovery"]["cleanup_confirmed"]
    point = store.snapshot("camera")["points"][points[0]["id"]]
    assert point["ownership"] == "external" and point["bindings"] == {}
    assert world["presets"] == inventory and world["creates"] == 0 and world["removed"] == []
    assert worker.public(result)["items"][0]["status"] == status


@async_test
async def test_recognition_rejects_uncovered_center_before_departing_and_continues(tmp_path, monkeypatch):
    worker, store, job, points, world = setup(tmp_path, monkeypatch, kind="recognize", count=2)
    inventory = deepcopy(world["presets"])
    localizer = worker.panorama.reference_localizer.return_value
    localizer.target_reference = Mock(side_effect=[None, {"id": "covered"}])

    result = await run(worker, job)

    assert result["status"] == "partial" and result["physical_state"] == "stopped"
    assert [item["status"] for item in result["items"]] == ["unlocated", "ready"]
    assert result["items"][0]["error"] == "panorama_target_outside_coverage"
    assert world["departures"] == 1 and world["aims"] == 0
    assert world["original_returns"] == 2
    assert result["recovery"]["state"] == "returned" and result["recovery"]["cleanup_confirmed"]
    assert store.snapshot("camera")["points"][points[0]["id"]]["bindings"] == {}
    assert world["presets"] == inventory and world["creates"] == 0 and world["removed"] == []
    assert localizer.target_reference.call_count == 2


@async_test
async def test_unlocated_preset_does_not_allow_queue_to_continue_without_original_return(tmp_path, monkeypatch):
    worker, _, job, _, world = setup(tmp_path, monkeypatch, kind="recognize", count=2)
    world["fail_original"] = True

    async def locate(self):
        if worker.get("camera", job["id"])["phase"] == "visiting":
            raise PanoramaCaptureError("panorama_visual_localization_failed")
        return {"rotation_matrix": np.eye(3).tolist()}

    monkeypatch.setattr(Navigator, "locate", locate)
    result = await run(worker, job)
    assert result["status"] == "recovery_required"
    assert [item["status"] for item in result["items"]] == ["unlocated", "interrupted"]
    assert world["acquires"] == 1 and world["original_returns"] == 1
    assert result["recovery"]["state"] != "returned"
    assert world["creates"] == 0 and world["removed"] == []


@async_test
@pytest.mark.parametrize("failure", ["return", "initial", "newer_observation"])
async def test_failed_recognition_return_revalidates_only_its_frozen_reference(tmp_path, monkeypatch, failure):
    worker, store, job, points, world = setup(tmp_path, monkeypatch, kind="recognize")
    assert (await run(worker, job))["status"] == "completed"
    identifier = points[0]["id"]
    state = store.snapshot("camera")
    state["points"][identifier]["bindings"]["other"] = deepcopy(state["points"][identifier]["bindings"]["main"])
    store._write(state)
    state = store.snapshot("camera")
    previous = deepcopy(state["points"][identifier])
    retry = store.create_job("camera", "main", expected_revision=state["revision"], idempotency_key="recognize-again",
                             kind="recognize", binding=binding(), point_ids=[identifier])

    async def failed_return(self, destination, ray):
        if failure == "newer_observation":
            current = store.snapshot("camera")
            current["points"][identifier]["revision"] += 1
            store._write(current)
        raise PanoramaCaptureError("visual_correction_diverged")

    monkeypatch.setattr(Navigator, "approach_reference", failed_return)
    world["ambiguous"] = failure == "initial"
    result = await run(worker, retry)
    assert result["items"][0]["status"] == "failed"
    current = store.snapshot("camera")["points"][identifier]
    linked = current["bindings"]["main"][binding()["artifact_id"]]
    assert linked["status"] == ("needs_revalidation" if failure == "return" else "ready")
    assert linked["evidence"] == previous["bindings"]["main"][binding()["artifact_id"]]["evidence"]
    assert current["bindings"]["other"] == previous["bindings"]["other"]
    assert current["resource"] == previous["resource"] and current["ownership"] == "external"
    assert world["creates"] == 0 and world["removed"] == []
    assert bool(store.prepared_references("camera", "main", binding())) is (failure != "return")


@async_test
@pytest.mark.parametrize("reason", [None, "visual_error_increased", "visual_response_inconsistent"])
async def test_return_terminal_diagnostic_is_persisted_before_recovery_failure(tmp_path, monkeypatch, reason):
    worker, _, job, _, _ = setup(tmp_path, monkeypatch)

    async def failed_restore(scanner, **kwargs):
        scanner.checkpoint["issues"] = [{"code": "return_framing_unconfirmed", "reason": "panorama_frame_not_recent"}]
        if reason:
            scanner.checkpoint["return_corrections"] = [{"reason": reason, "state": "observed"}]
        scanner.physical_state = "stopped"

    monkeypatch.setattr(Scan, "_restore", failed_restore)
    result = await run(worker, job)
    assert result["status"] == "recovery_required"
    assert result["error"] == "point_original_return_unconfirmed"
    assert result["recovery"]["checkpoint"]["issues"] == [
        {"code": "return_framing_unconfirmed", "reason": "panorama_frame_not_recent"}]
    assert worker.public(result)["recovery"]["error"] == (reason or "point_original_return_unconfirmed")


@async_test
async def test_failed_durable_intent_does_not_dispatch_setpreset(tmp_path, monkeypatch):
    worker, store, job, points, world = setup(tmp_path, monkeypatch)
    def fail(*args, **kwargs):
        raise OSError("disk unavailable")
    monkeypatch.setattr(store, "begin_creation", fail)
    result = await run(worker, job)
    assert result["status"] == "partial"
    assert result["items"][0]["status"] == "failed"
    assert world["creates"] == 0 and world["original_returns"] == 1


@async_test
async def test_lost_receipt_is_reconciled_and_resume_does_not_create_again(tmp_path, monkeypatch):
    worker, store, job, points, world = setup(tmp_path, monkeypatch)
    world["lose_receipt"] = True
    result = await run(worker, job)
    assert result["status"] == "partial", result
    assert result["items"][0]["creation"]["status"] == "resolved"
    assert world["creates"] == 1
    resumed = await worker.resume("camera", job["id"], SimpleNamespace(expected_revision=result["revision"], point_ids=None))
    result = await worker.wait("camera", resumed["id"])
    assert result["status"] == "completed", result
    assert world["creates"] == 1 and len(world["bound"]) == 1


@async_test
async def test_uncertain_final_stop_blocks_the_next_item(tmp_path, monkeypatch):
    worker, store, job, points, world = setup(tmp_path, monkeypatch, count=2)
    world["uncertain_stop"] = True
    result = await run(worker, job)
    assert result["status"] == "recovery_required", result
    assert result["items"][1]["status"] == "interrupted"
    assert len(world["cameras"]) == 1 and world["creates"] == 1


@async_test
async def test_stop_keeps_original_recovery_and_does_not_recall_after_user_stop(tmp_path, monkeypatch):
    worker, store, job, points, world = setup(tmp_path, monkeypatch)
    world["block_aim"] = True
    worker.schedule(job)
    await world["entered"].wait()
    await worker.stop("camera", job["id"])
    result = await worker.wait("camera", job["id"])
    assert result["status"] == "recovery_required"
    assert world["original_returns"] == 0 and world["creates"] == 0
    assert result["recovery"]["destination"] and not result["recovery"]["cleanup_confirmed"]
    assert all(camera.closed for camera in world["cameras"])


@async_test
@pytest.mark.parametrize("kind,owner,method,phase,late_receipt", [
    ("prepare", Navigator, "locate", "locating", False),
    ("prepare", Camera, "save_return", "saving_original", False),
    ("prepare", Navigator, "aim", "centralizing", False),
    ("prepare", Camera, "save_return", "saving_point", False),
    ("prepare", Camera, "save_return", "saving_point", True),
    ("recognize", Camera, "return_to", "visiting", False),
    ("prepare", Navigator, "_pulse", "validating_return", False),
    ("prepare", Navigator, "approach_reference", "validating_return", False),
    ("prepare", Scan, "_restore", "returning_original", False),
])
async def test_stop_at_preparation_boundaries_prevents_late_mutations(
    tmp_path, monkeypatch, kind, owner, method, phase, late_receipt,
):
    worker, store, job, points, world = setup(tmp_path, monkeypatch, kind=kind)
    entered, release = asyncio.Event(), asyncio.Event()
    original = getattr(owner, method)

    async def delayed(self, *args, **kwargs):
        if worker.get("camera", job["id"])["phase"] != phase:
            return await original(self, *args, **kwargs)
        result = await original(self, *args, **kwargs) if late_receipt else None
        entered.set()
        await release.wait()
        return result if late_receipt else await original(self, *args, **kwargs)

    monkeypatch.setattr(owner, method, delayed)
    worker.schedule(job)
    try:
        await asyncio.wait_for(entered.wait(), 2)
        before = {key: deepcopy(world[key]) for key in ("creates", "departures", "returns", "original_returns", "aims")}
        await worker.stop("camera", job["id"])
    finally:
        release.set()
    result = await worker.wait("camera", job["id"])
    assert result["status"] in {"interrupted", "recovery_required"}
    assert all(world[key] == value for key, value in before.items())
    assert world["stops"] >= 1 and all(camera.closed for camera in world["cameras"])
    assert not worker.sessions and job["id"] not in worker.tasks
    if late_receipt:
        assert world["creates"] == 1
        assert result["items"][0]["creation"]["status"] == "resolved"
        assert result["items"][0]["status"] == "interrupted"
    if phase == "returning_original":
        assert result["items"][0]["status"] == "ready"
        assert store.snapshot("camera")["points"][points[0]["id"]]["bindings"]["main"][binding()["artifact_id"]]["status"] == "ready"


@async_test
async def test_changed_optics_cannot_promote_a_point(tmp_path, monkeypatch):
    worker, store, job, points, world = setup(tmp_path, monkeypatch, kind="recognize")
    world["bad_optics"] = True
    result = await run(worker, job)
    assert result["status"] == "partial", result
    assert result["items"][0]["error"] == "return_optical_state_mismatch"
    assert world["departures"] == 0 and world["original_returns"] == 1
    assert store.snapshot("camera")["points"][points[0]["id"]]["status"] == "unlocated"


@pytest.mark.parametrize("transition", ["motion_not_observed", "stability_timeout", "stationary", "return_command_uncertain"])
@pytest.mark.parametrize("uncertain_stop", [False, True])
@async_test
async def test_recognition_reobserves_a_missed_native_transition_without_recalling(tmp_path, monkeypatch, transition, uncertain_stop):
    worker, store, job, points, world = setup(tmp_path, monkeypatch, kind="recognize")
    world.update(native_transition=transition, uncertain_stop=uncertain_stop)
    result = await run(worker, job)
    if transition == "return_command_uncertain" or uncertain_stop:
        assert result["items"][0]["status"] == "failed"
        assert world["departures"] == 0
    else:
        assert result["status"] == "completed", result
        assert result["items"][0]["status"] == "ready"
        assert world["departures"] == 1
        # One initial visit, one required verification recall and one original return.
        assert len(world["returns"]) == 3


@async_test
async def test_ambiguous_initial_match_never_moves_or_creates(tmp_path, monkeypatch):
    worker, store, job, points, world = setup(tmp_path, monkeypatch)
    world["ambiguous"] = True
    result = await run(worker, job)
    assert result["status"] == "partial", result
    assert not world["returns"] and not world["creates"] and not world["departures"]


@pytest.mark.parametrize("failure", [None, "unavailable", "lease_lost", "cancelled", "changed_position", "generation"])
@async_test
async def test_preparation_records_only_bracketed_native_pose_and_keeps_lease_checks(tmp_path, monkeypatch, failure):
    import time

    worker, store, job, points, world = setup(tmp_path, monkeypatch, kind="recognize")
    monkeypatch.setattr(Camera, "_capabilities", {"position": {"pan": .1, "tilt": .2, "pan_tilt_space": "native"}}, raising=False)
    calls = []

    async def position(camera):
        started = time.monotonic()
        calls.append(started)
        if len(calls) == 2 and failure in {"unavailable", "lease_lost", "cancelled"}:
            raise PanoramaCaptureError("position_unavailable")
        observed = time.monotonic()
        return {"pan": .3 if len(calls) == 2 and failure == "changed_position" else .1,
                "tilt": .2, "zoom": None, "pan_tilt_space": "native", "zoom_space": "",
                "move_status": "IDLE", "error": "", "observed_monotonic": observed,
                "position_provenance": {"pan_tilt": {"source": "ONVIF.GetStatus", "space": "native",
                    "started_monotonic": started, "observed_monotonic": observed}}}

    async def guard(camera):
        if failure == "lease_lost":
            raise PanoramaCaptureError("ptz_lease_lost")
        if failure == "cancelled":
            raise _Stopped
        camera.dispatch_guard()

    original_init = Scan.__init__

    def initialize(scanner, *args, **kwargs):
        original_init(scanner, *args, **kwargs)
        scanner.last_frame.update(capture_instance="decoder", generation=1, sequence=1,
                                  received_monotonic=time.monotonic(), capture_evidence={"frame": 1})

    async def refresh(scanner):
        return {**scanner.last_frame, "sequence": 2, "generation": 2 if failure == "generation" else 1,
                "received_monotonic": time.monotonic(), "capture_evidence": {"frame": 2}}

    original_locate = Navigator.locate

    async def locate(navigator):
        return {**await original_locate(navigator),
                "capture_evidence": deepcopy(navigator.scanner.last_frame["capture_evidence"])}

    monkeypatch.setattr(Camera, "position", position, raising=False)
    monkeypatch.setattr(Camera, "_guard", guard, raising=False)
    monkeypatch.setattr(Scan, "__init__", initialize)
    monkeypatch.setattr(Scan, "refresh_stopped_frame", refresh, raising=False)
    monkeypatch.setattr(Navigator, "locate", locate)
    result = await run(worker, job)
    assert len(calls) == 2
    point = store.snapshot("camera")["points"][points[0]["id"]]
    if failure in {"lease_lost", "cancelled"}:
        assert result["status"] != "completed"
        assert not point["bindings"]
    else:
        assert result["status"] == "completed", result
        evidence = point["bindings"]["main"][binding()["artifact_id"]]["evidence"]
        assert ("native_pose_image_observation" in evidence) == (failure is None)
        if failure is None:
            assert evidence["native_pose_image_observation"]["qualified"] is True
    assert len(world["returns"]) == 3


@async_test
async def test_old_stop_and_dispatch_guard_cannot_reach_a_successor_session(tmp_path, monkeypatch):
    worker, store, job, points, world = setup(tmp_path, monkeypatch)
    await run(worker, job)
    camera = world["cameras"][0]
    before = world["stops"]
    await worker.stop("camera", job["id"])
    assert world["stops"] == before
    with pytest.raises(_Stopped):
        camera.dispatch_guard()


def test_dispatch_guard_reads_current_status_without_loading_the_catalog(tmp_path, monkeypatch):
    worker, store, job, points, world = setup(tmp_path, monkeypatch)
    camera = object()
    worker.sessions[job["id"]] = (camera, None)

    def forbidden_snapshot(*args):
        raise AssertionError("The per-frame guard must not load the full catalog")

    monkeypatch.setattr(store, "snapshot", forbidden_snapshot)
    worker._guard("camera", job["id"], camera)
    store.update_job("camera", job["id"], expected_revision=job["revision"],
                     status="stopping", phase="stopping", physical_state="stopped")
    with pytest.raises(_Stopped):
        worker._guard("camera", job["id"], camera)


@async_test
async def test_resume_revision_conflict_performs_no_physical_read_or_write(tmp_path, monkeypatch):
    worker, store, job, points, world = setup(tmp_path, monkeypatch)
    with pytest.raises(NavigationPointError, match="point_job_revision_conflict"):
        await worker.resume("camera", job["id"], SimpleNamespace(expected_revision=999, point_ids=None))
    assert not world["cameras"]


@async_test
async def test_ready_point_survives_failed_original_return_and_resume_only_recovers(tmp_path, monkeypatch):
    worker, store, job, points, world = setup(tmp_path, monkeypatch)
    world["fail_original"] = True
    result = await run(worker, job)
    assert result["status"] == "recovery_required"
    assert result["items"][0]["status"] == "ready"
    assert not result["recovery"]["cleanup_confirmed"]
    world["fail_original"] = False
    resumed = await worker.resume("camera", job["id"], SimpleNamespace(expected_revision=result["revision"], point_ids=None))
    result = await worker.wait("camera", resumed["id"])
    assert result["status"] == "completed", result
    assert world["creates"] == 1 and world["departures"] == 1
    assert world["return_epochs"][1].startswith("point-resumption-")
    assert world["return_epochs"][1] != world["return_epochs"][0]


@async_test
async def test_return_failure_preserves_the_preparation_failure(tmp_path, monkeypatch):
    worker, store, job, points, world = setup(tmp_path, monkeypatch)
    world.update(lose_receipt=True, fail_original=True)
    result = await run(worker, job)
    assert result["status"] == "recovery_required"
    assert result["error"] == "point_original_return_unconfirmed"
    assert result["items"][0]["error"] == "return_creation_unconfirmed"
    assert result["items"][0]["creation"]["status"] == "resolved"
    assert world["creates"] == 1 and world["original_returns"] == 1
    assert all(camera.closed for camera in world["cameras"])


@async_test
async def test_interrupted_queue_keeps_the_point_that_requires_recovery(tmp_path, monkeypatch):
    worker, store, job, points, world = setup(tmp_path, monkeypatch, count=3)
    world["fail_original"] = True
    observations = []
    update_job = store.update_job

    def observe(*args, **kwargs):
        result = update_job(*args, **kwargs)
        observations.append(result["current_point_id"])
        return result

    monkeypatch.setattr(store, "update_job", observe)
    result = await run(worker, job)
    assert result["status"] == "recovery_required"
    assert result["current_point_id"] == points[0]["id"]
    assert set(observations) == {None, points[0]["id"]}
    assert [item["status"] for item in result["items"]] == ["ready", "interrupted", "interrupted"]
    assert world["creates"] == 1 and len(world["cameras"]) == 1
    # The durable recovery reference also identifies the point in an older interrupted record.
    result["current_point_id"] = points[-1]["id"]
    assert worker.public(result)["current_point_id"] == points[0]["id"]


@async_test
async def test_resume_reconciles_created_preset_even_when_original_return_still_fails(tmp_path, monkeypatch):
    worker, store, job, points, world = setup(tmp_path, monkeypatch)
    reconcile = store.reconcile_creation
    def conflict(*args, **kwargs):
        raise NavigationPointError("point_resource_conflict")
    monkeypatch.setattr(store, "reconcile_creation", conflict)
    world["fail_original"] = True
    result = await run(worker, job)
    assert result["items"][0]["creation"]["status"] == "uncertain"
    monkeypatch.setattr(store, "reconcile_creation", reconcile)
    with pytest.raises(NavigationPointError, match="point_original_return_unconfirmed"):
        await worker.resume("camera", job["id"], SimpleNamespace(expected_revision=result["revision"], point_ids=None))
    result = worker.get("camera", job["id"])
    assert result["status"] == "recovery_required"
    assert result["items"][0]["creation"]["status"] == "resolved"
    assert world["creates"] == 1 and world["original_returns"] == 2


@async_test
async def test_resume_final_stop_failure_cannot_requeue(tmp_path, monkeypatch):
    worker, store, job, points, world = setup(tmp_path, monkeypatch)
    world["lose_receipt"] = True
    result = await run(worker, job)
    world["uncertain_stop"] = True
    with pytest.raises(NavigationPointError, match="point_stop_observation_required|stop_unconfirmed"):
        await worker.resume("camera", job["id"], SimpleNamespace(expected_revision=result["revision"], point_ids=None))
    result = worker.get("camera", job["id"])
    assert result["status"] != "queued"
    assert job["id"] not in worker.tasks and not worker.sessions
    assert world["creates"] == 1


@async_test
async def test_partial_resume_preserves_ready_items_and_their_resources(tmp_path, monkeypatch):
    worker, store, job, points, world = setup(tmp_path, monkeypatch, count=2)
    world["lose_receipt"] = True
    result = await run(worker, job)
    assert [item["status"] for item in result["items"]] == ["failed", "ready"], result
    ready_before = deepcopy(store.snapshot("camera")["points"][points[1]["id"]])
    await worker.resume("camera", job["id"], SimpleNamespace(expected_revision=result["revision"], point_ids=[points[0]["id"]]))
    result = await worker.wait("camera", job["id"])
    assert result["status"] == "completed", result
    assert store.snapshot("camera")["points"][points[1]["id"]] == ready_before
    assert world["creates"] == 2


@async_test
async def test_progress_storage_failure_still_stops_and_releases_the_camera(tmp_path, monkeypatch):
    worker, store, job, points, world = setup(tmp_path, monkeypatch)
    def fail(*args, **kwargs):
        raise OSError("disk unavailable")
    monkeypatch.setattr(store, "observe_recovery", fail)
    result = await run(worker, job)
    assert result["status"] == "recovery_required"
    assert not world["creates"]
    assert all(camera.closed for camera in world["cameras"])
    assert not worker.sessions


@async_test
async def test_source_cancelled_before_worker_dispatch_does_not_acquire_or_move(tmp_path, monkeypatch):
    worker, store, job, points, world = setup(tmp_path, monkeypatch)
    worker.schedule(job, cancelled=lambda: True)
    result = await worker.wait("camera", job["id"])
    assert result["status"] == "recovery_required"
    assert world["acquires"] == world["creates"] == world["departures"] == 0


@async_test
@pytest.mark.parametrize("approach_amount", [.12, -.12])
@pytest.mark.parametrize("native_jump", [False, True])
async def test_departure_retraces_observed_pan_approach_before_trying_opposite(approach_amount, native_jump):
    scanner = SimpleNamespace(_check=lambda: None, physical_state="stopped", last_frame={},
                              _reference_window=AsyncMock(return_value={}))
    navigator = SimpleNamespace(trace=[
        {"axis": "pan", "amount": approach_amount, "state": "observed", "response_qualified": True},
        *([{"kind": "native_reference", "state": "observed"}] if native_jump else []),
        {"axis": "pan", "amount": -approach_amount, "state": "rejected_before_transport", "response_qualified": True},
        {"axis": "tilt", "amount": .1, "state": "observed", "response_qualified": True},
    ], _pulse=AsyncMock(), locate=AsyncMock(return_value={}),
        _target_measurement=AsyncMock(return_value={"center_error_pixels": 30}))
    await PanoramaPointJobs._depart(scanner, navigator, [0, 0, 1])
    navigator._pulse.assert_awaited_once_with("pan", .24 if native_jump or approach_amount < 0 else -.24)


@async_test
async def test_departure_tries_opposite_only_after_qualified_stationary_observation():
    scanner = SimpleNamespace(_check=lambda: None, physical_state="stopped", last_frame={},
                              _reference_window=AsyncMock(return_value={}))
    navigator = SimpleNamespace(_pulse=AsyncMock(), locate=AsyncMock(return_value={}),
                                _target_measurement=AsyncMock(side_effect=[{"center_error_pixels": 1}, {"center_error_pixels": 30}]))
    result = await PanoramaPointJobs._depart(scanner, navigator, [0, 0, 1])
    assert result["center_error_pixels"] == 30
    assert [call.args for call in navigator._pulse.await_args_list] == [("pan", .24), ("pan", -.24)]


@async_test
@pytest.mark.parametrize("failure", ["once", "repeated", "renewal_control_lost", "ambiguous"])
async def test_departure_renews_expired_measurement_without_repeating_the_pulse(failure):
    from toposync_ext_cameras.panorama_navigation import _ExpiredQualifiedFrame
    scanner = SimpleNamespace(_check=lambda: None, physical_state="stopped", last_frame={},
                              _reference_window=AsyncMock(return_value={}))
    measurement = {"center_error_pixels": 30}
    first = PanoramaCaptureError("panorama_visual_localization_ambiguous") if failure == "ambiguous" else _ExpiredQualifiedFrame()
    second = _ExpiredQualifiedFrame() if failure == "repeated" else measurement
    renewed_frame = {"capture_evidence": {"sequence": 2}}
    navigator = SimpleNamespace(_pulse=AsyncMock(), locate=AsyncMock(return_value={}),
                                _target_measurement=AsyncMock(side_effect=[first, second]),
                                _renew_localization_frame=AsyncMock(return_value=renewed_frame))
    if failure == "renewal_control_lost":
        navigator._renew_localization_frame.side_effect = PanoramaCaptureError("control_lost")
    if failure == "once":
        assert await PanoramaPointJobs._depart(scanner, navigator, [0, 0, 1]) == measurement
        assert scanner.last_frame is renewed_frame
    else:
        reason = {"repeated": "panorama_frame_not_recent", "renewal_control_lost": "control_lost",
                  "ambiguous": "panorama_visual_localization_ambiguous"}[failure]
        with pytest.raises(PanoramaCaptureError, match=reason):
            await PanoramaPointJobs._depart(scanner, navigator, [0, 0, 1])
    assert navigator._pulse.await_count == 1
    assert navigator._renew_localization_frame.await_count == (0 if failure == "ambiguous" else 1)
    assert navigator._target_measurement.await_count == (2 if failure in {"once", "repeated"} else 1)


@async_test
@pytest.mark.parametrize("failure", ["stop_unconfirmed", "panorama_visual_localization_failed", "visual_navigation_budget_exhausted"])
async def test_departure_never_retries_uncertain_observation_or_exhausted_budget(failure):
    scanner = SimpleNamespace(_check=lambda: None, physical_state="stopped", last_frame={},
                              _reference_window=AsyncMock(return_value={}))
    navigator = SimpleNamespace(_pulse=AsyncMock(), locate=AsyncMock(return_value={}),
                                _target_measurement=AsyncMock(return_value={"center_error_pixels": 0}))
    if failure == "stop_unconfirmed":
        scanner.physical_state = "stop_unconfirmed"
    elif failure == "panorama_visual_localization_failed":
        navigator.locate.side_effect = PanoramaCaptureError(failure)
    else:
        navigator._pulse.side_effect = PanoramaCaptureError(failure)
    with pytest.raises(PanoramaCaptureError, match=failure):
        await PanoramaPointJobs._depart(scanner, navigator, [0, 0, 1])
    assert navigator._pulse.await_count == 1


@async_test
@pytest.mark.parametrize("compatible", [False, True])
async def test_preparation_filters_optics_before_selecting_reference(tmp_path, monkeypatch, compatible):
    from toposync_ext_cameras import panorama_point_jobs

    worker, store, job, _, _ = setup(tmp_path, monkeypatch)
    optics = dict(source="Reolink.GetZoomFocus", minimum=1000., maximum=6000., channel=0, position=6000.)
    other = dict(id="other", ray=[0, 1, 0], destination=dict(kind="preset", optical_state=dict(optics, position=4617.)))
    near = dict(id="near", ray=[0, .99, .1], destination=dict(kind="preset", optical_state=dict(optics, position=5980.)))
    references = [other, near] if compatible else [other]
    monkeypatch.setattr(store, "prepared_references", Mock(return_value=references))
    planner = Mock(return_value=(near, near["ray"], "approach"))
    monkeypatch.setattr(panorama_point_jobs, "plan_native_approach", planner)
    camera = SimpleNamespace(bind_reference_destination=AsyncMock(), navigation_optical_state=AsyncMock(return_value=optics))
    navigator = SimpleNamespace(localizer=SimpleNamespace(model_digest="a" * 64), locate=AsyncMock(return_value={}),
                                approach_reference=AsyncMock())
    await worker._approach(job, [0, 1, 0], camera, navigator)
    camera.navigation_optical_state.assert_awaited_once()
    if compatible:
        assert planner.call_args.args[3] == [near]
        navigator.approach_reference.assert_awaited_once_with(near["destination"], near["ray"], purpose="approach")
    else:
        planner.assert_not_called()
        camera.bind_reference_destination.assert_not_awaited()
        navigator.approach_reference.assert_not_awaited()


@async_test
async def test_intermediate_reference_uses_approach_without_refining_its_center(tmp_path, monkeypatch):
    import toposync_ext_cameras.panorama_navigation as module
    worker, store, job, points, world = setup(tmp_path, monkeypatch)
    result = await run(worker, job)
    assert result["status"] == "completed"
    selected = {}
    def choose(localizer, located, ray, references, *, diagnostics=None):
        selected.update(references[0])
        return references[0]
    monkeypatch.setattr(module, "select_direct_native_reference", lambda *args: None)
    monkeypatch.setattr(module, "select_native_reference", choose)
    camera = SimpleNamespace(bind_reference_destination=AsyncMock())
    navigator = SimpleNamespace(localizer=SimpleNamespace(model_digest="a" * 64), locate=AsyncMock(return_value={}),
                                approach_reference=AsyncMock())
    await worker._approach(job, [0, 1, 0], camera, navigator)
    navigator.approach_reference.assert_awaited_once_with(selected["destination"], selected["ray"], purpose="approach")


@async_test
async def test_stop_during_resume_context_read_cannot_be_cleared_before_acquire(tmp_path, monkeypatch):
    worker, store, job, points, world = setup(tmp_path, monkeypatch)
    world["lose_receipt"] = True
    result = await run(worker, job)
    entered, release = asyncio.Event(), asyncio.Event()
    async def delayed_binding(job):
        entered.set()
        await release.wait()
        return {}, {}, {}
    worker._binding = delayed_binding
    before = world["acquires"]
    resuming = asyncio.create_task(worker.resume("camera", job["id"], SimpleNamespace(expected_revision=result["revision"], point_ids=None)))
    await entered.wait()
    await worker.stop("camera", job["id"])
    release.set()
    with pytest.raises(NavigationPointError, match="point_interrupted"):
        await resuming
    assert world["acquires"] == before
    assert job["id"] not in worker.tasks


@async_test
async def test_unknown_preset_rejects_visual_optics_before_departure(tmp_path, monkeypatch):
    import toposync_ext_cameras.panorama_point_jobs as module
    worker, store, job, points, world = setup(tmp_path, monkeypatch, kind="recognize")
    original = Camera.external_preset_reference
    async def visual_reference(self, *args, **kwargs):
        destination = await original(self, *args, **kwargs)
        destination["optical_validation"] = {"mode": "visual_model", "model_sha256": "a" * 64}
        return destination
    monkeypatch.setattr(Camera, "external_preset_reference", visual_reference)
    def reject(*args, **kwargs):
        raise PanoramaCaptureError("return_optical_visual_unconfirmed")
    monkeypatch.setattr(module, "validate_reference_visual_optics", reject)
    result = await run(worker, job)
    assert result["status"] == "partial"
    assert result["items"][0]["error"] == "return_optical_visual_unconfirmed"
    assert world["departures"] == world["creates"] == 0
    assert world["original_returns"] == 1


@async_test
@pytest.mark.parametrize("optics_failure", [False, True])
async def test_owned_preset_requalifies_visual_optics_for_candidate_without_recreating(tmp_path, monkeypatch, optics_failure):
    worker, store, job, points, world = setup(tmp_path, monkeypatch)
    assert (await run(worker, job))["status"] == "completed"
    state = store.snapshot("camera")
    pending = state["jobs"][job["id"]]["items"][0]["creation"]["pending"]
    pending["optical_validation"] = {"mode": "visual_model", "model_sha256": "a" * 64}
    store._write(state)
    context = binding(artifact_id="b" * 32)
    candidate = store.create_job("camera", "main", expected_revision=store.snapshot("camera")["revision"],
        idempotency_key="recognize-candidate", kind="recognize", binding=context, point_ids=[points[0]["id"]])
    before = store.snapshot("camera")["points"][points[0]["id"]]
    worker.panorama.reference_localizer.return_value.model_digest = "b" * 64
    new_optics = {"optical_validation": {"mode": "visual_model", "model_sha256": "b" * 64}}
    async with worker._session(candidate, points[0]["id"]) as (camera, scanner, navigator):
        camera._reference_optical_fields = AsyncMock(return_value=new_optics,
            side_effect=PanoramaCaptureError("return_optical_state_unavailable") if optics_failure else None)
        camera.bind_reference_destination = AsyncMock()
        if optics_failure:
            with pytest.raises(PanoramaCaptureError, match="return_optical_state_unavailable"):
                await worker._destination(candidate, candidate["items"][0], camera, scanner, navigator)
            camera.bind_reference_destination.assert_not_called()
        else:
            destination = await worker._destination(candidate, candidate["items"][0], camera, scanner, navigator)
            assert destination["optical_validation"] == new_optics["optical_validation"]
            assert destination["owner_id"] == pending["owner_id"]
            assert destination["preset_token"] == before["resource"]["token"]
            camera.bind_reference_destination.assert_awaited_once_with(destination, visual_model_sha256="b" * 64)
        camera._reference_optical_fields.assert_awaited_once_with("b" * 64)
    after = store.snapshot("camera")
    assert after["points"][points[0]["id"]] == before
    assert after["jobs"][job["id"]]["items"][0]["creation"]["pending"] == pending
    assert world["creates"] == 1 and world["removed"] == []


@async_test
async def test_new_job_reuses_reconciled_unqualified_resource_without_losing_ownership(tmp_path, monkeypatch):
    worker, store, job, points, world = setup(tmp_path, monkeypatch)
    world["lose_receipt"] = True
    result = await run(worker, job)
    assert result["status"] == "partial"
    state = store.snapshot("camera")
    point = state["points"][points[0]["id"]]
    assert point["resource"]["present"] and point["ownership"] == "toposync"
    assert point["status"] == "unlocated" and not point["bindings"]
    recognizing = store.create_job("camera", "main", expected_revision=state["revision"], idempotency_key="recognize-created",
        kind="recognize", binding=job["binding"], point_ids=[point["id"]])
    worker.panorama.reference_localizer.return_value.target_reference = lambda ray: {"id": "covered"}
    result = await run(worker, recognizing)
    assert result["status"] == "completed", result
    point = store.snapshot("camera")["points"][point["id"]]
    assert point["ownership"] == "toposync" and point["origin"] == "toposync_created"
    assert point["destination"]["owner_id"] == "native-" + point["id"]
    assert point["destination"].get("ownership") != "external"
    assert world["creates"] == 1


@async_test
async def test_recovery_only_preserves_pending_points_without_scheduling_them(tmp_path, monkeypatch):
    from toposync_ext_cameras.panorama_points import ResumePointJob
    worker, store, job, points, world = setup(tmp_path, monkeypatch, count=3)
    world["fail_original"] = True
    interrupted = await run(worker, job)
    assert interrupted["status"] == "recovery_required"
    before = deepcopy(interrupted["items"])
    world["fail_original"] = False
    result = await worker.resume("camera", job["id"], ResumePointJob(expected_revision=interrupted["revision"], point_ids=[]))
    assert result["status"] == "interrupted"
    assert result["physical_state"] == "stopped"
    assert result["recovery"]["state"] == "returned" and result["recovery"]["cleanup_confirmed"]
    assert result["items"] == before
    assert world["creates"] == 1 and world["departures"] == 1
    assert job["id"] not in worker.tasks and not worker.sessions
    assert worker.public(result)["can_resume"] is True
    resumed = await worker.resume("camera", job["id"], ResumePointJob(expected_revision=result["revision"]))
    final = await worker.wait("camera", resumed["id"])
    assert final["status"] == "completed"
    assert world["creates"] == 3


@async_test
async def test_recovery_only_never_accepts_an_unconfirmed_final_stop(tmp_path, monkeypatch):
    from toposync_ext_cameras.panorama_points import ResumePointJob
    worker, store, job, points, world = setup(tmp_path, monkeypatch, count=2)
    world["fail_original"] = True
    interrupted = await run(worker, job)
    world.update(fail_original=False, uncertain_stop=True)
    with pytest.raises(NavigationPointError, match="point_stop_observation_required|stop_unconfirmed"):
        await worker.resume("camera", job["id"], ResumePointJob(expected_revision=interrupted["revision"], point_ids=[]))
    assert worker.get("camera", job["id"])["status"] == "recovery_required"
    assert job["id"] not in worker.tasks
    assert world["creates"] == 1


@pytest.mark.parametrize("expirations", [1, 2])
@async_test
async def test_final_confirmation_renews_only_expired_observation_without_repeating_movement(tmp_path, monkeypatch, expirations):
    from toposync_ext_cameras.panorama_navigation import _ExpiredQualifiedFrame
    worker, store, job, points, world = setup(tmp_path, monkeypatch)
    measure = Navigator._target_measurement
    attempts = 0
    renewals = []

    async def expired_measurement(self, *args):
        nonlocal attempts
        if not self.departed:
            attempts += 1
            if attempts <= expirations:
                raise _ExpiredQualifiedFrame()
        return await measure(self, *args)

    async def renew(self, error):
        assert isinstance(error, _ExpiredQualifiedFrame)
        assert self.scanner.physical_state == "stopped"
        renewals.append(world["departures"])
        return {**self.scanner.last_frame, "capture_evidence": {"sequence": 2}}

    monkeypatch.setattr(Navigator, "_target_measurement", expired_measurement)
    monkeypatch.setattr(Navigator, "_renew_localization_frame", renew, raising=False)
    result = await run(worker, job)
    assert renewals == [1]
    assert attempts == 2
    assert world["creates"] == 1 and world["departures"] == 1 and world["aims"] == 1
    assert result["status"] == ("completed" if expirations == 1 else "partial")
    assert result["items"][0]["error"] == (None if expirations == 1 else "panorama_frame_not_recent")
    assert result["physical_state"] == "stopped"
    assert result["recovery"]["cleanup_confirmed"]


@async_test
@pytest.mark.parametrize(("direction", "amount"), [("negative_pan", -.6), ("positive_pan", .6)])
async def test_recognition_validates_preset_from_requested_side(tmp_path, monkeypatch, direction, amount):
    worker, _, job, _, world = setup(tmp_path, monkeypatch, kind="recognize", validation_departure=direction)
    result = await run(worker, job)
    assert result["status"] == "completed", result
    assert world["pulses"] == [("pan", amount)]


@async_test
async def test_requested_departure_never_reverses_after_insufficient_motion():
    scanner = SimpleNamespace(_check=lambda: None, physical_state="stopped", last_frame={},
                              _reference_window=AsyncMock(return_value={}))
    navigator = SimpleNamespace(_pulse=AsyncMock(), locate=AsyncMock(return_value={}),
                                _target_measurement=AsyncMock(return_value={"center_error_pixels": 5}))
    with pytest.raises(PanoramaCaptureError) as error:
        await PanoramaPointJobs._depart(scanner, navigator, [0, 0, 1], validation_departure="negative_pan")
    assert error.value.code == "native_reference_departure_unconfirmed"
    navigator._pulse.assert_awaited_once_with("pan", -.6)
