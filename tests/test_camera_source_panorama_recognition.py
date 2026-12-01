"""Post-capture orchestration uses the common point worker, never physical cameras."""

import asyncio
from copy import deepcopy
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from fastapi import HTTPException
from fastapi.testclient import TestClient
import pytest

from test_camera_source_panorama_api import BASE, JOBS, FakeScanner, create, make_app, wait_done, wait_phase
from toposync_ext_cameras.panorama import PanoramaService
from toposync_ext_cameras.panorama_points import register_panorama_points_routes
from toposync_ext_cameras.source_panorama import SourcePanoramaService


@pytest.mark.parametrize("phase,acquisition", [
    ("preparing", "running"),
    ("recognizing_presets", "incomplete"),
    ("stopping_recognition", "incomplete"),
])
def test_preset_preparation_does_not_restart_partial_acquisition(phase, acquisition):
    job = {
        "status": "preparing", "phase": phase, "physical_state": "moving",
        "_acquisition_policy": {"version": 4},
        "_checkpoint": {"captures": [{"id": "capture-0000"}]},
        "_reconstruction_status": "ready", "_capture_return_state": "restored",
    }
    assert SourcePanoramaService._regional_outcomes(job) == {
        "acquisition": acquisition, "reconstruction": "ready", "return": "verified",
    }


class GeometricScanner(FakeScanner):
    async def reconstruct(self, captures, output, **kwargs):
        result = await super().reconstruct(captures, output, **kwargs)
        identity = [[1, 0, 0], [0, 1, 0], [0, 0, 1]]
        result["algorithm_version"] = "automatic_rotation_brown_v3"
        model = {"algorithm_version": result["algorithm_version"],
                 "status": "estimated_for_visual_panorama_only",
                 "reference_frame": "estimated_presentation_right_down_forward_SO3_then_canonical_panorama_basis",
                 "presentation": {"rotation_matrix": identity}, "captures": [{"rotation_matrix": identity}]}
        (output / "model.json").write_text(json.dumps(model))
        return result


class PointWorker:
    def __init__(self, source):
        self.source = source
        self.calls = []
        self.jobs = {}
        self.block = False
        self.empty = False
        self.failure = False
        self.stops = 0
        self.start_block = False

    def ensure_camera_available(self, camera_id):
        if any(job["status"] in {"running", "recovery_required"} for job in self.jobs.values()):
            raise HTTPException(409, "Point preparation owns this camera")

    async def start_recognition(self, camera_id, source, binding, *, idempotency_key, cancelled):
        assert (self.source.root / "artifacts" / binding["id"] / "artifact.json").is_file()
        assert self.source.processing._value == self.source.acquisition._value == 1
        assert not self.source.cameras
        self.calls.append((camera_id, deepcopy(source), deepcopy(binding), idempotency_key))
        while self.start_block and not cancelled():
            await asyncio.sleep(.01)
        if cancelled():
            raise HTTPException(409, {"code": "point_interrupted"})
        if self.failure:
            raise RuntimeError("rtsp://private:secret@camera")
        if self.empty:
            return {"job": None, "revision": 1, "reason": "no_presets"}
        job = {"id": "a" * 32, "status": "running", "phase": "locating",
               "physical_state": "moving", "counts": {"total": 2, "ready": 0},
               "idempotency_key": idempotency_key, "camera_id": camera_id}
        self.jobs[job["id"]] = job
        return {"job": self.job_public(job), "revision": 1}

    def get_job(self, camera_id, job_id):
        return deepcopy(self.jobs[job_id])

    def find_job(self, camera_id, idempotency_key):
        return next((deepcopy(job) for job in self.jobs.values() if job["idempotency_key"] == idempotency_key), None)

    def job_public(self, job):
        return {key: deepcopy(job[key]) for key in ("id", "status", "phase", "physical_state", "counts")}

    async def wait_job(self, camera_id, job_id):
        while self.block and self.jobs[job_id]["status"] == "running":
            await asyncio.sleep(.01)
        if self.jobs[job_id]["status"] == "running":
            self.jobs[job_id].update(status="completed", phase="complete", physical_state="stopped",
                                     counts={"total": 2, "ready": 2})
        return self.get_job(camera_id, job_id)

    async def stop_job(self, camera_id, job_id):
        self.stops += 1
        self.jobs[job_id].update(status="interrupted", phase="interrupted", physical_state="stopped")
        return self.get_job(camera_id, job_id)


