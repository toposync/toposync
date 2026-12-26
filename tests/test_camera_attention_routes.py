"""Supervised PTZ round trips through the HTTP API with synthetic views and motion."""

import asyncio
import shutil
import time
from copy import deepcopy
from io import BytesIO
from itertools import count
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import numpy as np
import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from PIL import Image

from test_camera_panorama_attention import bound_job, qualify
from test_camera_panorama_mapping import _ground_ray, _lens, _points
from toposync_ext_cameras.panorama import register_panorama_routes
from toposync_ext_cameras.panorama_capture import PanoramaCaptureError
from toposync_ext_cameras.panorama_navigation import VisualNavigator
from toposync_ext_cameras.panorama_scan import _Scan
from toposync_ext_cameras.processing.panorama_mapping import (
    _camera_basis,
    estimate_panorama_mapping,
    ray_to_pan_tilt,
)

pytestmark = pytest.mark.anyio
JOB_ID = "a" * 32
BASE = f"/api/cameras/cameras/camera/panorama/{JOB_ID}/attention-routes"
TRIALS = BASE + "/trials"
RECOVERY = BASE.removesuffix("attention-routes") + "return-framing"
HOME = {"id": "b" * 32, "revision": 4}
SECTOR = {"id": "c" * 32, "revision": 5}


def trial(**changes):
    return {
        "revision": 2,
        "home": HOME,
        "sector": SECTOR,
        "region": [{"x": 2, "z": 2}, {"x": 4, "z": 2}, {"x": 3, "z": 4}],
        "idempotency_key": str(uuid4()),
        "manual_check_confirmed": True,
        **changes,
    }


def reference(point, name, z):
    ray = _ground_ray(3, z)
    rotation = _camera_basis(0, 0).T @ _camera_basis(*ray_to_pan_tilt(ray))
    return {
        **point, "name": name, "camera_id": "camera", "source_id": "wide",
        "ray": ray, "rotation_matrix": rotation.tolist(),
        "destination": {
            "kind": "preset", "role": "reference", "ownership": "external", "preserve_zoom": True,
            "preset_token": "private-" + name, "preset_name": name, "preset_position": {},
        },
    }


@pytest.fixture
def rig(tmp_path, monkeypatch):
    """Keep the real navigator, geometry, job files, command budget and ownership checks."""
    home, sector = reference(HOME, "guard", 0), reference(SECTOR, "door", 3)
    references = [home, sector]
    sequence = count(1)
    camera = SimpleNamespace(
        discover=AsyncMock(return_value={"source_identity": {"camera_id": "camera", "source_id": "wide"}}),
        acquire=AsyncMock(), close=AsyncMock(), position=AsyncMock(return_value={}),
        bind_reference_destination=AsyncMock(), verify_bound_preset=AsyncMock(),
        stop=AsyncMock(return_value={"accepted": True}), stop_receipt_is_current=AsyncMock(return_value=True),
        verify_return_optical_state=AsyncMock(),
        view=home, references=references, commands=[],
        capture_service=object(), dependencies=object(), sources=[{"id": "wide"}],
    )

    async def recall(destination):
        camera.commands.append(destination["preset_token"])
        camera.view = next(point for point in references if point["destination"] == destination)
        return {"accepted": True}

    camera.return_to = AsyncMock(side_effect=recall)

    async def frame(scanner):
        return {
            "image": np.full((81, 101, 3), 30 if camera.view is home else 190, np.uint8),
            "received_monotonic": time.monotonic(),
            "capture_evidence": {"capture_instance": "reader", "generation": 1, "sequence": next(sequence)},
        }

    async def move(scanner, command, **options):
        await command()
        return {"frame": await frame(scanner), "stable": True}

    async def stopped(scanner, **options):
        scanner.physical_state = "stopped"
        scanner.last_frame = await frame(scanner)

    monkeypatch.setattr(_Scan, "_reference_window", frame)
    monkeypatch.setattr(_Scan, "refresh_stopped_frame", frame)
    monkeypatch.setattr(_Scan, "_move", move)
    monkeypatch.setattr(_Scan, "_confirm_stop", stopped)

    async def forbidden(*args, **kwargs):
        pytest.fail("Strict trips must not probe, refine, create a temporary preset or restore twice")

    for cls, name in ((_Scan, "_restore"), (_Scan, "_save_original_destination"),
                      (VisualNavigator, "aim"), (VisualNavigator, "_pulse")):
        monkeypatch.setattr(cls, name, forbidden)

    def locate(image, capture_evidence):
        return {"status": "localized", "rotation_matrix": camera.view["rotation_matrix"],
                "capture_evidence": capture_evidence, "analysis_width": 960,
                "validation_matches": 20, "validation_p95_pixels": 1.0, "inlier_fraction": .95}

    localizer = SimpleNamespace(
        lens=_lens(), model_digest="geometry", locate=locate, measure_target=lambda *_: None,
        compare_reference=Mock(return_value={"verified": True, "overlap": .99, "displacement": 1}),
    )
    camera.localizer = localizer

    def authorize(request, *, action, **scope):
        if request.headers.get("x-deny") == action or scope.get("resource_selector", "camera") != "camera":
            raise HTTPException(403, "Forbidden")

    def attach(service):
        """Install the same virtual devices on a standalone or fully authenticated host."""
        if not service.jobs:
            job = bound_job()
            job.update(id=JOB_ID, state="ready", solution=estimate_panorama_mapping(_points()),
                       points=_points(), checks=[])
            job["source_panorama"]["source_identity"] = "identity"
            service.jobs[JOB_ID] = job
            service._save(job)
        camera.service = service
        camera.job = service.jobs[JOB_ID]
        service.get_active = AsyncMock(return_value={"job": camera.job, "applies": True})
        service._current = AsyncMock()
        service.camera_factory = Mock(return_value=camera)
        service.reference_localizer = AsyncMock(return_value=localizer)
        service.native_references = Mock(side_effect=lambda *a, **kw: deepcopy(references))

    def connect():
        app = FastAPI()
        settings = SimpleNamespace(extensions={"com.toposync.cameras": {"devices": [
            {"id": "camera", "sources": camera.sources},
            {"id": "other", "sources": [{"id": "foreign", "role": "zoom"}]},
        ]}})
        app.state.config_store = SimpleNamespace(paths=SimpleNamespace(data_dir=tmp_path),
                                                 get_settings=AsyncMock(return_value=settings))
        app.state.camera_source_panorama = SimpleNamespace(
            _context=AsyncMock(return_value=({}, {}, {"id": "wide", "enabled": True})))
        service = register_panorama_routes(
            app, services=Mock(), authorize=authorize, read_settings=None, capture_snapshot=None)
        attach(service)
        return AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver")

    camera.attach = attach
    camera.connect = connect
    return camera


@pytest.fixture
def zoom(rig, monkeypatch):
    """Use the real settings filter, route, optics fences and image writer with simulated zoom frames."""
    from toposync_ext_cameras import panorama_routes

    source = {"id": "telephoto", "role": "zoom", "name": "Zoom",
              "video": {"width": 96, "height": 72, "fps": 8},
              "origin": {"profile_token": "private-optical", "rtsp_url": "rtsp://private-origin"}}
    rig.sources.extend([source, {"id": "disabled", "role": "zoom", "enabled": False}, {"id": "secondary"}])
    observer = SimpleNamespace(open=AsyncMock(), close=AsyncMock(), begin_outbound=Mock(), source=source)
    factory = Mock(return_value=observer)
    observer.factory = factory
    monkeypatch.setattr(panorama_routes, "ZoomObserver", factory)

    def photo(stage, *, stopped_at):
        assert stopped_at <= time.monotonic()
        assert len(rig.commands) % 2 == (stage == "arrival")
        image = np.full((72, 96, 3), 208 if stage == "arrival" else 76, np.uint8)
        candidate = stage == "arrival" and "arrival" in (factory.call_args.kwargs["references"] or {})
        return SimpleNamespace(
            details={"source_id": source["id"], "status": "captured", "reason": "",
                     "elapsed_seconds": .2, "candidate_confirmed": candidate},
            frame={"image": image}, candidate={"image": image - 20} if candidate else None)

    observer.photo = AsyncMock(side_effect=photo)
    return observer


async def test_verified_trip_uses_only_the_named_points_and_does_not_qualify_the_map(rig):
    async with rig.connect() as client:
        catalog = await client.get(BASE)
        assert {point["id"] for point in catalog.json()["points"]} == {HOME["id"], SECTOR["id"]}
        assert "private-" not in catalog.text
        rig.service.camera_factory.assert_not_called()
        response = await client.post(TRIALS, json=trial())
        assert response.status_code == 200, response.text
        assert "private-" not in response.text
        route = response.json()
        assert route["consecutive_passes"] == 1 and route["required_passes"] == 10
        result = route["trials"][-1]
        assert result["status"] == "passed", result
        assert [(s["stage"], s["commands"]) for s in result["stages"]] == [
            ("home", 0), ("arrival", 1), ("return", 2)]
        for stage, intensity in zip(result["stages"], (30, 190, 30), strict=True):
            assert 0 <= stage["center_error_pixels"] <= 12
            assert stage["elapsed_seconds"] >= 0
            image = await client.get(stage["image_url"])
            assert image.headers["content-type"] == "image/jpeg"
            with Image.open(BytesIO(image.content)) as frame:
                assert frame.getpixel((50, 40)) == (intensity,) * 3
            denied = await client.get(stage["image_url"], headers={"x-deny": "core:camera:read"})
            assert denied.status_code == 403
        assert rig.commands == ["private-door", "private-guard"]
        assert rig.job["stop_confirmed"] and not rig.job["navigation"]["can_return"]
        assert not rig.service._attention_qualified(rig.job)
        rig.close.assert_awaited_once()


async def test_lost_reply_cannot_repeat_motion_even_after_restart(rig):
    body = trial()
    async with rig.connect() as client:
        first = await client.post(TRIALS, json=body)
        assert first.status_code == 200, first.text
    async with rig.connect() as restarted:
        stored = await restarted.get(f"{TRIALS}/{body['idempotency_key']}")
        assert stored.json() == first.json()
        assert (await restarted.get(f"{TRIALS}/{uuid4()}")).status_code == 404
        replay = await restarted.post(TRIALS, json=body)
        assert replay.json() == first.json()
        changed = deepcopy(body)
        changed["region"][0]["x"] = 2.25
        assert (await restarted.post(TRIALS, json=changed)).status_code == 409
        rig.service.camera_factory.assert_not_called()
        assert rig.commands == ["private-door", "private-guard"]