def environment(tmp_path):
    app, scanner, source, requirements = make_app(tmp_path, GeometricScanner())
    app.state.camera_panorama = PanoramaService(app, None, None, None, None)
    points = app.state.camera_panorama_points = PointWorker(source)
    return app, scanner, source, points, requirements


def test_recognition_starts_after_publication_and_reuses_one_job_on_polling_and_retry(tmp_path):
    app, _, source, points, _ = environment(tmp_path)
    with TestClient(app) as client:
        job = wait_done(client, create(client, "recognize-once"))
        assert job["status"] == "ready"
        assert job["recognize_presets"] is True
        assert job["preset_recognition"]["status"] == "completed"
        assert job["preset_recognition"]["progress"]["counts"]["ready"] == 2
        assert "idempotency_key" not in job["preset_recognition"]
        artifact = client.get(BASE).json()["active"]
        assert points.calls[0][2]["id"] == artifact["id"] == job["artifact_id"]
        for _ in range(3):
            assert client.get(f"{JOBS}/{job['id']}").json()["job"]["preset_recognition"]["job_id"] == "a" * 32
            assert create(client, "recognize-once")["id"] == job["id"]
        assert len(points.calls) == 1
        conflict = client.post(BASE + "/jobs", json={"idempotency_key": "recognize-once", "recognize_presets": False})
        assert conflict.status_code == 409
        assert source._job(job["id"])["preset_recognition"]["artifact_revision"] == artifact["revision"]
        assert source._job(job["id"])["_capture_return_state"] == "restored"
        assert job["physical_state"] == "stopped"


@pytest.mark.parametrize("case,reason", [("defer", "user_deferred"), ("return", "capture_return_unconfirmed"),
                                          ("quality", "geometry_unqualified")])
def test_unqualified_or_deferred_stage_does_not_start_point_worker(tmp_path, case, reason):
    app, scanner, _, points, _ = environment(tmp_path)
    if case == "return":
        scanner.stop_fail = True
    if case == "quality":
        scanner.reconstruction_quality = {"status": "review", "reasons": ["weak_geometry"]}
    with TestClient(app) as client:
        response = client.post(BASE + "/jobs", json={"idempotency_key": "recognize-guard", "recognize_presets": case != "defer"})
        job = wait_done(client, response.json()["job"])
        assert job["preset_recognition"] == {"status": "deferred", "artifact_id": job["artifact_id"],
                                              "artifact_revision": 1, "reason": reason}
        assert points.calls == []
        assert job["status"] in {"ready", "partial"}


@pytest.mark.parametrize("case,status,reason", [("empty", "skipped", "no_presets"),
                                               ("failure", "failed", "preset_recognition_failed")])
def test_empty_or_failed_recognition_preserves_published_panorama(tmp_path, case, status, reason):
    app, _, source, points, _ = environment(tmp_path)
    setattr(points, case, True)
    with TestClient(app) as client:
        job = wait_done(client, create(client, "recognize-result"))
        assert job["status"] == "ready"
        assert job["preset_recognition"]["status"] == status
        assert job["preset_recognition"]["reason"] == reason
        assert client.get(BASE).json()["active"]["id"] == job["artifact_id"]
        assert (source.root / "artifacts" / job["artifact_id"] / "panorama.png").is_file()
        assert "private" not in json.dumps(job) and "secret" not in json.dumps(job)


def test_running_recognition_reports_worker_progress_and_source_stop_delegates(tmp_path):
    app, _, _, points, _ = environment(tmp_path)
    points.block = True
    with TestClient(app) as client:
        job = wait_phase(client, create(client, "recognize-stop"), "recognizing_presets")
        assert job["preset_recognition"]["progress"]["status"] == "running"
        assert job["physical_state"] == "moving"
        points.jobs["a" * 32]["counts"]["ready"] = 1
        assert client.get(f"{JOBS}/{job['id']}").json()["job"]["preset_recognition"]["progress"]["counts"]["ready"] == 1
        denied = client.post(f"{JOBS}/{job['id']}/stop", headers={"x-deny": "core:camera:control"})
        assert denied.status_code == 403 and points.stops == 0
        response = client.post(f"{JOBS}/{job['id']}/stop")
        assert response.status_code == 200
        completed = wait_done(client, job)
        assert points.stops == 1
        assert completed["status"] == "ready" and completed["physical_state"] == "stopped"
        assert completed["preset_recognition"]["status"] == "interrupted"
        assert client.get(BASE).json()["active"]["id"] == completed["artifact_id"]