@pytest.mark.parametrize("changes", [
    {"revision": True}, {"home": {**HOME, "revision": "4"}}, {"manual_check_confirmed": 1},
    {"region": [{"x": "2", "z": 2}, {"x": 4, "z": 2}, {"x": 3, "z": 4}]},
    {"manual_check_confirmed": False}, {"home": SECTOR}, {"sector": {**SECTOR, "preset_token": "external"}},
    {"region": [{"x": 1, "z": 0}, {"x": 2, "z": 0}, {"x": 3, "z": 0}]},
    {"region": [{"x": 1, "z": 1}, {"x": 4, "z": 4}, {"x": 2, "z": 4}, {"x": 3, "z": 1}]},
    {"region": [{"x": 2, "z": 2}, {"x": 4, "z": 4}, {"x": 10, "z": 4}]},
    {"region": [{"x": -3, "z": -2}, {"x": -4, "z": -2}, {"x": -3, "z": -4}]},
])
async def test_invalid_trial_never_opens_control(rig, changes):
    async with rig.connect() as client:
        response = await client.post(TRIALS, json=trial(**changes))
        assert response.status_code == 422, response.text
        rig.service.camera_factory.assert_not_called()


@pytest.mark.parametrize("action", ["core:camera:control", "core:compositions:write"])
async def test_unauthorized_operator_cannot_read_prepared_points_or_move(rig, action):
    async with rig.connect() as client:
        client.headers["x-deny"] = action
        assert (await client.get(BASE)).status_code == 403
        assert (await client.get(f"{TRIALS}/{uuid4()}")).status_code == 403
        assert (await client.post(TRIALS, json=trial())).status_code == 403
        rig.service.camera_factory.assert_not_called()


@pytest.mark.parametrize("failure", ["inactive", "pending", "replaced", "wrong_camera", "same_preset"])
async def test_preflight_preserves_existing_recovery_and_fences_points(rig, failure):
    async with rig.connect() as client:
        path = TRIALS
        if failure == "inactive":
            rig.service.get_active.return_value = {"job": None}
        elif failure == "pending":
            rig.job["_navigation_checkpoint"] = {"visual_original_ray": [1, 0, 0]}
        elif failure == "replaced":
            rig.references[1]["revision"] += 1
        elif failure == "same_preset":
            rig.references[1]["destination"]["preset_token"] = "private-guard"
        else:
            path = TRIALS.replace("/camera/", "/other/")
        before = deepcopy(rig.job)
        response = await client.post(path, json=trial())
        assert response.status_code == (403 if failure == "wrong_camera" else 409), response.text
        assert rig.job == before
        rig.service.camera_factory.assert_not_called()


@pytest.mark.parametrize(("failure", "movements"), [
    ("wrong_start", []),
    ("missing_guard", []),
    ("changed_during_binding", []),
    ("uncertain_delivery", ["private-door"]),
    ("return_mismatch", ["private-door", "private-guard"]),
])
async def test_failed_trip_never_seeks_another_destination_or_overwrites_general_qualification(
    rig, failure, movements,
):
    async with rig.connect() as client:
        qualify(rig.job)
        if failure == "wrong_start":
            rig.view = rig.references[1]
        elif failure == "missing_guard":
            def verify_guard(saved):
                if saved["preset_token"] == "private-guard":
                    raise PanoramaCaptureError("return_preset_changed")

            rig.verify_bound_preset.side_effect = verify_guard
        elif failure == "changed_during_binding":
            rig.bind_reference_destination.side_effect = lambda *a, **kw: rig.references.pop()
        elif failure == "uncertain_delivery":
            def uncertain(destination):
                rig.commands.append(destination["preset_token"])
                raise PanoramaCaptureError("return_command_uncertain")

            rig.return_to.side_effect = uncertain
        else:
            rig.localizer.compare_reference.return_value["displacement"] = 13
        response = await client.post(TRIALS, json=trial())
        assert response.status_code == 200, response.text
        route = response.json()
        assert route["status"] == "failed" and route["consecutive_passes"] == 0
        assert route["trials"][-1]["reason"]
        if failure == "missing_guard":
            assert route["trials"][-1]["reason"] == "return_preset_changed"
        assert rig.commands == movements
        assert rig.service._attention_qualified(rig.job)
        rig.close.assert_awaited_once()
        if failure in {"uncertain_delivery", "return_mismatch"}:
            assert (await client.get(BASE)).json()["recovery_required"]
            assert (await client.post(TRIALS, json=trial())).status_code == 409
            assert rig.commands == movements


@pytest.mark.parametrize("reason", ["visual_route_off_center", "capture_write_failed", "route_too_slow"])
async def test_failed_photo_preserves_reason_and_a_verified_return(rig, monkeypatch, reason):
    from toposync_ext_cameras import panorama_routes

    async with rig.connect() as client:
        if reason == "visual_route_off_center":
            rig.localizer.measure_target = lambda *_: (
                {"center_error_pixels": 13} if rig.view is rig.references[1] else None)
        elif reason == "capture_write_failed":
            write = rig.service._image_write

            def reject_sector(*args):
                if rig.view is rig.references[1]:
                    raise OSError("Synthetic write error")
                write(*args)

            rig.service._image_write = reject_sector
        else:
            # Charge the first recall nine seconds without aging any optical observations.
            def clock():
                return time.monotonic() + (9 if rig.commands else 0)

            monkeypatch.setattr(panorama_routes, "time", SimpleNamespace(monotonic=clock))
        response = await client.post(TRIALS, json=trial())
        route = response.json()
        result = route["trials"][-1]
        assert route["status"] == "failed" and result["reason"] == reason, result
        assert result["stages"][-1]["stage"] == "return"
        assert result["stages"][-1]["commands"] == 2
        assert not (await client.get(BASE)).json()["recovery_required"]
        assert rig.commands == ["private-door", "private-guard"]


@pytest.mark.parametrize("failure", ["different_view", "same_frame", "control_lost"])
async def test_final_stop_cannot_certify_an_unverified_frame(rig, monkeypatch, failure):
    confirm = _Scan._confirm_stop

    async def changed_on_stop(scanner, **options):
        if len(rig.commands) == 2:
            if failure == "different_view":
                rig.view = rig.references[1]
            elif failure == "control_lost":
                rig.stop_receipt_is_current.return_value = False
            else:
                return
        await confirm(scanner, **options)

    monkeypatch.setattr(_Scan, "_confirm_stop", changed_on_stop)
    async with rig.connect() as client:
        response = await client.post(TRIALS, json=trial())
        assert response.json()["status"] == "failed", response.text
        assert (await client.get(BASE)).json()["recovery_required"]
        assert rig.commands == ["private-door", "private-guard"]


async def test_same_pose_with_new_frames_cannot_qualify_overlapping_views(rig):
    # The endpoints are distinct, but a stationary camera halfway
    # between them measures both centres within the 12-pixel arrival tolerance.
    rig.references[1] = reference(SECTOR, "door", .13)
    rig.view = reference(HOME, "stationary", .065)

    def held(destination):
        rig.commands.append(destination["preset_token"])
        return {"accepted": True}

    rig.return_to.side_effect = held
    async with rig.connect() as client:
        response = await client.post(TRIALS, json=trial(region=[
            {"x": 2.9, "z": .1}, {"x": 3.1, "z": .1}, {"x": 3, "z": .16}]))
        assert response.json()["status"] == "failed"
        assert response.json()["trials"][-1]["reason"] == "route_views_overlap"
        assert not rig.commands


async def test_restart_during_transport_never_replays_the_first_command(rig, tmp_path):
    body = trial()
    restart = tmp_path / "restart"
    async with rig.connect() as client:
        root = rig.service.root

        def interrupt(destination):
            rig.commands.append(destination["preset_token"])
            # Snapshot what another process could read before the pending call returns.
            shutil.copytree(root, restart)
            raise PanoramaCaptureError("return_command_uncertain")

        rig.return_to.side_effect = interrupt
        await client.post(TRIALS, json=body)
    root.rename(tmp_path / "drained")
    restart.rename(root)
    async with rig.connect() as restarted:
        catalog = (await restarted.get(BASE)).json()
        assert not catalog["running"] and catalog["recovery_required"]
        assert rig.job["navigation"]["phase"] == "interrupted"
        assert rig.job["navigation"]["can_return"] is True
        assert Path(rig.job["_navigation_checkpoint"]["initial_path"]).is_file()
        assert rig.job["stop_confirmed"] is False
        recovered = catalog["routes"][0]
        assert recovered["status"] == "interrupted"
        assert recovered["trials"][-1]["reason"] == "process_interrupted"
        assert (await restarted.post(TRIALS, json=body)).json() == recovered
        assert (await restarted.post(TRIALS, json=trial())).status_code == 409
        rig.service.camera_factory.assert_not_called()
        assert rig.commands == ["private-door"]


@pytest.mark.parametrize("uncertain", ["arrival", "return"])
async def test_supervised_recovery_only_reconciles_or_visits_the_pinned_guard_once(rig, uncertain):
    async with rig.connect() as client:
        recall = rig.return_to.side_effect

        async def lose_reply(destination):
            result = await recall(destination)
            if len(rig.commands) == (1 if uncertain == "arrival" else 2):
                raise PanoramaCaptureError("return_command_uncertain")
            return result

        rig.return_to.side_effect = lose_reply
        rig.service._public = AsyncMock(side_effect=lambda job: {"navigation": job["navigation"]})
        body = trial()
        original = (await client.post(TRIALS, json=body)).json()
        assert original["status"] == "failed"
        rig.return_to.side_effect = recall
        revision = {"revision": 2}
        if uncertain == "arrival":
            assert (await client.post(RECOVERY + "?verify_only=true", json=revision)).status_code == 409
            assert rig.commands == ["private-door"]
            result = await client.post(RECOVERY, json=revision)
        else:
            assert rig.job["navigation"]["verify_only"] is True
            assert (await client.post(RECOVERY, json=revision)).status_code == 409
            result = await client.post(RECOVERY + "?verify_only=true", json=revision)
        assert result.status_code == 200, result.text
        assert result.json()["navigation"]["physical_state"] == "restored"
        assert not (await client.get(BASE)).json()["recovery_required"]
        assert (await client.post(TRIALS, json=body)).json() == original
        assert (await client.post(RECOVERY, json=revision)).status_code == 409
        assert rig.commands == ["private-door", "private-guard"]


async def test_stop_arriving_before_trial_tombstones_only_that_request(rig):
    async with rig.connect() as client:
        body = trial()
        stop = await client.post(f"{TRIALS}/{body['idempotency_key']}/stop", json={"revision": 2})
        assert stop.json()["ok"]
        assert (await client.post(TRIALS, json=body)).status_code == 409
        rig.service.camera_factory.assert_not_called()
        assert (await client.post(TRIALS, json=trial())).status_code == 200
        assert rig.commands == ["private-door", "private-guard"]