def test_stop_during_inventory_prevents_worker_admission_before_job_identifier_exists(tmp_path):
    app, _, _, points, _ = environment(tmp_path)
    points.start_block = True
    with TestClient(app) as client:
        job = wait_phase(client, create(client, "recognize-cancel-start"), "recognizing_presets")
        assert "job_id" not in job["preset_recognition"]
        assert client.post(f"{JOBS}/{job['id']}/stop").status_code == 200
        result = wait_done(client, job)
        assert result["status"] == "ready"
        assert result["preset_recognition"]["status"] == "interrupted"
        assert points.jobs == {} and points.stops == 0


def test_quality_ready_without_supported_model_cannot_start_recognition(tmp_path):
    app, _, source, _ = make_app(tmp_path)
    app.state.camera_panorama = PanoramaService(app, None, None, None, None)
    points = app.state.camera_panorama_points = PointWorker(source)
    with TestClient(app) as client:
        job = wait_done(client, create(client, "recognize-geometry"))
        assert job["status"] == "ready"
        assert job["preset_recognition"]["status"] == "failed"
        assert job["preset_recognition"]["reason"] == "source_panorama_geometry_incompatible"
        assert points.calls == []


def test_admission_and_cleanup_reserve_camera_while_their_asynchronous_reads_run(tmp_path):
    app, _, source, _, _ = environment(tmp_path)
    reconcile = source._reconcile_before_capture

    async def rejected_reconcile(**kwargs):
        assert source.camera_busy("simulated", except_recognition=True)
        raise HTTPException(409, {"code": "temporary_test_failure"})

    source._reconcile_before_capture = rejected_reconcile
    with TestClient(app) as client:
        assert client.post(BASE + "/jobs", json={"idempotency_key": "recognize-admission"}).status_code == 409
        assert not source.camera_busy("simulated", except_recognition=True)
        source._reconcile_before_capture = reconcile
        job = wait_done(client, create(client, "recognize-cleanup"))
        context = source._context

        async def guarded_context(*args, **kwargs):
            assert source.camera_busy("simulated", except_recognition=True)
            return await context(*args, **kwargs)

        source._context = guarded_context
        assert client.post(f"{JOBS}/{job['id']}/cleanup").status_code == 200
        assert not source.camera_busy("simulated", except_recognition=True)


def test_shutdown_stops_shared_recognition_worker_and_preserves_panorama(tmp_path):
    app, _, source, points, _ = environment(tmp_path)
    points.block = True
    with TestClient(app) as client:
        job = wait_phase(client, create(client, "recognize-shutdown"), "recognizing_presets")
        client.portal.call(source.shutdown)
        result = wait_done(client, job)
        assert points.stops == 1
        assert result["status"] == "ready" and result["physical_state"] == "stopped"
        assert result["preset_recognition"]["status"] == "interrupted"
        assert source.tasks == {}


def test_reconstruction_only_never_repeats_physical_recognition(tmp_path):
    app, _, _, points, _ = environment(tmp_path)
    with TestClient(app) as client:
        job = wait_done(client, create(client, "recognize-rebuild"))
        response = client.post(f"{JOBS}/{job['id']}/reconstruct", headers={"x-deny": "core:camera:control"})
        assert response.status_code == 200
        rebuilt = wait_done(client, response.json()["job"])
        assert rebuilt["status"] == "ready"
        assert rebuilt["preset_recognition"]["reason"] == "processing_only"
        assert len(points.calls) == 1


def test_restart_reconciles_link_by_idempotency_without_restarting_movement(tmp_path):
    app, _, source, points, _ = environment(tmp_path)
    with TestClient(app) as client:
        done = wait_done(client, create(client, "recognize-restart"))
    saved = source._job(done["id"])
    saved.update(status="preparing", phase="recognizing_presets", _recognition_panorama_status="ready")
    saved["preset_recognition"].update(status="starting")
    saved["preset_recognition"].pop("job_id")
    source._save(saved)
    points.jobs["a" * 32].update(status="recovery_required", physical_state="unknown")
    reopened, scanner, _, _ = make_app(tmp_path, GeometricScanner())
    reopened.state.camera_panorama_points = points
    with TestClient(reopened) as client:
        job = client.get(f"{JOBS}/{done['id']}").json()["job"]
        assert job["status"] == "ready"
        assert job["preset_recognition"]["job_id"] == "a" * 32
        assert job["preset_recognition"]["status"] == "recovery_required"
        assert job["physical_state"] == "unknown"
        assert len(points.calls) == 1 and scanner.calls == 0
        blocked = client.post(BASE + "/jobs", json={"idempotency_key": "recognize-blocked"})
        assert blocked.status_code == 409 and scanner.calls == 0