async def test_concurrent_requests_cannot_queue_another_trip_during_preflight(rig):
    async with rig.connect() as client:
        entered, release = asyncio.Event(), asyncio.Event()

        async def block_preflight(**kwargs):
            entered.set()
            await release.wait()
            return {"job": rig.job, "applies": True}

        rig.service.get_active.side_effect = block_preflight
        first = asyncio.create_task(client.post(TRIALS, json=trial()))
        await asyncio.wait_for(entered.wait(), 2)
        second = asyncio.create_task(client.post(TRIALS, json=trial()))
        await asyncio.sleep(0)
        release.set()
        responses = await asyncio.gather(first, second)
        assert [response.status_code for response in responses] == [200, 409]
        assert rig.commands == ["private-door", "private-guard"]


@pytest.mark.parametrize(("phase", "expected"), [
    ("before_dispatch", []), ("outbound", ["private-door"]), ("final_stop", ["private-door", "private-guard"]),
])
async def test_inflight_trial_blocks_competitors_and_allows_stop_without_replaying(
    rig, monkeypatch, phase, expected,
):
    async with rig.connect() as client:
        entered, release, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()
        operation = _Scan._confirm_stop if phase == "final_stop" else rig.return_to.side_effect

        async def blocked(*args, **kwargs):
            if phase == "outbound":
                await operation(*args, **kwargs)
            entered.set()
            await release.wait()
            if phase == "before_dispatch":
                rig.dispatch_guard()
            if phase != "outbound":
                await operation(*args, **kwargs)

        async def stop_requested():
            if entered.is_set():
                cancelled.set()
            return {"accepted": True}

        rig.stop.side_effect = stop_requested
        if phase != "final_stop":
            rig.return_to.side_effect = blocked
        else:
            monkeypatch.setattr(_Scan, "_confirm_stop", blocked)
        body = trial()
        pending = asyncio.create_task(client.post(TRIALS, json=body))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            assert (await asyncio.wait_for(client.get(BASE), 2)).json()["running"]
            state = (await client.get(f"{TRIALS}/{body['idempotency_key']}")).json()
            assert state == (await client.post(TRIALS, json=body)).json()
            assert state["status"] == "running"
            other = await asyncio.wait_for(client.post(TRIALS, json=trial()), 2)
            assert other.status_code == 409
            stop = asyncio.create_task(client.post(
                f"{TRIALS}/{body['idempotency_key']}/stop", json={"revision": 2}))
            await asyncio.wait_for(cancelled.wait(), 2)
        finally:
            release.set()
        assert (await stop).json()["ok"]
        result = await pending
        assert result.json()["status"] == "interrupted", result.json()["trials"][-1]
        assert result.json()["trials"][-1]["reason"] == "capture_cancelled"
        assert (await client.post(TRIALS, json=body)).json() == result.json()
        assert rig.commands == expected
        assert rig.job["stop_confirmed"]
        assert (await client.get(BASE)).json()["recovery_required"]


async def test_change_in_optics_or_failed_trip_breaks_the_consecutive_series(rig):
    async with rig.connect() as client:
        for expected in (1, 2):
            response = await client.post(TRIALS, json=trial())
            assert response.json()["consecutive_passes"] == expected
        rig.discover.return_value["source_identity"]["zoom"] = 0.1
        assert (await client.post(TRIALS, json=trial())).json()["consecutive_passes"] == 1
        rig.view = rig.references[1]
        assert (await client.post(TRIALS, json=trial())).json()["consecutive_passes"] == 0
        rig.view = rig.references[0]
        assert (await client.post(TRIALS, json=trial())).json()["consecutive_passes"] == 1
        assert rig.commands == ["private-door", "private-guard"] * 4


async def test_ten_consecutive_trips_still_require_operator_confirmation_on_current_points(rig):
    async with rig.connect() as client:
        for number in range(1, 11):
            response = await client.post(TRIALS, json=trial())
            assert response.status_code == 200, response.text
            route = response.json()
            assert route["consecutive_passes"] == number
            approve = f"{BASE}/{route['id']}/approve"
            confirmation = {"revision": route["revision"], "coverage_confirmed": True}
            if number == 9:
                assert (await client.post(approve, json=confirmation)).status_code == 409
        assert route["status"] == "passed"
        assert (await client.post(approve, json={**confirmation, "coverage_confirmed": 1})).status_code == 422
        assert (await client.post(approve, json={**confirmation, "coverage_confirmed": False})).status_code == 422
        confirmed = await client.post(approve, json=confirmation)
        assert confirmed.json()["status"] == "approved"
        assert not rig.service._attention_qualified(rig.job)
        rig.references[1]["revision"] += 1
        changed = (await client.get(BASE)).json()
        assert changed["routes"][0]["status"] == "stale"
        assert rig.commands == ["private-door", "private-guard"] * 10


async def test_zoom_catalog_is_local_and_never_opens_a_reader_or_exposes_private_bindings(rig, zoom):
    async with rig.connect() as client:
        catalog = await client.get(BASE)
        assert catalog.json()["zoom_sources"] == [{"id": "telephoto", "name": "Zoom"}]
        assert "private-" not in catalog.text and "_identity" not in catalog.text
        for source in ("foreign", "wide", "secondary", "disabled", "rtsp://other"):
            assert (await client.post(TRIALS, json=trial(zoom_source_id=source))).status_code == 409
        for action in ("core:camera:read", "core:camera:control", "core:compositions:write"):
            headers = {"x-deny": action}
            denied = await client.post(TRIALS, json=trial(zoom_source_id="telephoto"), headers=headers)
            assert denied.status_code == 403
        zoom.factory.assert_not_called()
        rig.service.camera_factory.assert_not_called()


async def test_zoom_trip_pairs_three_protected_photos_without_affecting_wide_route_or_old_receipts(rig, zoom):
    from toposync_ext_cameras.panorama import _digest
    from toposync_ext_cameras.panorama_routes import RouteTrial

    plain = trial()
    body = trial(zoom_source_id="telephoto")
    async with rig.connect() as client:
        wide = (await client.post(TRIALS, json=plain)).json()
        old_payload = RouteTrial(**plain).model_dump(exclude={"zoom_reference", "zoom_source_id"})
        assert rig.job["_attention_routes"][wide["id"]]["_input"] == _digest(old_payload)
        assert "zoom_source_id" not in wide and "zoom" not in wide["trials"][0]["stages"][0]
        zoom.factory.assert_not_called()
        initial = await client.post(TRIALS, json=body)
        route = initial.json()
        assert "private-" not in initial.text and "_zoom" not in initial.text
        assert route["id"] != wide["id"] and route["consecutive_passes"] == 1
        assert route["trials"][0]["mechanical_passed"] is True
        assert "sector_bounds" in route["trials"][0]["stages"][1]
        for stage, intensity in zip(route["trials"][0]["stages"], (76, 208, 76), strict=True):
            photo = stage["zoom"]
            assert photo["source_id"] == "telephoto" and photo["status"] == "captured"
            assert photo["person_visible"] is None and "candidate_image_url" not in photo
            assert photo["image_url"] != stage["image_url"]
            saved = await client.get(photo["image_url"])
            with Image.open(BytesIO(saved.content)) as image:
                assert image.getpixel((1, 1)) == (intensity,) * 3
            for permission in ("core:camera:read", "core:compositions:read"):
                assert (await client.get(photo["image_url"], headers={"x-deny": permission})).status_code == 403
        assert (await client.post(TRIALS, json={**plain, "zoom_source_id": "telephoto"})).status_code == 409
        assert (await client.post(TRIALS, json={**body, "zoom_source_id": None})).status_code == 409
    async with rig.connect() as restarted:
        assert (await restarted.post(TRIALS, json=body)).json() == route
        assert (await restarted.post(TRIALS, json=plain)).json() == wide
        assert rig.commands == ["private-door", "private-guard"] * 2
        zoom.open.assert_awaited_once()
        zoom.close.assert_awaited_once()
        zoom.begin_outbound.assert_called_once()
        assert zoom.factory.call_args.args == (rig.capture_service, rig.dependencies)
        assert zoom.factory.call_args.kwargs["width"] == 96
        assert zoom.factory.call_args.kwargs["references"] is None


@pytest.mark.parametrize("failure", ["open", "home", "arrival", "return", "save", "reader", "changed"])
async def test_zoom_failure_never_duplicates_or_prevents_a_safe_return(rig, zoom, failure):
    async with rig.connect() as client:
        photo = zoom.photo.side_effect
        write = rig.service.save_check_image

        async def save(job, frame, **options):
            if failure == "save" and len(rig.commands) == 1 and frame["image"].shape[1] == 96:
                raise OSError("private-write-path")
            return await write(job, frame, **options)

        def capture(stage, **kwargs):
            if stage == "arrival":
                if failure == "changed":
                    zoom.source["origin"]["profile_token"] = "private-new-profile"
                if failure == "reader":
                    raise RuntimeError("private-stream")
            if failure == stage:
                return SimpleNamespace(frame=None, candidate=None, details={
                    "source_id": "telephoto", "status": "failed", "reason": "zoom_capture_failed"})
            return photo(stage, **kwargs)

        zoom.photo.side_effect = capture
        rig.service.save_check_image = save
        if failure == "open":
            zoom.open.side_effect = PanoramaCaptureError("zoom_source_unavailable")
        result = await client.post(TRIALS, json=trial(zoom_source_id="telephoto"))
        assert "private-" not in result.text
        route = result.json()
        assert route["status"] == "failed" and route["consecutive_passes"] == 0, result.text
        moved = failure not in {"open", "home"}
        assert rig.commands == (["private-door", "private-guard"] if moved else [])
        attempt = route["trials"][-1]
        assert attempt["reason"].startswith("zoom_") and attempt["mechanical_passed"] is moved
        assert not (await client.get(BASE)).json()["recovery_required"]
        assert attempt["stages"][-1]["stage"] == ("return" if moved else "home")
        zoom.close.assert_awaited_once()


async def test_unreviewed_zoom_streak_keeps_first_guard_without_enabling_early_photos(rig, zoom):
    async with rig.connect() as client:
        async def attempt():
            response = await client.post(TRIALS, json=trial(zoom_source_id="telephoto"))
            return response.json()

        first = await attempt()
        assert zoom.factory.call_args.kwargs["references"] is None
        second = await attempt()
        assert second["consecutive_passes"] == 2 and "zoom_reference" not in second
        assert set(zoom.factory.call_args.kwargs["references"]) == {"home"}
        assert not second["trials"][-1]["stages"][1]["zoom"]["candidate_confirmed"]
        # Losing the first guard cannot silently promote the second departure.
        home = first["trials"][0]["stages"][0]["zoom"]["image_url"]
        (rig.service.root / JOB_ID / home.rsplit("/", 1)[-1]).unlink()
        failed = await attempt()
        assert failed["consecutive_passes"] == 0
        assert failed["trials"][-1]["reason"] == "zoom_reference_unavailable"
        assert len(rig.commands) == 4
        assert (await attempt())["consecutive_passes"] == 1
        assert zoom.factory.call_args.kwargs["references"] is None