def test_recovered_recognition_updates_public_state_without_rewriting_capture_history(tmp_path):
    app, _, source, points, _ = environment(tmp_path)
    with TestClient(app) as client:
        done = wait_done(client, create(client, "recognize-recovered"))
        saved = source._job(done["id"])
        saved.update(physical_state="stop_unconfirmed")
        saved["preset_recognition"]["status"] = "recovery_required"
        source._save(saved)
        points.jobs["a" * 32].update(status="recovery_required", physical_state="stop_unconfirmed")
        before = client.get(f"{JOBS}/{done['id']}").json()["job"]
        assert before["physical_state"] == "stop_unconfirmed"

        points.jobs["a" * 32].update(status="interrupted", physical_state="stopped", updated_at=time.time())
        recovered = client.get(f"{JOBS}/{done['id']}").json()["job"]
        assert recovered["preset_recognition"]["status"] == "interrupted"
        assert recovered["physical_state"] == "stopped"
        assert recovered["preset_recognition"]["progress"]["physical_state"] == "stopped"
        assert source._job(done["id"])["physical_state"] == "stop_unconfirmed"
        assert source._job(done["id"])["_capture_return_state"] == "restored"
        assert len(points.calls) == 1

        saved.update(status="returning", phase="returning", physical_state="returning")
        source._save(saved)
        returning = client.get(f"{JOBS}/{done['id']}").json()["job"]
        assert returning["physical_state"] == "returning"


def test_recognition_choice_is_strict_boolean_and_covered_by_initial_control_permission(tmp_path):
    app, scanner, _, points, _ = environment(tmp_path)
    with TestClient(app) as client:
        for value in (1, "true", None):
            response = client.post(BASE + "/jobs", json={"idempotency_key": "recognize-input", "recognize_presets": value})
            assert response.status_code == 422
        denied = client.post(BASE + "/jobs", json={"idempotency_key": "recognize-denied"},
                             headers={"x-deny": "core:camera:control"})
        assert denied.status_code == 403
        assert scanner.calls == 0 and points.calls == []


def test_source_pipeline_uses_real_inventory_store_and_public_worker_contract(tmp_path):
    app, _, source, _ = make_app(tmp_path, GeometricScanner())
    config = asyncio.run(source.store.get_config())
    config.settings.extensions["com.toposync.cameras"]["devices"][0]["sources"][0]["origin"]["profile_token"] = "profile"
    asyncio.run(source.store.save_config(config))
    app.state.camera_panorama = PanoramaService(app, None, None, None, None)
    points = register_panorama_points_routes(app, app.state.camera_panorama)
    catalog = {"queried_at": time.time(), "valid_until": time.time() + 60,
               "profiles": [{"token": "profile", "ptz": {"continuous_supported": True}}],
               "ptz_nodes": [{"node_token": "node", "profile_tokens": ["profile", "shared"],
                              "configuration_tokens": ["configuration"], "status": "consulted", "maximum_count": 8,
                              "presets": [{"token": "1", "name": "Existing", "pan": None, "tilt": None, "zoom": None}]}]}
    app.state.camera_onvif_capabilities = SimpleNamespace(inspect=AsyncMock(return_value=catalog))
    points.worker.schedule = Mock()

    async def observed_failure(camera_id, job_id):
        job = points.get_job(camera_id, job_id)
        for item in job["items"]:
            job = points.store.update_item(camera_id, job_id, item["point_id"], expected_revision=job["revision"],
                                          status="failed", phase="unlocated", error="visual_localization_unavailable")
        return points.store.update_job(camera_id, job_id, expected_revision=job["revision"],
                                       status="partial", phase="complete", physical_state="stopped")

    points.wait_job = observed_failure
    with TestClient(app) as client:
        result = wait_done(client, create(client, "recognize-real-contract"))
        assert result["status"] == "ready"
        assert result["preset_recognition"]["status"] == "partial"
        assert result["preset_recognition"]["progress"]["items"][0]["error"] == "visual_localization_unavailable"
        state = points.store.snapshot("simulated")
        assert len(state["points"]) == len(state["jobs"]) == 1
        job = next(iter(state["jobs"].values()))
        assert job["binding"]["artifact_id"] == result["artifact_id"]
        assert job["id"] == result["preset_recognition"]["job_id"]
        assert next(iter(state["points"].values()))["ownership"] == "external"
        assert points.worker.schedule.call_count == 1
        assert callable(points.worker.schedule.call_args.kwargs["cancelled"])
        assert app.state.camera_onvif_capabilities.inspect.await_count == 1