async def test_zoom_reference_requires_review_survives_history_rotation_and_approval_checks_all_photos(rig, zoom):
    async with rig.connect() as client:
        first = (await client.post(TRIALS, json=trial(zoom_source_id="telephoto"))).json()
        review = {"revision": first["revision"], "trial_id": first["trials"][0]["id"]}
        for invalid in ({**review, "revision": 5}, {**review, "trial_id": str(uuid4())}):
            denied = await client.post(TRIALS, json=trial(zoom_source_id="telephoto", zoom_reference=invalid))
            assert denied.status_code == 409
        zoom.open.assert_awaited_once()
        for number in range(2, 13):
            params = {"zoom_reference": review} if number == 2 else {}
            route = (await client.post(TRIALS, json=trial(zoom_source_id="telephoto", **params))).json()
            assert route["consecutive_passes"] == number, route
            assert route["zoom_reference"] == review
            assert set(zoom.factory.call_args.kwargs["references"]) == {"home", "arrival"}
            sector = route["trials"][-1]["stages"][1]["zoom"]
            assert sector["image_url"] != sector["candidate_image_url"]
            assert (await client.get(sector["candidate_image_url"])).status_code == 200
        assert len(route["trials"]) == 10 and review["trial_id"] not in {item["id"] for item in route["trials"]}
        for original in first["trials"][0]["stages"]:
            photo = await client.get(original["zoom"]["image_url"])
            assert photo.status_code == (404 if original["stage"] == "return" else 200)
            assert (await client.get(original["image_url"])).status_code == 200
        path = f"{BASE}/{route['id']}/approve"
        approval = {"revision": route["revision"], "coverage_confirmed": True}
        assert (await client.post(path, json=approval)).status_code == 409
        assert (await client.post(path, json={**approval, "zoom_gain_confirmed": 1})).status_code == 422
        approval["zoom_gain_confirmed"] = True
        current = rig.job["_attention_routes"][route["id"]]["trials"][0]["stages"][1]
        saved = current.pop("zoom")
        assert (await client.post(path, json=approval)).status_code == 409
        current["zoom"] = saved
        assert (await client.post(path, json=approval)).json()["status"] == "approved"
        assert not rig.service._attention_qualified(rig.job)
        zoom.source["origin"]["profile_token"] = "changed"
        catalog = (await client.get(BASE)).json()
        assert catalog["routes"][0]["status"] == "stale"
        assert catalog["routes"][0]["consecutive_passes"] == 0
        reset = (await client.post(TRIALS, json=trial(zoom_source_id="telephoto"))).json()
        assert reset["consecutive_passes"] == 1 and "zoom_reference" not in reset
        assert zoom.factory.call_args.kwargs["references"] is None


async def test_recovery_uses_guard_even_if_secondary_source_disappeared(rig, zoom):
    async with rig.connect() as client:
        recall = rig.return_to.side_effect

        async def lose_reply(destination):
            await recall(destination)
            raise PanoramaCaptureError("return_command_uncertain")

        rig.return_to.side_effect = lose_reply
        rig.service._public = AsyncMock(side_effect=lambda job: {"navigation": job["navigation"]})
        failed = (await client.post(TRIALS, json=trial(zoom_source_id="telephoto"))).json()
        assert failed["status"] == "failed"
        zoom.source["enabled"] = False
        rig.return_to.side_effect = recall
        result = await client.post(RECOVERY, json={"revision": 2})
        assert result.status_code == 200, result.text
        assert result.json()["navigation"]["physical_state"] == "restored"
        assert rig.commands == ["private-door", "private-guard"]
        zoom.close.assert_awaited_once()
        zoom.open.assert_awaited_once()


@pytest.mark.parametrize("wrong_view", [None, "arrival", "return"])
async def test_real_observer_reads_the_requested_secondary_source_only_after_confirmed_wide_stops(rig, wrong_view):
    rig.sources.append({"id": "telephoto", "role": "zoom", "video": {"width": 96, "height": 72}})
    sequence = count(301)
    observed = []

    async def latest(lease_id, *, min_frame_ts):
        observed.append(len(rig.commands))
        received, published = time.monotonic(), time.time()
        assert published > min_frame_ts
        home = rig.view is rig.references[0]
        if wrong_view == ("home", "arrival", "return")[len(rig.commands)]:
            home = not home
        sample = np.random.default_rng(68 if home else 201).integers(0, 256, (72, 96, 3), dtype=np.uint8)
        return SimpleNamespace(
            fresh=True, released=False, lease_id=lease_id, host_observation_time=True,
            frame_ts=published, width=96, height=72, frame=sample,
            resolved={"camera_id": "camera", "source_id": "telephoto", "role": "zoom"},
            capture_evidence={"capture_instance": "different-reader", "generation": 7,
                              "sequence": next(sequence), "received_monotonic": received,
                              "physical_timestamp_verified": False, "published_at": published},
        )

    rig.capture_service = SimpleNamespace(open=AsyncMock(return_value=SimpleNamespace(lease_id="private-lease")),
                                         release=AsyncMock(), get_latest=latest)
    async with rig.connect() as client:
        result = await client.post(TRIALS, json=trial(zoom_source_id="telephoto"))
        trip = result.json()["trials"][0]
        stages = trip["stages"]
        if wrong_view:
            assert trip["mechanical_passed"] and trip["status"] == "failed"
            assert trip["reason"] == "zoom_view_unconfirmed"
            assert rig.commands == ["private-door", "private-guard"]
            assert observed == [0, 1, 2]
            rig.capture_service.release.assert_awaited_once_with("private-lease")
            return
        assert result.json()["status"] == "passed", result.text
        assert [stage["zoom"]["sequence"] for stage in stages] == [301, 302, 303]
        assert all(stage["zoom"]["timing_basis"] == "local_observation" for stage in stages)
        assert not stages[1]["zoom"]["candidate_confirmed"]
        assert "private-" not in result.text
        assert observed == [0, 1, 2]
        assert rig.capture_service.open.call_args.args[0].source_id == "telephoto"
        rig.capture_service.release.assert_awaited_once_with("private-lease")


@pytest.mark.parametrize("outcome", ["verified", "unverified", "cancelled"])
async def test_zoom_startup_overlaps_home_verification_but_never_authorizes_departure(
        rig, zoom, monkeypatch, outcome):
    verifying, opening, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    finished = asyncio.Event()
    verify = VisualNavigator.verify_stopped_view

    async def verify_home(navigator, *args, **kwargs):
        if not rig.commands:
            verifying.set()
            await release.wait()
            if outcome == "unverified":
                raise PanoramaCaptureError("visual_native_reference_unconfirmed")
        return await verify(navigator, *args, **kwargs)

    async def open_reader():
        opening.set()
        try:
            if outcome == "verified":
                await release.wait()
            else:
                await asyncio.Event().wait()  # Must be cancelled by the failed or abandoned verification.
        finally:
            finished.set()

    monkeypatch.setattr(VisualNavigator, "verify_stopped_view", verify_home)
    zoom.open.side_effect = open_reader
    async with rig.connect() as client:
        pending = asyncio.create_task(client.post(TRIALS, json=trial(zoom_source_id="telephoto")))
        try:
            await asyncio.wait_for(asyncio.gather(verifying.wait(), opening.wait()), 2)
            zoom.photo.assert_not_awaited()
            assert not rig.commands
            if outcome == "cancelled":
                pending.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await pending
            else:
                release.set()
                result = await asyncio.wait_for(pending, 3)
                assert result.json()["status"] == ("passed" if outcome == "verified" else "failed")
        finally:
            if not pending.done():
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
        assert finished.is_set()
        zoom.close.assert_awaited_once()
        if outcome != "verified":
            zoom.photo.assert_not_awaited()
            assert not rig.commands


async def test_cancellation_during_initial_telephoto_read_closes_video_without_starting_a_trip(rig, zoom):
    started, release = asyncio.Event(), asyncio.Event()
    photo = zoom.photo.side_effect

    async def waiting(*args, **kwargs):
        started.set()
        await release.wait()
        return photo(*args, **kwargs)

    zoom.photo.side_effect = waiting
    body = trial(zoom_source_id="telephoto")
    async with rig.connect() as client:
        async def stop_requested():
            if started.is_set():
                release.set()
            return {"accepted": True}

        rig.stop.side_effect = stop_requested
        pending = asyncio.create_task(client.post(TRIALS, json=body))
        try:
            await asyncio.wait_for(started.wait(), 2)
            stop = await asyncio.wait_for(client.post(
                f"{TRIALS}/{body['idempotency_key']}/stop", json={"revision": 2}), 3)
            assert stop.json()["ok"]
        finally:
            release.set()
        response = await asyncio.wait_for(pending, 3)
        assert response.json()["status"] == "interrupted", response.text
        assert not rig.commands
        zoom.close.assert_awaited_once()


async def test_telephoto_release_failure_is_recorded_without_repeating_motion_or_losing_guard(rig, zoom):
    zoom.close.side_effect = RuntimeError("private-lease")
    async with rig.connect() as client:
        body = trial(zoom_source_id="telephoto")
        result = await client.post(TRIALS, json=body)
        assert result.json()["status"] == "failed" and "private-" not in result.text
        assert result.json()["trials"][0]["mechanical_passed"]
        assert (await client.post(TRIALS, json=body)).json() == result.json()
        assert rig.commands == ["private-door", "private-guard"]
        assert not (await client.get(BASE)).json()["recovery_required"]


async def test_lost_permission_while_observing_sector_does_not_expose_photos_or_block_guard(rig, zoom):
    async with rig.connect() as client:
        capture = zoom.photo.side_effect
        original = rig.service.authorize

        def revoke(*args, **kwargs):
            raise HTTPException(403, "Forbidden")

        def photo(stage, **kwargs):
            if stage == "arrival":
                rig.service.authorize = revoke
            return capture(stage, **kwargs)

        zoom.photo.side_effect = photo
        body = trial(zoom_source_id="telephoto")
        denied = await client.post(TRIALS, json=body)
        assert denied.status_code == 403 and "image_url" not in denied.text
        assert (await client.get(f"{TRIALS}/{body['idempotency_key']}")).status_code == 403
        rig.service.authorize = original
        receipt = (await client.post(TRIALS, json=body)).json()
        assert receipt["status"] == "failed"
        assert rig.commands == ["private-door", "private-guard"]
        assert not (await client.get(BASE)).json()["recovery_required"]
        zoom.close.assert_awaited_once()
