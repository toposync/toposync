"""Software qualification gates and borrowed control, using synthetic evidence only."""
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException

from toposync_ext_cameras.panorama import PanoramaService, QualifyAttention
import toposync_ext_cameras.panorama as module
from toposync_ext_cameras.panorama_capture import PanoramaCaptureError, PresetOpticsRejected
from test_camera_panorama_capture import environment


@asynccontextmanager
async def hold(*args):
    yield


def bound_job():
    return {"id": "job", "revision": 2, "camera_id": "camera", "source_id": "wide",
        "composition_id": "yard", "element_id": "element", "_source_digest": "identity",
        "_composition_digest": "composition", "source_panorama": {"id": "artifact", "revision": 3,
            "geometry": {"model_digest": "geometry"}}, "solution": {}, "stop_confirmed": True}


def qualify(job):
    job["_attention_qualification"] = {"job_id": job["id"], "revision": job["revision"],
        "source_identity": job["_source_digest"], "composition_digest": job["_composition_digest"],
        "artifact_id": "artifact", "artifact_revision": 3, "geometry_digest": "geometry",
        "arrival_verified": True, "return_verified": True}


def test_attention_operation_archive_survives_history_rotation_and_restart(tmp_path):
    import hashlib
    import json

    service = object.__new__(PanoramaService)
    service.root = tmp_path
    job = bound_job()
    for index in range(10):
        command = f"command/{index}"
        entry = {"command_id": command, "elapsed_ms": {"mapping_resolved": index}}
        job["_attention_entry_history"] = [*job.get("_attention_entry_history", []), entry][-8:]
        # A previous operation's result must not certify the new operation.
        service._save(job)
        path = tmp_path / "job" / "attention" / f"{hashlib.sha256(command.encode()).hexdigest()}.json"
        assert json.loads(path.read_text()).get("result") is None
        job["_attention_navigation_trace"] = {"command_id": command, "error_code": "attention_interest_expired",
            "navigation_commands": [{"elapsed_ms": index * 10}]}
        job["_attention_navigation_result"] = {"command_id": command, "stop_confirmed": True}
        service._save(job)
    restored = json.loads((tmp_path / "job" / "job.json").read_text())
    assert len(restored["_attention_entry_history"]) == 8
    archives = [json.loads(path.read_text()) for path in (tmp_path / "job" / "attention").glob("*.json")]
    assert len(archives) == 10
    assert {item["entry"]["command_id"] for item in archives} == {f"command/{i}" for i in range(10)}
    for item in archives:
        assert item["trace"]["command_id"] == item["result"]["command_id"] == item["entry"]["command_id"]
        assert item["trace"]["error_code"] == "attention_interest_expired"
        assert item["binding"]["revision"] == 2


@pytest.mark.anyio
@pytest.mark.parametrize("outcome", ["settles", "unknown", "other_owner"])
async def test_attention_stop_refreshes_native_status_without_promoting_unknown_or_other_owner(monkeypatch, outcome):
    monkeypatch.setattr(module.asyncio, "sleep", AsyncMock())
    service = object.__new__(PanoramaService)
    observations = 0

    async def snapshot(name, **kwargs):
        nonlocal observations
        observations += 1
        assert name == "cameras.control.snapshot" and kwargs["refresh_physical"] is True
        stable = observations >= 3 and outcome == "settles"
        return {"active_lease": {"lease_id": "other" if outcome == "other_owner" else "attention", "fence": 7},
            "automation_ready": True, "geometry_safe": stable,
            "motion_state": "stable" if stable else "unknown"}

    service.services = SimpleNamespace(call=snapshot)
    result = await service._attention_stopped_control(bound_job(), {"lease_id": "attention", "fence": 7})
    assert result is (outcome == "settles")
    assert observations == {"settles": 3, "unknown": 6, "other_owner": 1}[outcome]


@pytest.mark.anyio
@pytest.mark.parametrize("reuse", ["same", "revision_changed", "optics_changed", "expired", "stop_unknown",
    "current_arrival", "current_return", "expired_during_status", "frame_aged_during_status",
    "stop_failed_after_expiry", "return_needs_correction", "cancel_receipt", "cancel_status",
    "clock_jump", "clock_jump_failure", "metadata_same", "metadata_revision", "metadata_fence", "metadata_lease",
    "metadata_geometry", "metadata_refresh_failure", "moving_during_cleanup", "lost_during_cleanup",
    "parallel_reference", "parallel_reference_failure", "metadata_cancelled",
    "metadata_expired", "metadata_control_failure", "metadata_stop_failure", "metadata_combined",
    "prepared_reference", "intermediate_reference", "dynamic_reference_ignored", "cancel_initial_localization",
    "preset_optics_rejected", "preset_optics_stop_unconfirmed", "preset_optics_after_dispatch",
    "continuous_preparation", "continuous_preparation_cancelled", "cancel_cleanup", "failed_cleanup", "external_cancel_cleanup",
    "response_direction_only", "response_direction_stop_failure", "response_direction_control_failure",
    "response_cancelled", "response_expired", "response_empty", "response_stop_failure", "response_control_failure",
    "local_preparation", "local_preparation_long", "local_preparation_native", "local_preparation_one_direction", "local_preparation_rejected", "local_preparation_cancelled", "local_preparation_return_failed", "local_preparation_degraded",
    "local_preparation_extension", "local_preparation_extension_degraded", "local_preparation_extension_cancelled",
    "local_preparation_extension_return_failed", "local_preparation_extension_rejected",
    "local_preparation_within_tolerance", "local_preparation_outside_tolerance",
    "fixed_reference", "fixed_reference_expired", "target_history", "target_history_changed", "target_history_expired", "return_boundary_jitter", "return_outside_limit"])
async def test_attention_arrival_uses_refreshed_endpoint_and_saves_only_one_image(monkeypatch, tmp_path, reuse):
    import numpy as np
    from toposync_ext_cameras import panorama_scan, panorama_navigation

    frame = {"image": np.zeros((16, 16, 3), dtype=np.uint8), "capture_evidence": {"sequence": 1}}
    fresh = {**frame, "capture_evidence": {"sequence": 2}}
    camera = SimpleNamespace(discover=AsyncMock(return_value={}), acquire=AsyncMock(),
        position=AsyncMock(return_value={}), close=AsyncMock())
    if reuse.startswith("metadata_"):
        camera.reuse_discovery_from = Mock(return_value=True)
    scanner = SimpleNamespace(acquired=False, physical_state="stopped", last_frame=frame,
        checkpoint={"navigation_target_observations": [{"commands": 0, "measurement": {"center_error_pixels": 4.2}}]}, _stop=AsyncMock(return_value=True), _reference_window=AsyncMock(return_value=frame),
        _confirm_stop=AsyncMock(), refresh_stopped_frame=AsyncMock(return_value=fresh))
    arrival_lens = {"width": 16, "height": 16, "fx": 10., "fy": 10., "cx": 7.5, "cy": 7.5}
    arrival_location = {"rotation_matrix": np.eye(3).tolist(), "analysis_width": 960,
        "validation_matches": 24, "validation_p95_pixels": 1., "inlier_fraction": .8}
    import time
    frame.update(received_monotonic=time.monotonic(), capture_evidence={"capture_instance": "decoder", "generation": 1, "sequence": 1})
    fresh.update(received_monotonic=frame["received_monotonic"], capture_evidence={"capture_instance": "decoder", "generation": 1, "sequence": 2})
    navigator = SimpleNamespace(aim=AsyncMock(return_value={"target_ray": [1, 0, 0],
        "frame_geometry": {"marker": "original-arrival"}}),
        locate=AsyncMock(return_value=arrival_location),
        _target_measurement=AsyncMock(return_value={"center_error_pixels": .3}),
        response={"pan": np.array([.2, 0])}, response_rotations={"pan": np.eye(3)},
        pulse_limits={"pan": .3}, pulse_capacity={}, direction_responses={}, direction_response_samples={}, stationary_durations={},
        probe_durations={"tilt": .48}, commands=1, observed_probe_directions=Mock(return_value=[]),
        _bidirectional_response_qualified=Mock(return_value=reuse != "local_preparation_one_direction"))
    reuse_expected = reuse in {"current_arrival", "current_return"}
    tolerance = 3 if reuse in {"current_return", "return_needs_correction"} else 12
    if reuse_expected or reuse in {"expired_during_status", "frame_aged_during_status", "stop_failed_after_expiry", "return_needs_correction", "cancel_receipt", "cancel_status"}:
        import time
        frame.update(received_monotonic=time.monotonic(), capture_evidence={
            "capture_instance": "decoder", "generation": 1, "sequence": 1})
        scanner.last_stop_accepted_monotonic = frame["received_monotonic"] - .01
        scanner.last_stop_receipt = {"command_id": "stop"}
        camera.stop_receipt_is_current = AsyncMock(return_value=True)
        navigator.aim.return_value.update(verified=True, kind="visual_aim_verified",
            capture_evidence=frame["capture_evidence"],
            measurement={"center_error_pixels": 4 if reuse == "return_needs_correction" else .3})
        if reuse in {"expired_during_status", "stop_failed_after_expiry"}:
            camera.stop_receipt_is_current.side_effect = [True, False]
        if reuse == "stop_failed_after_expiry":
            scanner._stop.side_effect = [True, False]
        if reuse == "cancel_receipt":
            camera.stop_receipt_is_current.side_effect = module.asyncio.CancelledError()
    def scan_factory(camera, directory, progress, cancelled, checkpoint):
        scanner.cancelled = cancelled
        return scanner
    monkeypatch.setattr(panorama_scan, "_Scan", scan_factory)
    monkeypatch.setattr(panorama_scan, "_write_image", lambda *args: pytest.fail("Duplicate endpoint encoding"))
    real_navigator = panorama_navigation.VisualNavigator
    monkeypatch.setattr(panorama_navigation, "VisualNavigator", lambda *args: navigator)
    service = object.__new__(PanoramaService)
    service.root, service.services = tmp_path, SimpleNamespace()
    service.camera_factory = lambda **kwargs: camera
    service._reserve = AsyncMock()
    service._navigation_scanners, service.busy, service.cancelled = {}, {}, set()
    service._attention_responses = {}
    service._attention_metadata = {}
    service._save = lambda job: None
    service._current = AsyncMock()
    service.native_references = Mock(return_value=[])
    service.app = SimpleNamespace(state=SimpleNamespace(camera_source_panorama=SimpleNamespace(
        _context=AsyncMock(return_value=({}, {}, {"id": "wide", "enabled": True})))))
    service.localize_frame = AsyncMock(return_value={"status": "localized"})
    if reuse.startswith("continuous_preparation"):
        preparation_started = module.asyncio.Event()
        preparation_finished = module.asyncio.Event()
        camera.discover.return_value = {"velocity_supported": True}
        async def prepare_continuous():
            scanner._stop.assert_awaited()
            preparation_started.set()
            try:
                if reuse.endswith("cancelled"):
                    await module.asyncio.Event().wait()
                return True
            finally:
                preparation_finished.set()
        camera.prepare_continuous_move = AsyncMock(side_effect=prepare_continuous)
        async def observe_with_preparation():
            await module.asyncio.wait_for(preparation_started.wait(), 1)
            if reuse.endswith("cancelled"):
                raise PanoramaCaptureError("capture_timeout")
            return frame
        scanner._reference_window.side_effect = observe_with_preparation
    if reuse == "external_cancel_cleanup":
        cleanup_started, cleanup_finish = module.asyncio.Event(), module.asyncio.Event()
        async def confirm_pending_stop(**kwargs):
            cleanup_started.set()
            await cleanup_finish.wait()
            scanner.physical_state = "stopped"
        scanner._confirm_stop.side_effect = confirm_pending_stop
    if reuse in {"cancel_cleanup", "failed_cleanup"}:
        scanner._confirm_stop.side_effect = (module.asyncio.CancelledError() if reuse == "cancel_cleanup"
            else PanoramaCaptureError("stop_unconfirmed"))
    if reuse == "cancel_initial_localization":
        service.localize_frame.side_effect = module.asyncio.CancelledError()
    service._localizers = {("artifact", "geometry"): SimpleNamespace(lens=arrival_lens, model_digest="a" * 64)}
    navigator.localizer = service._localizers[("artifact", "geometry")]
    service._attention_stopped_control = AsyncMock(return_value=True)
    if reuse.startswith("response_"):
        navigator.aim.side_effect = (module.asyncio.CancelledError() if reuse == "response_cancelled"
            else PanoramaCaptureError("control_lease_lost" if reuse in {"response_control_failure", "response_direction_control_failure"}
                                      else "following_observation_expired"))
        if reuse == "response_empty":
            navigator.response = {}
        if reuse in {"response_stop_failure", "response_direction_stop_failure"}:
            service._attention_stopped_control.return_value = False
        if reuse.startswith("response_direction_"):
            camera.discover.return_value = {"source_identity": {"camera_id": "camera", "source_id": "wide"}}
            from test_camera_panorama_direction_observations import command
            observations = panorama_navigation.navigation_probe_observations([command(0), command(1)], now=120.)
            for observation in observations:
                observation["observed_monotonic"] = time.monotonic() - 10
            navigator.response = {}
            navigator.observed_probe_directions.return_value = observations
    if reuse in {"prepared_reference", "intermediate_reference", "dynamic_reference_ignored", "local_preparation_native", "fixed_reference", "fixed_reference_expired"} or reuse.startswith("preset_optics_"):
        reference = {"destination": {"kind": "preset", "token": "prepared"}}
        service.native_references = Mock(return_value=[reference])
        monkeypatch.setattr(panorama_navigation, "select_direct_native_reference", Mock(return_value=reference))
        if reuse == "intermediate_reference":
            reference["ray"] = [.1, 0, .995]
            monkeypatch.setattr(panorama_navigation, "select_direct_native_reference", Mock(return_value=None))
            monkeypatch.setattr(panorama_navigation, "select_native_reference", Mock(return_value=reference))
        camera.bind_reference_destination = AsyncMock()
        navigator.approach_reference = AsyncMock()
        if reuse.startswith("preset_optics_"):
            scanner._check = Mock()
            navigator.scanner = scanner

            async def rejected_preset(*args, **kwargs):
                scanner.physical_state = "unknown"
                error_type = PanoramaCaptureError if reuse == "preset_optics_after_dispatch" else PresetOpticsRejected
                raise error_type("return_optical_state_mismatch")

            async def confirm_stop(**kwargs):
                if reuse != "preset_optics_stop_unconfirmed":
                    scanner.physical_state = "stopped"

            navigator.approach_reference.side_effect = rejected_preset
            scanner._confirm_stop.side_effect = confirm_stop
        if reuse == "local_preparation_native":
            # Real recall invalidation must participate in preparation, not an inert mock.
            scanner.camera = camera
            navigator.scanner, navigator.localizer = scanner, SimpleNamespace(lens=arrival_lens, model_digest="a" * 64)
            navigator.maximum_commands, navigator.trace, navigator.stable_frame_observer = 64, [], None
            navigator._reserve_command = real_navigator._reserve_command.__get__(navigator)
            navigator.observe_native_reference = real_navigator.observe_native_reference.__get__(navigator)
            scanner._check, scanner._persist = lambda: None, AsyncMock()
            camera.return_to, camera.verify_return_optical_state = AsyncMock(), AsyncMock()
            reference["destination"]["preserve_zoom"] = True
            async def native_move(command, **kwargs):
                await command()
                return {"frame": frame, "stable": True}
            scanner._move = native_move
            async def native_reference(destination, ray, **options):
                return await real_navigator.approach_reference(navigator, destination, ray, **options)
            navigator.approach_reference = AsyncMock(side_effect=native_reference)
            navigator._response_pixel_delta = real_navigator._response_pixel_delta.__get__(navigator)
            navigator._bidirectional_response_qualified = real_navigator._bidirectional_response_qualified.__get__(navigator)
    if reuse == "cancel_status":
        service._attention_stopped_control.side_effect = [module.asyncio.CancelledError(), True]
    if reuse == "frame_aged_during_status":
        clock = [frame["received_monotonic"]]
        monkeypatch.setattr(panorama_navigation.time, "monotonic", lambda: clock[0])
        async def slow_status(*args):
            clock[0] += 1.1
            return True
        service._attention_stopped_control.side_effect = slow_status
    images = []
    service._image_write = lambda job, name, data: images.append(name)
    service._image_url = lambda job, name: name
    if reuse in {"clock_jump", "clock_jump_failure"}:
        clock, wall = [100.0], [1000.0]
        monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
        monkeypatch.setattr(module.time, "time", lambda: wall[0])
        async def reserve(*args):
            clock[0] += .01
        async def discover():
            clock[0] += .02
            return {}
        async def acquire():
            clock[0] += .03
            wall[0] -= 1000
        async def reference():
            clock[0] += .04
            if reuse == "clock_jump_failure":
                raise PanoramaCaptureError("capture_timeout")
            return frame
        async def position():
            clock[0] += .05
            return {}
        async def localize(**kwargs):
            clock[0] += .06
            return {"status": "localized"}
        service._reserve.side_effect = reserve
        camera.discover.side_effect, camera.acquire.side_effect = discover, acquire
        scanner._reference_window.side_effect, camera.position.side_effect = reference, position
        service.localize_frame.side_effect = localize
    if reuse.startswith("parallel_reference"):
        import asyncio
        position_started, position_finished = asyncio.Event(), asyncio.Event()
        async def position():
            scanner._stop.assert_awaited()
            position_started.set()
            try:
                if reuse.endswith("failure"):
                    await asyncio.Event().wait()
                return {}
            finally:
                position_finished.set()
        async def reference():
            await asyncio.wait_for(position_started.wait(), 1)
            if reuse.endswith("failure"):
                raise PanoramaCaptureError("capture_timeout")
            return frame
        camera.position.side_effect = position
        scanner._reference_window.side_effect = reference
    job = bound_job()
    job["_attention_navigation_history"] = [{"trial": index} for index in range(8)]
    scanner.checkpoint["diagnostics"] = {"version": 1, "attempts": [{"command_outcome": "not_issued"}]}
    scanner.checkpoint["navigation_target_replans"] = 2
    scanner.checkpoint["navigation_target_rebases"] = 3
    scanner.checkpoint["navigation_target_predictions"] = 4
    scanner.checkpoint["navigation_prediction_attempts"] = [{"outcome": "motion_prediction_unavailable", "samples": []}]
    current_direction = [[1., 0., 0.]]
    def current_target():
        if reuse == "lost_during_cleanup":
            raise HTTPException(409, detail={"code": "following_target_missing"})
        return current_direction[0]
    target_options = {}
    if reuse.startswith("target_history"):
        observation = {}
        observed_at = time.monotonic() - .3
        def observed_target():
            if reuse.endswith("expired") and observation.get("sequence") == 3:
                raise PanoramaCaptureError("following_observation_expired")
            return current_direction[0]
        async def reference_with_target(*, observation_guard):
            scanner._stop.assert_awaited()
            for index in range(3):
                observation.update(scope=["camera", "wide", "job", 2, "artifact", "geometry"],
                    capture_instance="decoder", generation=2 if reuse.endswith("changed") and index == 2 else 1,
                    sequence=index + 1, observed_monotonic=observed_at + index * .1)
                current_direction[0] = [float(np.cos(index * .002)), float(np.sin(index * .002)), 0.]
                observation_guard()
                observation_guard()  # Polling the same target must not manufacture motion.
            return frame
        scanner._reference_window.side_effect = reference_with_target
        target_options = {"target_provider": observed_target, "target_observation_provider": lambda: observation}
    if reuse.startswith("fixed_reference"):
        expired = [False]
        def guard():
            if expired[0]:
                raise PanoramaCaptureError("attention_interest_expired")
        target_options = {"target_guard": guard}
        async def recall(*args, **kwargs):
            assert scanner.cancelled() is False
            expired[0] = reuse.endswith("expired")
            scanner.cancelled()
        navigator.approach_reference.side_effect = recall
        async def stop_after_interest(**kwargs):
            assert scanner.cancelled() is False, "Interest expiry cannot veto mandatory Stop"
        scanner._confirm_stop.side_effect = stop_after_interest
    if reuse == "moving_during_cleanup":
        async def measured_after_update(*args):
            current_direction[0] = [float(np.cos(.005)), float(np.sin(.005)), 0.]
            return {"center_error_pixels": .3}
        navigator._target_measurement.side_effect = measured_after_update
    if reuse.startswith("local_preparation"):
        if reuse in {"local_preparation_within_tolerance", "local_preparation_outside_tolerance"}:
            async def near_limit_return(*args, **kwargs):
                if navigator.aim.await_count == 2:
                    # Recorded return was already inside 12px before a needless pulse diverged.
                    measured_error = 11.482800202253374
                    if kwargs["maximum_error_pixels"] < measured_error:
                        raise PanoramaCaptureError("visual_correction_diverged")
                    navigator._target_measurement.return_value = {
                        "center_error_pixels": 12.1 if reuse.endswith("outside_tolerance") else measured_error}
                return navigator.aim.return_value
            navigator.aim.side_effect = near_limit_return
        async def local_probe(**kwargs):
            extending = navigator.qualify_velocity.await_count == 2
            assert navigator.aim.await_count == (2 if extending else 1)
            if extending:
                assert kwargs['duration_seconds'] == .9627502441406248
                assert navigator.response and navigator.commands == 1
            else:
                assert not navigator.response and not navigator.probe_durations
                assert kwargs['duration_seconds'] == .6
            if reuse == "local_preparation_cancelled" or (extending and reuse.endswith("extension_cancelled")):
                raise module.asyncio.CancelledError()
            navigator.response["pan"] = np.array([.2, 0])
            navigator.pulse_limits["pan"] = 1.2
            if reuse == "local_preparation_native":
                navigator.direction_responses[("pan", 1)] = (.6, np.array([.12, 0.]))
            return {"response_qualified": reuse != "local_preparation_rejected"
                    and not (extending and reuse.endswith("extension_rejected")),
                    "following_pulse_limit_seconds": 1.2}
        navigator.qualify_velocity = AsyncMock(side_effect=local_probe)
        if reuse == "local_preparation_native":
            async def visual_return(*args, **kwargs):
                if navigator.aim.await_count == 2:
                    navigator.direction_responses[("pan", -1)] = (.6, np.array([-.12, 0.]))
                return navigator.aim.return_value
            navigator.aim.side_effect = visual_return
        if reuse == "local_preparation_return_failed":
            navigator.aim.side_effect = [navigator.aim.return_value, PanoramaCaptureError("visual_arrival_unconfirmed")]
        if reuse == "local_preparation_degraded":
            async def degraded_return(*args, **kwargs):
                if navigator.aim.await_count == 2:
                    navigator.pulse_limits["pan"] = .6
                return navigator.aim.return_value
            navigator.aim.side_effect = degraded_return
        if reuse.startswith("local_preparation_extension"):
            async def extended_return(*args, **kwargs):
                if navigator.aim.await_count == 2:
                    navigator.pulse_limits['pan'] = .9627502441406248
                elif navigator.aim.await_count == 3:
                    if reuse.endswith('return_failed'):
                        raise PanoramaCaptureError('visual_arrival_unconfirmed')
                    navigator.pulse_limits['pan'] = .849335 if reuse.endswith('degraded') else 1.2
                return navigator.aim.return_value
            navigator.aim.side_effect = extended_return
    if reuse in {"return_boundary_jitter", "return_outside_limit"}:
        async def aim_with_boundary(ray, *, maximum_error_pixels):
            initial_error = min(11.935579, maximum_error_pixels - .05)
            navigator._target_measurement.return_value = {
                "center_error_pixels": initial_error + (.065053 if reuse == "return_boundary_jitter" else 2)}
            return {"target_ray": [1, 0, 0], "measurement": {"center_error_pixels": initial_error}}
        navigator.aim.side_effect = aim_with_boundary
    operation = service._visual_operation_with_pinned_reference(None, job,
        {"ray": [0, 0, 1]}, borrowed_control={"lease_id": "attention", "fence": 7}, maximum_error_pixels=tolerance,
        **({"target_provider": current_target} if reuse.endswith("during_cleanup") or reuse == "dynamic_reference_ignored" else {}),
        **target_options,
        **({"response_preparation": {"axis": "pan", "direction": 1, "speed": .1,
            "duration_seconds": 1.2 if reuse == "local_preparation_long" else .6}}
           if reuse.startswith("local_preparation") else {}))
    if reuse in {"preset_optics_stop_unconfirmed", "preset_optics_after_dispatch"}:
        with pytest.raises(HTTPException) as failure:
            await operation
        assert failure.value.detail["code"] == (
            "stop_unconfirmed" if reuse == "preset_optics_stop_unconfirmed" else "return_optical_state_mismatch"
        )
        navigator.aim.assert_not_awaited()
        return
    if reuse == "target_history_expired":
        with pytest.raises(HTTPException) as failure:
            await operation
        assert failure.value.detail["code"] == "following_observation_expired"
        trace = job["_attention_navigation_history"][-1]
        assert trace["error_code"] == "following_observation_expired"
        assert [item["sequence"] for item in trace["navigation_target_updates"]] == [1, 2]
        navigator.aim.assert_not_awaited()
        scanner._confirm_stop.assert_awaited()
        camera.close.assert_awaited_once()
        assert not service._navigation_scanners
        return
    if reuse.startswith("local_preparation"):
        if reuse in {"local_preparation", "local_preparation_long", "local_preparation_extension", "local_preparation_native", "local_preparation_within_tolerance"}:
            _, evidence = await operation
            assert evidence["response_preparation"]["response_qualified"] is True
            if reuse == "local_preparation_within_tolerance":
                assert evidence["measurement"]["center_error_pixels"] == pytest.approx(11.482800202253374)
                assert navigator.aim.call_args.kwargs["maximum_error_pixels"] == tolerance
            if reuse.endswith('extension'):
                assert evidence['response_preparation']['initial_preparation']['returned_pulse_limit_seconds'] == .9627502441406248
            cached = service._attention_responses["camera"]
            assert cached["response"]["pulse_limits"]["pan"] == 1.2
            assert cached["bidirectional_axes"] == ["pan"]
            if reuse == "local_preparation_native":
                navigator.approach_reference.assert_awaited_once()
                camera.return_to.assert_awaited_once()
                assert navigator._bidirectional_response_qualified("pan")
            else:
                navigator._bidirectional_response_qualified.assert_called_with("pan")
            assert not cached["response"]["probe_durations"], "Old axes cannot gain a new expiry"
        else:
            with pytest.raises(module.asyncio.CancelledError if reuse.endswith("cancelled") else HTTPException) as failure:
                await operation
            if reuse == "local_preparation_outside_tolerance":
                assert failure.value.detail["code"] == "visual_arrival_unconfirmed"
                assert job["_attention_navigation_trace"]["final_arrival_observation"]["accepted"] is False
            assert not service._attention_responses
        expected_aims = (2 if reuse.endswith('cancelled') else 3) if reuse.startswith('local_preparation_extension') else (1 if reuse.endswith('cancelled') else 2)
        assert navigator.aim.await_count == expected_aims
        assert navigator.qualify_velocity.await_count == (2 if reuse.startswith('local_preparation_extension') else 1)
        scanner._confirm_stop.assert_awaited()
        camera.close.assert_awaited_once()
        assert not service.busy and not service._navigation_scanners
        return
    if reuse.startswith("response_"):
        with pytest.raises(module.asyncio.CancelledError if reuse == "response_cancelled" else HTTPException):
            await operation
        retained = reuse in {"response_cancelled", "response_expired", "response_direction_only"}
        assert ("camera" in service._attention_responses) is retained
        scanner._confirm_stop.assert_awaited()
        camera.close.assert_awaited_once()
        assert not service._navigation_scanners and not service.busy
        if reuse == "response_direction_only":
            cache = service._attention_responses["camera"]
            assert cache["direction_observations"] == observations
            assert cache["response"] == {}
            navigator.commands = 0
            navigator.aim.side_effect = None
            await service._visual_operation_with_pinned_reference(None, job, {"ray": [0, 0, 1]},
                borrowed_control={"lease_id": "next-attention", "fence": 8})
            assert navigator.prior_probe_observations == observations
            assert navigator.response == {}
            assert "response_reused_at" not in job["_attention_navigation_trace"]["preparation"]
            assert service._attention_responses["camera"]["direction_observations"] == observations
            return
        if retained:
            cached_at = service._attention_responses["camera"]["observed_monotonic"]
            assert job["stop_confirmed"] is True
            assert job["_attention_navigation_trace"]["error_code"] == (
                "capture_cancelled" if reuse == "response_cancelled" else "following_observation_expired")
            navigator.response["pan"][0] = 99
            assert service._attention_responses["camera"]["response"]["response"]["pan"][0] == .2
            navigator.response, navigator.probe_durations, navigator.commands = {}, {}, 0
            navigator.aim.side_effect = None
            await service._visual_operation_with_pinned_reference(None, job, {"ray": [0, 0, 1]},
                borrowed_control={"lease_id": "next-attention", "fence": 8})
            assert navigator.response["pan"][0] == .2
            assert navigator.probe_durations == {"tilt": .48}
            assert service._attention_responses["camera"]["observed_monotonic"] == cached_at
            assert "response_reused_at" in job["_attention_navigation_trace"]["preparation"]
        return
    if reuse == "external_cancel_cleanup":
        task = module.asyncio.create_task(operation)
        await module.asyncio.wait_for(cleanup_started.wait(), 1)
        try:
            for _ in range(2):
                task.cancel()
                await module.asyncio.sleep(0)
                await module.asyncio.sleep(0)
                camera.close.assert_not_awaited()
                assert not task.done()
        finally:
            cleanup_finish.set()
            result = await module.asyncio.gather(task, return_exceptions=True)
        assert isinstance(result[0], module.asyncio.CancelledError)
        assert job["stop_confirmed"] is True
        assert job["_attention_navigation_trace"]["error_code"] == "capture_cancelled"
        assert job["navigation"]["phase"] == "failed"
        assert job["navigation"]["physical_state"] == "stopped"
        camera.close.assert_awaited_once()
        assert not service._navigation_scanners
        return
    if reuse == "fixed_reference_expired":
        with pytest.raises(HTTPException) as failure:
            await operation
        assert failure.value.detail["code"] == "attention_interest_expired"
        navigator.approach_reference.assert_awaited_once()
        navigator.aim.assert_not_awaited()
        scanner._confirm_stop.assert_awaited_once()
        assert job["stop_confirmed"] is True
        camera.close.assert_awaited_once()
        return
    if reuse in {"cancel_cleanup", "failed_cleanup"}:
        with pytest.raises(module.asyncio.CancelledError if reuse == "cancel_cleanup" else PanoramaCaptureError):
            await operation
        trace = job["_attention_navigation_trace"]
        assert trace["error_code"] == ("capture_cancelled" if reuse == "cancel_cleanup" else "stop_unconfirmed")
        assert trace["diagnostics"] == scanner.checkpoint["diagnostics"]
        assert len(job["_attention_navigation_history"]) == 8
        assert job["stop_confirmed"] is False
        assert job["navigation"]["phase"] == "failed"
        assert job["navigation"]["error_code"] == trace["error_code"]
        scanner._stop.assert_awaited()
        camera.close.assert_awaited_once()
        assert not service._navigation_scanners
        return
    if reuse == "continuous_preparation_cancelled":
        with pytest.raises(HTTPException) as failure:
            await operation
        assert failure.value.detail["code"] == "capture_timeout"
        assert preparation_finished.is_set()
        navigator.aim.assert_not_awaited()
        camera.close.assert_awaited_once()
        assert job["stop_confirmed"] is True
        return
    if reuse == "cancel_initial_localization":
        with pytest.raises(module.asyncio.CancelledError):
            await operation
        trace = job["_attention_navigation_trace"]
        timing = trace["navigation_observation_timings"][0]
        assert timing["stage"] == "initial_localization"
        assert timing["completed"] is False and timing["status"] is None
        assert timing["elapsed_seconds"] >= 0
        assert trace["error_code"] == "capture_cancelled"
        navigator.aim.assert_not_awaited()
        camera.close.assert_awaited_once()
        assert job["stop_confirmed"] is True
        return
    if reuse == "parallel_reference_failure":
        with pytest.raises(HTTPException) as failure:
            await operation
        assert failure.value.detail["code"] == "capture_timeout"
        assert position_finished.is_set()
        navigator.aim.assert_not_awaited()
        camera.close.assert_awaited_once()
        assert not service._navigation_scanners and not service.busy
        return
    if reuse == "lost_during_cleanup":
        with pytest.raises(HTTPException) as failure:
            await operation
        assert failure.value.detail["code"] == "following_target_missing"
        assert job["_attention_navigation_trace"]["error_code"] == "following_target_missing"
        camera.close.assert_awaited_once()
        return
    if reuse == "clock_jump_failure":
        with pytest.raises(HTTPException) as failure:
            await operation
        assert failure.value.detail["code"] == "capture_timeout"
        trace = job["_attention_navigation_trace"]
        assert trace["preparation_elapsed_ms"] == pytest.approx({
            "reserved": 10, "discovered": 30, "acquired": 60, "stopped": 60})
        assert trace["error_code"] == "capture_timeout"
        assert job["stop_confirmed"] is True
        camera.close.assert_awaited_once()
        assert not images
        return
    if reuse in {"cancel_receipt", "cancel_status"}:
        with pytest.raises(module.asyncio.CancelledError):
            await operation
        assert scanner._stop.await_count == 2, "Cancellation must still attempt a final Stop"
        scanner._confirm_stop.assert_awaited_once_with(reuse_accepted=True)
        assert job["stop_confirmed"] is True
        assert job["_attention_navigation_trace"]["error_code"] == "capture_cancelled"
        assert job["_attention_navigation_trace"]["final_stop_reused"] is False
        scanner.refresh_stopped_frame.assert_not_awaited()
        camera.close.assert_awaited_once()
        assert not service._navigation_scanners and not images
        return
    if reuse == "stop_failed_after_expiry":
        with pytest.raises(HTTPException) as failure:
            await operation
        assert failure.value.detail["code"] == "stop_unconfirmed"
        assert job["stop_confirmed"] is False
        assert job["_attention_navigation_trace"]["final_stop_reused"] is False
        scanner.refresh_stopped_frame.assert_not_awaited()
        camera.close.assert_awaited_once()
        assert not images
        return
    if reuse == "return_outside_limit":
        with pytest.raises(HTTPException) as failure:
            await operation
        assert failure.value.detail["code"] == "visual_arrival_unconfirmed"
        final = job["_attention_navigation_trace"]["final_arrival_observation"]
        assert final["measurement"]["center_error_pixels"] > final["maximum_error_pixels"] == 12
        assert final["capture_evidence"] == fresh["capture_evidence"]
        assert final["accepted"] is False and job["stop_confirmed"] is True
        camera.close.assert_awaited_once()
        assert not images
        return
    _, evidence = await operation
    if reuse == "preset_optics_rejected":
        navigator.aim.assert_awaited_once_with([0, 0, 1], maximum_error_pixels=11)
        assert scanner.checkpoint["navigation_native_selections"][-1]["fallback"] == "visual_aim"
    if reuse == "return_boundary_jitter":
        assert navigator.aim.call_args.kwargs["maximum_error_pixels"] == 11
        assert evidence["measurement"]["center_error_pixels"] < 12
    if reuse.startswith("target_history"):
        assert navigator.aim.call_args.kwargs["maximum_error_pixels"] == tolerance
        motion = navigator.aim.call_args.kwargs["target_motion"]
        assert len(motion.samples) == (1 if reuse.endswith("changed") else 3)
        assert motion.samples[-1][1] == observed_at + .2
        assert motion.samples[-1][2] == pytest.approx(current_direction[0])
        scanner._reference_window.side_effect = None
    if reuse == "continuous_preparation":
        camera.prepare_continuous_move.assert_awaited_once()
        assert preparation_finished.is_set()
    if reuse in {"prepared_reference", "intermediate_reference", "fixed_reference"}:
        camera.bind_reference_destination.assert_awaited_once_with(reference["destination"], visual_model_sha256="a" * 64)
        navigator.approach_reference.assert_awaited_once_with(reference["destination"], reference.get("ray", [0, 0, 1]),
            purpose="approach" if reuse == "intermediate_reference" else "destination")
        navigator.aim.assert_awaited_once_with([0, 0, 1], maximum_error_pixels=11)
    elif reuse == "dynamic_reference_ignored":
        service.native_references.assert_not_called()
        camera.bind_reference_destination.assert_not_awaited()
        navigator.approach_reference.assert_not_awaited()
    if reuse == "moving_during_cleanup":
        assert evidence["target_ray"] == current_direction[0]
        assert evidence["measurement"]["center_error_pixels"] == pytest.approx(600 * np.tan(.005))
    assert evidence["capture_evidence"]["sequence"] == (1 if reuse_expected else 2)
    if reuse == "same":
        assert evidence["frame_geometry"]["capture_evidence"]["sequence"] == 2
        assert evidence["frame_geometry"]["rotation_matrix"] == arrival_location["rotation_matrix"]
        arrival_location["rotation_matrix"][0][0] = 99
        assert evidence["frame_geometry"]["rotation_matrix"][0][0] == 1
    if reuse_expected:
        scanner.refresh_stopped_frame.assert_not_awaited()
        scanner._confirm_stop.assert_not_awaited()
        assert scanner._stop.await_count == 1, "Only initial Stop is needed with a current qualified arrival"
    else:
        scanner.refresh_stopped_frame.assert_awaited_once()
    assert len(images) == 1 and images[0].endswith(".jpg")
    camera.close.assert_awaited_once()
    history = job["_attention_navigation_history"]
    assert len(history) == 8 and history[0] == {"trial": 1}
    trace = history[-1]
    assert trace == job["_attention_navigation_trace"]
    assert trace["diagnostics"] == scanner.checkpoint["diagnostics"]
    assert trace["diagnostics"] is not scanner.checkpoint["diagnostics"]
    assert trace["navigation_target_observations"] == [{"commands": 0, "measurement": {"center_error_pixels": 4.2}}]
    assert trace["target_replans"] == 2
    assert trace["target_rebases"] == 3
    assert trace["target_predictions"] == 4
    assert trace["navigation_prediction_attempts"] == scanner.checkpoint["navigation_prediction_attempts"]
    updates = trace["navigation_target_updates"]
    if reuse.startswith("target_history"):
        assert updates and updates[0]["reason"] == "started"
        assert all("observation_age_seconds" in update for update in updates)
    else:
        assert updates == []
    assert trace["error_code"] is None
    initial = trace["navigation_observation_timings"][0]
    assert initial["stage"] == "initial_localization"
    assert initial["completed"] is True and initial["status"] == "localized"
    if reuse == "clock_jump":
        assert initial["elapsed_seconds"] == pytest.approx(.06)
    assert trace["final_stop_reused"] is reuse_expected
    if reuse == "clock_jump":
        assert trace["preparation"]["acquired_at"] < trace["preparation"]["discovered_at"]
        assert trace["preparation_elapsed_ms"] == pytest.approx({
            "reserved": 10, "discovered": 30, "acquired": 60, "stopped": 60,
            "reference": 100, "position": 150, "localized": 210})
        assert trace["timing_clock"] == "process_monotonic"
        return
    assert list(trace["preparation"].values()) == sorted(trace["preparation"].values())
    assert trace["finished_at"] >= trace["preparation"]["localized_at"]
    cached_at = service._attention_responses["camera"]["observed_monotonic"]
    if reuse.startswith("metadata_"):
        assert service._attention_metadata["camera"]["camera"] is camera
        assert trace["discovery_reused"] is False
        following = SimpleNamespace(discover=AsyncMock(return_value={}), acquire=AsyncMock(),
            position=AsyncMock(return_value={}), close=AsyncMock(),
            reuse_discovery_from=Mock(return_value=True), refresh_discovery_observations=AsyncMock(return_value={}))
        service.camera_factory = Mock(return_value=following)
        if reuse == "metadata_combined":
            following.acquire_with_capabilities = AsyncMock(return_value={"fresh": True})
        if reuse == "metadata_revision":
            job["revision"] += 1
        if reuse == "metadata_geometry":
            job["source_panorama"]["geometry"]["model_digest"] = "changed"
            service._localizers[("artifact", "changed")] = SimpleNamespace(lens={}, model_digest='a' * 64)
        if reuse == "metadata_refresh_failure":
            following.refresh_discovery_observations.side_effect = PanoramaCaptureError("camera_configuration_changed")
            scanner.acquired = False
        interrupted = reuse in {"metadata_cancelled", "metadata_expired", "metadata_control_failure", "metadata_stop_failure"}
        if interrupted:
            navigator.aim.side_effect = (module.asyncio.CancelledError() if reuse == "metadata_cancelled"
                else PanoramaCaptureError("control_lease_lost" if reuse == "metadata_control_failure"
                                          else "following_observation_expired"))
            if reuse == "metadata_stop_failure":
                service._attention_stopped_control.return_value = False
        current_control = {"lease_id": "next-attention" if reuse == "metadata_lease" else "attention",
                           "fence": 8 if reuse in {"metadata_fence", "metadata_lease"} else 7}
        operation = service._visual_operation_with_pinned_reference(None, job, {"ray": [0, 0, 1]},
            borrowed_control=current_control)
        if interrupted:
            with pytest.raises(module.asyncio.CancelledError if reuse == "metadata_cancelled" else HTTPException):
                await operation
            retained = reuse in {"metadata_cancelled", "metadata_expired"}
            assert ("camera" in service._attention_metadata) is retained
            following.close.assert_awaited_once()
            if retained:
                assert service._attention_metadata["camera"]["camera"] is following
                navigator.aim.side_effect = None
                await service._visual_operation_with_pinned_reference(None, job, {"ray": [0, 0, 1]},
                    borrowed_control={"lease_id": "attention", "fence": 7})
                assert job["_attention_navigation_trace"]["discovery_reused"] is True
                following.discover.assert_not_awaited()
                assert following.refresh_discovery_observations.await_count == 2
                assert following.acquire.await_count == 2
            assert not service._navigation_scanners and not service.busy
            return
        if reuse == "metadata_refresh_failure":
            with pytest.raises(HTTPException) as failure:
                await operation
            assert failure.value.detail["code"] == "camera_configuration_changed"
            following.acquire.assert_not_awaited()
            assert "camera" not in service._attention_metadata
        else:
            await operation
            expected = reuse in {"metadata_same", "metadata_combined", "metadata_fence", "metadata_lease"}
            assert job["_attention_navigation_trace"]["discovery_reused"] is expected
            assert service.camera_factory.call_args.kwargs["borrowed_control"] == current_control
            assert following.discover.await_count == int(not expected)
            assert following.refresh_discovery_observations.await_count == int(expected and reuse != "metadata_combined")
            assert following.acquire.await_count == int(reuse != "metadata_combined")
            if reuse == "metadata_combined":
                following.acquire_with_capabilities.assert_awaited_once()
                assert scanner.capabilities == {"fresh": True}
                assert "discovered_and_acquired" in job["_attention_navigation_trace"]["preparation_elapsed_ms"]
            assert scanner._reference_window.await_count == 2
            assert service._attention_metadata["camera"]["camera"] is following
        following.close.assert_awaited_once()
        assert not service._navigation_scanners and not service.busy
        return
    if reuse == "revision_changed":
        job["revision"] += 1
    elif reuse == "optics_changed":
        camera.discover.return_value = {"source_identity": {"zoom": .8}}
    elif reuse == "expired":
        service._attention_responses["camera"]["observed_monotonic"] -= 301
    elif reuse == "stop_unknown":
        service._attention_stopped_control.return_value = False
    navigator.response = {}
    navigator.probe_durations = {}
    navigator.commands = 0
    operation = service._visual_operation_with_pinned_reference(None, job, {"ray": [0, 0, 1]},
        borrowed_control={"lease_id": "attention", "fence": 7})
    if reuse == "stop_unknown":
        with pytest.raises(HTTPException):
            await operation
        assert "camera" not in service._attention_responses
    else:
        await operation
        if reuse.startswith("target_history"):
            assert "target_motion" not in navigator.aim.call_args.kwargs, "History cannot cross attention operations"
        assert bool(navigator.response) is (reuse not in {"revision_changed", "optics_changed", "expired"})
        assert navigator.probe_durations == (
            {} if reuse in {"revision_changed", "optics_changed", "expired"} else {"tilt": .48})
        if reuse == "same" or reuse_expected:
            assert service._attention_responses["camera"]["observed_monotonic"] == cached_at
            navigator.response["pan"][0] = 99
            assert service._attention_responses["camera"]["response"]["response"]["pan"][0] == .2
            navigator.probe_durations["tilt"] = .12
            assert service._attention_responses["camera"]["response"]["probe_durations"] == {"tilt": .48}


@pytest.mark.parametrize("change", ["job_id", "revision", "source_identity", "composition_digest", "artifact_id", "artifact_revision", "geometry_digest", "arrival_verified", "return_verified", "integer_boolean"])
def test_physical_gate_requires_exact_current_qualification(change):
    job = bound_job()
    assert not PanoramaService._attention_qualified(job)
    qualify(job)
    assert PanoramaService._attention_qualified(job)
    job["_attention_qualification"]["arrival_verified" if change == "integer_boolean" else change] = 1 if change == "integer_boolean" else None
    assert not PanoramaService._attention_qualified(job)


@pytest.mark.anyio
@pytest.mark.parametrize("change", [None, "qualification", "revision", "owner", "fence", "ready", "final_owner", "stopped", "invalid_binding", "command_budget"])
async def test_attention_service_uses_borrowed_lease_and_live_precision_without_presets(monkeypatch, change):
    job = bound_job()
    qualify(job)
    service = object.__new__(PanoramaService)
    service.jobs = {"job": job}
    service._save = lambda _: None
    service.reference_coordinator = SimpleNamespace(hold=hold)
    service.get_active = AsyncMock(return_value={"job": job.copy()})
    snapshot = {"active_lease": {"lease_id": "attention", "fence": 7, "owner_kind": "automation"},
        "automation_ready": True, "motion_epoch": 4}
    final = {**snapshot, "active_lease": snapshot["active_lease"].copy()}
    service.services = SimpleNamespace(call=AsyncMock(side_effect=[snapshot, final]))
    service._visual_operation_with_pinned_reference = AsyncMock(return_value=({}, {"verified": True, "target_ray": [0, 0, 1]}))
    monkeypatch.setattr(module, "map_ray_to_world", lambda *args: (0, 0))
    monkeypatch.setattr(module, "mapping_extrapolated", lambda *args: False)
    destination = {key: job[key] for key in ("camera_id", "source_id", "composition_id", "element_id", "revision")}
    destination.update(job_id="job", ray=[0, 0, 1])
    if change == "qualification":
        job.pop("_attention_qualification")
    if change == "revision":
        destination["revision"] = 3
    if change == "owner":
        snapshot["active_lease"]["owner_kind"] = "manual"
    if change == "fence":
        snapshot["active_lease"]["fence"] = 9
    if change == "ready":
        snapshot["automation_ready"] = False
    if change == "final_owner":
        final["active_lease"]["lease_id"] = "manual"
    if change == "stopped":
        job["stop_confirmed"] = False
    if change == "invalid_binding":
        destination["revision"] = True
    arguments = dict(destination=destination, lease_id="attention", fence=7, command_id="command", returning=True)
    if change == "command_budget":
        arguments["command_reservation"] = lambda: {"command": 1}
    if change and change != "command_budget":
        with pytest.raises(HTTPException):
            await service.navigate_attention(**arguments)
        if change not in {"final_owner", "stopped"}:
            service._visual_operation_with_pinned_reference.assert_not_awaited()
    else:
        result = await service.navigate_attention(**arguments)
        assert result["destination"] == destination and result["motion_epoch"] == 4
        assert job["_attention_navigation_result"]["command_id"] == "command"
        options = service._visual_operation_with_pinned_reference.await_args.kwargs
        expected = {"borrowed_control": {"lease_id": "attention", "fence": 7}, "maximum_error_pixels": 12,
                    "attention_command_id": "command"}
        if change == "command_budget":
            expected["command_reservation"] = arguments["command_reservation"]
        assert options == expected
        assert all(call.args[0] == "cameras.control.snapshot" and call.kwargs["refresh_physical"] is False for call in service.services.call.await_args_list)


@pytest.mark.anyio
@pytest.mark.parametrize("stolen", [False, True])
async def test_borrowed_camera_never_acquires_renews_or_releases_attention_lease(stolen):
    camera, _, _, services, _ = environment()
    services.active = {"lease_id": "attention", "fence": 7}
    camera.lease = services.active.copy()
    camera._borrowed_control = True
    if stolen:
        services.active["fence"] = 8
    if stolen:
        with pytest.raises(PanoramaCaptureError, match="control_lost"):
            await camera.acquire()
    else:
        assert await camera.acquire() == {"lease_id": "attention", "fence": 7}
        assert camera._renewal is None
    await camera.close()
    assert all(name not in {"cameras.control.acquire", "cameras.control.renew", "cameras.control.release"} for name, _ in services.calls)


@pytest.mark.parametrize("changes", [{"axis": "zoom"}, {"direction": 0}, {"direction": True},
    {"speed": True}, {"speed": .099}, {"speed": .201}, {"speed": float("nan")},
    {"duration_seconds": .241}, {"duration_seconds": .119}, {"duration_seconds": True}])
def test_velocity_probe_request_rejects_unsupported_axis_direction_and_speed(changes):
    with pytest.raises(ValueError):
        QualifyAttention(revision=2, home={"x": 0, "z": 0}, target={"x": 1, "z": 0},
            velocity_probe={"axis": "pan", "direction": -1, "speed": .2, **changes})


@pytest.mark.parametrize("speed", [.025, .05, .1, .2])
@pytest.mark.parametrize("duration", [.12, .24, .241, .6, .601, 1., 1.2, 1.201])
def test_velocity_probe_request_preserves_each_speed_envelope(duration, speed):
    body = dict(revision=2, home={"x": 0, "z": 0}, target={"x": 1, "z": 0},
        velocity_probe={"axis": "pan", "direction": 1, "speed": speed, "duration_seconds": duration})
    maximum = 1.2 if speed == .1 else .6 if speed < .1 else .24
    if duration > maximum:
        with pytest.raises(ValueError):
            QualifyAttention(**body)
    else:
        assert QualifyAttention(**body).velocity_probe.duration_seconds == duration


@pytest.mark.parametrize("budget", [0, -1, 65, True, 1.5, "8"])
def test_qualification_rejects_invalid_command_budget(budget):
    with pytest.raises(ValueError):
        QualifyAttention(revision=2, home={"x": 0, "z": 0}, target={"x": 1, "z": 0}, maximum_commands=budget)


@pytest.mark.parametrize("budget", [1, 16, 64])
def test_qualification_accepts_bounded_command_budget(budget):
    body = QualifyAttention(revision=2, home={"x": 0, "z": 0}, target={"x": 1, "z": 0}, maximum_commands=budget)
    assert body.maximum_commands == budget


@pytest.mark.anyio
@pytest.mark.parametrize("budget", [None, 16])
@pytest.mark.parametrize("probe_requested", [False, True, "missing", "mismatch", "unqualified"])
@pytest.mark.parametrize("failure", [None, "arrival", "return", "stop", "motion", "reference", "cancel",
    "inactive", "same_target", "pending_return", "pending_visual_return"])
async def test_supervised_round_trip_is_the_only_qualification_writer(failure, probe_requested, budget):
    job = bound_job()
    job["solution"] = {"type": "panorama_ray_plane_v1"}
    service = object.__new__(PanoramaService)
    service.jobs = {"job": job}
    service.busy = {}
    service.reference_coordinator = SimpleNamespace(hold=hold)
    service._authorize = lambda *args, **kwargs: None
    service._job = lambda *args: job
    service._current = AsyncMock()
    service.native_references = Mock(return_value=[])
    service.app = SimpleNamespace(state=SimpleNamespace(camera_source_panorama=SimpleNamespace(
        _context=AsyncMock(return_value=({}, {}, {"id": "wide", "enabled": True})))))
    service._save = lambda job: None
    service.get_active = AsyncMock(return_value={"job": None if failure == "inactive" else job})
    service._target = lambda job, point: {"ray": [point["x"], point["z"], 1]}
    stages = [{"stage": name, "evidence": {"verified": True, "kind": "visual_aim_verified",
        "commands": index, "measurement": {"center_error_pixels": 1}}}
        for index, name in enumerate(("home", "arrival", "return"))]
    if failure in {"arrival", "return"}:
        stages[1 if failure == "arrival" else 2]["evidence"]["measurement"]["center_error_pixels"] = 13
    if failure == "stop":
        job["stop_confirmed"] = False
    if failure == "motion":
        stages[2]["evidence"]["commands"] = 1
    if failure in {"pending_return", "pending_visual_return"}:
        job["_navigation_checkpoint"] = {
            "return" if failure == "pending_return" else "visual_original_ray": "preserve"}
    if failure == "reference":
        service._current.side_effect = [None, HTTPException(409, "reference changed")]
    probe = {"axis": "pan", "direction": -1, "speed": .2, "duration_seconds": .24}
    evidence = {"verified": True, "stages": stages}
    if probe_requested:
        evidence["velocity_probe"] = {**probe, "response_qualified": True}
    if probe_requested == "missing":
        evidence.pop("velocity_probe")
    elif probe_requested == "mismatch":
        evidence["velocity_probe"]["speed"] = .15
    elif probe_requested == "unqualified":
        evidence["velocity_probe"]["response_qualified"] = False
    service._visual_operation_with_pinned_reference = AsyncMock(return_value=("image", evidence))
    if failure == "cancel":
        import asyncio
        service._visual_operation_with_pinned_reference.side_effect = asyncio.CancelledError()
    body = QualifyAttention(revision=2, home={"x": 0, "z": 0},
        target={"x": 0 if failure == "same_target" else 1, "z": 0},
        **({"velocity_probe": probe} if probe_requested else {}),
        **({"maximum_commands": budget} if budget is not None else {}))
    if failure or probe_requested in {"missing", "mismatch", "unqualified"}:
        import asyncio
        with pytest.raises((HTTPException, asyncio.CancelledError)):
            await service.qualify_attention(None, "camera", "job", body)
        assert not service._attention_qualified(job)
        if failure in {"inactive", "same_target", "pending_return", "pending_visual_return"}:
            service._visual_operation_with_pinned_reference.assert_not_awaited()
        if failure in {"pending_return", "pending_visual_return"}:
            assert "preserve" in job["_navigation_checkpoint"].values()
    else:
        result = await service.qualify_attention(None, "camera", "job", body)
        assert result["qualified"] and service._attention_qualified(job)
        assert result["trial"]["stages"] == stages
        assert service._visual_operation_with_pinned_reference.await_args.kwargs == {
            "qualification_home": {"ray": [0., 0., 1]},
            "maximum_commands": budget if budget is not None else 64,
            **({"velocity_probe": probe} if probe_requested else {})}
        if probe_requested:
            assert result["trial"]["velocity_probe"] == evidence["velocity_probe"]


def subject_destination(job, *, published_at=1000., sequence=1, anchor=None, center=None):
    anchor = anchor or [0, 0, 1]
    center = center or [0, 1, 0]
    return {**{key: job[key] for key in ("camera_id", "source_id", "composition_id", "element_id", "revision")},
        "job_id": job["id"], "ray": anchor,
        "framing": {"camera_id": job["camera_id"], "source_id": job["source_id"],
            "capture_instance": "decoder", "generation": 1, "sequence": sequence, "published_at": published_at,
            "source_width": 201, "source_height": 101, "bbox01": [.4, .1, .6, .5], "boundary_contact": False,
            "panorama": {"job_id": job["id"], "revision": job["revision"], "composition_id": job["composition_id"],
                "source_artifact_id": "artifact", "geometry_digest": "geometry",
                "center_ray": center, "corner_rays": [[0, .8, .6], [.6, .8, 0], [0, .8, -.6], [-.6, .8, 0]]}}}


def framing_service(monkeypatch):
    import numpy as np
    job = bound_job()
    qualify(job)
    service = object.__new__(PanoramaService)
    service.jobs = {"job": job}
    service._save = lambda _: None
    service.reference_coordinator = SimpleNamespace(hold=hold)
    service.get_active = AsyncMock(return_value={"job": {**job, "permissions": {"aim_enabled": True}}})
    service.reference_localizer = AsyncMock(return_value=SimpleNamespace(
        target_reference=Mock(return_value={"id": "reference"}), coverage_mask=np.ones((40, 80), dtype=np.uint8)))
    snapshot = {"active_lease": {"lease_id": "attention", "fence": 7, "owner_kind": "automation"},
        "automation_ready": True, "motion_epoch": 4}
    service.services = SimpleNamespace(call=AsyncMock(return_value=snapshot))
    service._visual_operation_with_pinned_reference = AsyncMock()
    ground = Mock(return_value=(0, 0))
    monkeypatch.setattr(module, "map_ray_to_world", ground)
    monkeypatch.setattr(module, "map_world_to_ray", lambda *args: [0, 0, 1])
    monkeypatch.setattr(module, "mapping_extrapolated", lambda *args: False)
    monkeypatch.setattr(module.time, "time", lambda: 1000.5)
    monkeypatch.setattr(module.time, "monotonic", lambda: 50.)
    return service, job, ground


def group_destination(job):
    from copy import deepcopy
    import numpy as np
    destination = subject_destination(job)
    first = destination.pop("framing")
    second = deepcopy(first)
    second.update(sequence=2, published_at=1000.2)
    angle = .2
    rotation = np.array([[np.cos(angle), -np.sin(angle), 0], [np.sin(angle), np.cos(angle), 0], [0, 0, 1]])
    second["panorama"]["corner_rays"] = [(rotation @ ray).tolist() for ray in second["panorama"]["corner_rays"]]
    second["panorama"]["center_ray"] = (rotation @ second["panorama"]["center_ray"]).tolist()
    destination["group_framing"] = {"members": {"person": first, "vehicle": second}}
    return destination


@pytest.mark.anyio
@pytest.mark.parametrize("failure", [None, "busy", "unqualified", "discovery", "cancel", "changed", "became_busy"])
async def test_passive_attention_preparation_never_acquires_or_captures(monkeypatch, tmp_path, failure):
    service, job, _ = framing_service(monkeypatch)
    camera = SimpleNamespace(discover=AsyncMock(), close=AsyncMock(), acquire=AsyncMock(), frame=AsyncMock())
    service.camera_factory = Mock(return_value=camera)
    service.root, service.busy, service._attention_metadata = tmp_path, {}, {}
    service._current = AsyncMock()
    service.native_references = Mock(return_value=[])
    service.app = SimpleNamespace(state=SimpleNamespace(camera_source_panorama=SimpleNamespace(
        _context=AsyncMock(return_value=({}, {}, {"id": "wide", "enabled": True})))))
    if failure == "busy":
        service.busy["camera"] = "navigation"
    if failure == "unqualified":
        job.pop("_attention_qualification")
    async def discover():
        if failure == "cancel":
            raise module.asyncio.CancelledError()
        if failure == "discovery":
            raise PanoramaCaptureError("camera_discovery_failed")
        if failure == "changed":
            job["revision"] += 1
        if failure == "became_busy":
            service.busy["camera"] = "navigation"
    camera.discover.side_effect = discover
    operation = service.prepare_attention(camera_id="camera", source_id="wide",
        composition_id="yard", element_id="element")
    if failure in {"cancel", "discovery"}:
        with pytest.raises(module.asyncio.CancelledError if failure == "cancel" else PanoramaCaptureError):
            await operation
    else:
        assert (await operation)["prepared"] is (failure is None)
    camera.acquire.assert_not_awaited()
    camera.frame.assert_not_awaited()
    if failure in {"busy", "unqualified"}:
        service.camera_factory.assert_not_called()
    else:
        camera.close.assert_awaited_once()
    assert bool(service._attention_metadata) is (failure is None)
    if failure is None:
        assert "control" not in service._attention_metadata["camera"]["binding"]


@pytest.mark.anyio
async def test_entry_timing_preserves_waits_when_target_expires_before_navigation(monkeypatch):
    from copy import deepcopy
    service, job, _ = framing_service(monkeypatch)
    clock = [50.]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    @asynccontextmanager
    async def delayed_hold(*args):
        clock[0] += .1
        yield
    async def mapping(**kwargs):
        clock[0] += .2
        return {"job": job}
    async def localizer(*args):
        clock[0] += .3
        return service.reference_localizer.return_value
    async def control(*args, **kwargs):
        clock[0] += .4
        return service.services.call.return_value
    service.reference_coordinator.hold = delayed_hold
    service.get_active.side_effect = mapping
    service.reference_localizer.side_effect = localizer
    service.services.call.side_effect = control
    saved = []
    service._save = lambda value: saved.append(deepcopy(value))
    job["_attention_entry_history"] = [{"old": index} for index in range(8)]
    with pytest.raises(PanoramaCaptureError, match="following_observation_expired"):
        await service.navigate_attention(destination=subject_destination(job, published_at=995.),
            lease_id="attention", fence=7, command_id="expired")
    service._visual_operation_with_pinned_reference.assert_not_awaited()
    history = saved[-1]["_attention_entry_history"]
    assert len(history) == 8 and history[0] == {"old": 1}
    assert history[-1]["command_id"] == "expired"
    assert history[-1]["last_stage"] == "control_checked"
    assert history[-1]["elapsed_ms"] == pytest.approx({
        "reference_acquired": 100, "mapping_resolved": 300,
        "localizer_ready": 600, "control_checked": 1000})


@pytest.mark.anyio
async def test_temporal_group_drives_angular_navigation_and_checks_oldest_member_between_pulses(monkeypatch):
    from copy import deepcopy
    from toposync_ext_cameras.panorama_navigation import group_framing_rays
    from toposync_ext_cameras.panorama_capture import PanoramaCaptureError
    service, job, ground = framing_service(monkeypatch)
    destination = group_destination(job)
    estimate = destination["group_framing"]
    resolved = await service.resolve_target(camera_id="camera", source_id="wide", composition_id="yard", element_id="element",
        target={"world_envelope": {"center": {"x": 0, "z": 0}, "radius_meters": 1, "member_count": 2}, "group_framing": estimate})
    assert resolved["target"]["group_framing"] == estimate
    updated = deepcopy(destination)
    updated["group_framing"]["members"]["vehicle"].update(sequence=3, published_at=1000.4)
    elapsed = [0.]
    monkeypatch.setattr(module.time, "monotonic", lambda: 50.+elapsed[0])
    async def aim(request, current, target, **options):
        assert target["ray"] == pytest.approx(group_framing_rays(estimate)[0])
        assert options["target_provider"]() == pytest.approx(target["ray"])
        assert options["target_observation_provider"]() is None, "One changing member cannot imply group velocity"
        elapsed[0] = .6
        with pytest.raises(PanoramaCaptureError, match="following_observation_expired"):
            options["target_provider"]()
        elapsed[0] = 0.
        return {}, {"target_ray": target["ray"], "verified": True}
    service._visual_operation_with_pinned_reference.side_effect = aim
    result = await service.navigate_attention(destination=destination, lease_id="attention", fence=7,
        command_id="command", follow_target_updates=True, target_provider=lambda: updated, observation_timeout_seconds=1.)
    assert result["destination"]["group_framing"] == updated["group_framing"]
    assert result["evidence"]["framing_projection"] is None
    projected = result["evidence"]["group_framing_projection"]
    assert projected["kind"] == "projected_member_history" and projected["subject_visibility_verified"] is False
    assert set(projected["members"]) == {"person", "vehicle"}
    assert all(list(call.args[1]) == [0, 0, 1] for call in ground.call_args_list)


@pytest.mark.anyio
@pytest.mark.parametrize("failure", ["stale", "future", "epoch", "source", "empty", "hemisphere", "coverage", "return", "dual"])
async def test_temporal_group_rejects_unqualified_members_before_navigation(monkeypatch, failure):
    from toposync_ext_cameras.panorama_capture import PanoramaCaptureError
    service, job, _ = framing_service(monkeypatch)
    destination = group_destination(job)
    members = destination["group_framing"]["members"]
    first = members["person"]
    if failure == "stale":
        first["published_at"] = 998.
    elif failure == "future":
        first["published_at"] = 1001.
    elif failure == "epoch":
        first["generation"] = 2
    elif failure == "source":
        first["source_id"] = "zoom"
    elif failure == "empty":
        members.clear()
    elif failure == "hemisphere":
        members["vehicle"]["panorama"]["corner_rays"] = [[-v for v in ray] for ray in first["panorama"]["corner_rays"]]
    elif failure == "coverage":
        service.reference_localizer.return_value.coverage_mask[:] = 0
    elif failure == "dual":
        destination["framing"] = first
    with pytest.raises((HTTPException, PanoramaCaptureError)):
        await service.navigate_attention(destination=destination, lease_id="attention", fence=7,
            command_id="command", returning=failure == "return")
    service._visual_operation_with_pinned_reference.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("change", ["missing", "rewind", "mutation", "loss"])
async def test_temporal_group_updates_keep_every_member_and_its_capture_order(monkeypatch, change):
    from copy import deepcopy
    from toposync_ext_cameras.panorama_capture import PanoramaCaptureError
    service, job, _ = framing_service(monkeypatch)
    destination = group_destination(job)
    updated = deepcopy(destination)
    member = updated["group_framing"]["members"]["vehicle"]
    if change == "missing":
        updated["group_framing"]["members"].pop("vehicle")
    elif change == "rewind":
        member["sequence"] = 1
    elif change == "mutation":
        member["panorama"]["center_ray"] = [1., 0., 0.]
    else:
        updated.pop("group_framing")
    async def aim(request, current, target, **options):
        options["target_provider"]()
    service._visual_operation_with_pinned_reference.side_effect = aim
    with pytest.raises(PanoramaCaptureError, match="following_observation_expired"):
        await service.navigate_attention(destination=destination, lease_id="attention", fence=7,
            command_id="command", follow_target_updates=True, target_provider=lambda: updated)


@pytest.mark.anyio
@pytest.mark.parametrize("initial_expired", [False, True])
async def test_subject_center_drives_navigation_without_moving_world_anchor(monkeypatch, initial_expired):
    service, job, ground = framing_service(monkeypatch)
    destination = subject_destination(job, published_at=995. if initial_expired else 1000.)
    resolved = await service.resolve_target(camera_id="camera", source_id="wide", composition_id="yard",
        element_id="element", target={"world_anchor": {"x": 0, "z": 0}, "framing": destination["framing"]})
    assert resolved["target"] == {"ray": [0, 0, 1], "framing": destination["framing"]}
    updated = subject_destination(job, sequence=2, published_at=1000.2, anchor=[.6, 0, .8], center=[.6, .8, 0])

    async def aim(request, current, target, **options):
        assert target == {"ray": [.6, .8, 0]}, "Start from the current subject center after preparation"
        assert options["target_provider"]() == [.6, .8, 0]
        observation = options["target_observation_provider"]()
        assert observation["scope"] == ["camera", "wide", "job", 2, "artifact", "geometry"]
        assert observation["sequence"] == 2 and observation["observed_monotonic"] == pytest.approx(49.7)
        return {}, {"target_ray": [.6, .8, 0], "verified": True}

    service._visual_operation_with_pinned_reference.side_effect = aim
    result = await service.navigate_attention(destination=destination, lease_id="attention", fence=7,
        command_id="command", follow_target_updates=True, target_provider=lambda: updated)
    assert result["destination"] == updated
    assert result["destination"]["ray"] == [.6, 0, .8], "Keep the actual world anchor in returned destination"
    assert result["evidence"]["framing_projection"] == {"kind": "projected_observed_corners",
        "subject_visibility_verified": False, "physical_capture_verified": False, "status": "geometry_unavailable"}
    assert destination["ray"] == [0, 0, 1]
    assert all(list(call.args[1]) in [[0, 0, 1], [.6, 0, .8]] for call in ground.call_args_list)
    assert len(service.reference_localizer.return_value.target_reference.call_args_list) >= 10


@pytest.mark.anyio
@pytest.mark.parametrize("failure", ["camera", "source", "job", "revision", "artifact", "geometry", "composition",
    "nan_ray", "non_unit", "missing_corner", "null", "frame", "timestamp", "stale", "future", "coverage", "hole", "missing_coverage", "ground", "return"])
async def test_invalid_subject_observation_never_reaches_motion(monkeypatch, failure):
    service, job, _ = framing_service(monkeypatch)
    destination = subject_destination(job)
    framing = destination["framing"]
    if failure in {"camera", "source"}:
        framing[failure + "_id"] = "other"
    elif failure in {"job", "revision", "artifact", "geometry", "composition"}:
        key = {"job": "job_id", "artifact": "source_artifact_id", "geometry": "geometry_digest",
            "composition": "composition_id"}.get(failure, failure)
        framing["panorama"][key] = True if failure == "revision" else "other"
    elif failure in {"nan_ray", "non_unit"}:
        framing["panorama"]["center_ray"] = [float("nan") if failure == "nan_ray" else 2, 0, 0]
    elif failure == "missing_corner":
        framing["panorama"]["corner_rays"].pop()
    elif failure == "null":
        framing["panorama"] = None
    elif failure == "frame":
        framing["sequence"] = True
    elif failure == "timestamp":
        framing["published_at"] = float("nan")
    elif failure in {"stale", "future"}:
        framing["published_at"] = 998 if failure == "stale" else 1001
    elif failure == "coverage":
        service.reference_localizer.return_value.target_reference.side_effect = [{}, {}, None]
    elif failure == "hole":
        service.reference_localizer.return_value.coverage_mask[:] = 0
    elif failure == "missing_coverage":
        service.reference_localizer.return_value.coverage_mask = None
    elif failure == "ground":
        monkeypatch.setattr(module, "mapping_extrapolated", lambda *args: True)
    with pytest.raises((HTTPException, PanoramaCaptureError)):
        await service.navigate_attention(destination=destination, lease_id="attention", fence=7,
            command_id="command", returning=failure == "return")
    service._visual_operation_with_pinned_reference.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("failure", ["expired", "epoch", "sequence", "timestamp", "same_frame_changed", "lost", "reference", "wrong_arrival"])
async def test_following_subject_is_rechecked_before_commands_and_arrival(monkeypatch, failure):
    import copy
    service, job, _ = framing_service(monkeypatch)
    destination = subject_destination(job)
    updated = copy.deepcopy(destination)
    if failure == "epoch":
        updated["framing"]["generation"] = 2
    elif failure == "sequence":
        destination["framing"]["sequence"] = 2
    elif failure == "timestamp":
        updated["framing"]["sequence"] = 2
    elif failure == "same_frame_changed":
        updated["framing"]["panorama"]["center_ray"] = [1, 0, 0]
    elif failure == "lost":
        updated.pop("framing")
    elif failure == "reference":
        updated["revision"] = 4

    async def aim(request, current, target, **options):
        if failure == "expired":
            monkeypatch.setattr(module.time, "monotonic", lambda: 52.)
            monkeypatch.setattr(module.time, "time", lambda: 900.)  # Wall clock rollback cannot extend validity.
        options["target_provider"]()
        return {}, {"target_ray": [0, 0, 1] if failure == "wrong_arrival" else [0, 1, 0]}

    service._visual_operation_with_pinned_reference.side_effect = aim
    with pytest.raises((HTTPException, PanoramaCaptureError)):
        await service.navigate_attention(destination=destination, lease_id="attention", fence=7,
            command_id="command", follow_target_updates=True, target_provider=lambda: updated)
    assert "_attention_navigation_result" not in job


@pytest.mark.anyio
@pytest.mark.parametrize('initial,pending', [(True, True), (False, True), (True, False)])
@pytest.mark.parametrize('verify_only', [False, True])
async def test_return_route_admits_pending_cleanup_only_with_original_image(initial, pending, verify_only):
    from toposync_ext_cameras.panorama import Revision
    job = bound_job()
    job['_navigation_checkpoint'] = {
        **({'initial_path': 'initial-reference.jpg'} if initial else {}),
        **({'pending_returns': [{'kind': 'pending_preset'}]} if pending else {}),
    }
    service = object.__new__(PanoramaService)
    service._authorize = Mock()
    service._job = Mock(return_value=job)
    service._current = AsyncMock()
    service.native_references = Mock(return_value=[])
    service.app = SimpleNamespace(state=SimpleNamespace(camera_source_panorama=SimpleNamespace(
        _context=AsyncMock(return_value=({}, {}, {"id": "wide", "enabled": True})))))
    service._public = AsyncMock(return_value={})
    service._visual_operation = AsyncMock(return_value=('verified.jpg', {}))
    operation = service.return_framing(None, 'camera', job['id'], Revision(revision=job['revision']), verify_only=verify_only)
    if initial and pending:
        assert (await operation)['aim_image_url'] == 'verified.jpg'
        service._visual_operation.assert_awaited_once_with(None, job, None,
            **({'verify_return_only': True} if verify_only else {}))
    else:
        with pytest.raises(HTTPException) as failure:
            await operation
        assert failure.value.detail['code'] == 'return_reference_unavailable'
        service._visual_operation.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize('outcome', ['native', 'visual', 'command_budget', 'arrival_failure', 'restore_failure', 'cleanup_failure', 'visual_mismatch', 'cancel',
    'prepared_reference', 'reference_binding_failed', 'reference_arrival_failed', 'reference_not_selected',
    'velocity', 'velocity_failure', 'velocity_default', 'velocity_default_failure', 'velocity_default_long', 'velocity_default_long_failure', 'velocity_slow', 'velocity_slow_failure', 'pending_cleanup', 'pending_visual_mismatch', 'pending_cleanup_failure',
    'pending_cleanup_partial', 'pending_initial_missing', 'contextual_visual', 'contextual_pending', 'contextual_rejected', 'verify_only_accepted', 'verify_only_rejected', 'verify_only_missing', 'verify_only_no_preset'])
async def test_qualification_preserves_starting_view_until_verified_recovery(monkeypatch, tmp_path, outcome):
    import asyncio
    import copy
    import numpy as np
    from toposync_ext_cameras import panorama_scan, panorama_navigation

    job = bound_job()
    frame = {'image': np.zeros((16, 16, 3), dtype=np.uint8), 'capture_evidence': {'sequence': 1}}
    camera = SimpleNamespace(discover=AsyncMock(return_value={}), acquire=AsyncMock(),
        position=AsyncMock(return_value={}), close=AsyncMock(), remove_return=AsyncMock())
    scanner = SimpleNamespace(acquired=False, physical_state='stopped', last_frame=frame,
        saved_return=None, checkpoint={}, _stop=AsyncMock(return_value=True),
        _reference_window=AsyncMock(return_value=frame), _private_image=lambda path: frame['image'])
    pending_cleanup = outcome.startswith('pending_') or outcome == 'contextual_pending'
    verify_only = outcome.startswith('verify_only_')
    if verify_only:
        scanner.saved_return = None if outcome == 'verify_only_no_preset' else {'kind':'preset','token':'owned'}
        scanner.checkpoint = {'initial_path':'initial-reference.jpg','visual_original_ray':[1,0,0]}
        if outcome == 'verify_only_missing':
            scanner.checkpoint.pop('initial_path')
        job['_navigation_checkpoint'] = scanner.checkpoint
        scanner.directory = tmp_path
        scanner._validate_return = panorama_scan._Scan._validate_return.__get__(scanner)

    pending = {'kind': 'pending_preset', 'role': 'original', 'owner_id': job['id']}
    if pending_cleanup:
        scanner.checkpoint = {'initial_path': 'initial-reference.jpg', 'pending_returns': [pending.copy()]}
        if outcome == 'pending_initial_missing':
            scanner.checkpoint.pop('initial_path')
        if outcome == 'pending_cleanup_partial':
            scanner.checkpoint['pending_returns'].append({**pending, 'role': 'work'})
        if outcome == 'contextual_pending':
            scanner.checkpoint['visual_original_ray'] = [1, 0, 0]
        job['_navigation_checkpoint'] = scanner.checkpoint
    persisted = []

    async def persist():
        scanner.checkpoint['return'] = copy.deepcopy(scanner.saved_return)
        persisted.append(copy.deepcopy(scanner.checkpoint))

    async def save_original():
        assert scanner.checkpoint['initial_path']
        if outcome in {'visual', 'visual_mismatch', 'contextual_visual', 'contextual_rejected'}:
            return False
        scanner.saved_return = {'kind': 'preset', 'token': 'owned'}
        await persist()
        return True

    async def restore(**kwargs):
        if outcome == 'restore_failure':
            raise PanoramaCaptureError('return_framing_unconfirmed')
        scanner.physical_state = 'restored'

    async def stop():
        scanner.physical_state = 'stopped'

    scanner._persist = AsyncMock(side_effect=persist)
    scanner._save_original_destination = AsyncMock(side_effect=save_original)
    scanner._restore = AsyncMock(side_effect=restore)
    scanner._confirm_stop = AsyncMock(side_effect=stop)
    navigator = SimpleNamespace(commands=0, response={}, return_probe_direction=AsyncMock(return_value=-1),
        observed_probe_directions=Mock(return_value=[]))
    destinations = []

    async def aim(ray, **kwargs):
        # Recovery is durable before even the first qualification movement.
        assert any(item.get('initial_path') and item.get('visual_original_ray') for item in persisted)
        if outcome == 'command_budget' and navigator.commands >= 2:
            raise PanoramaCaptureError('visual_arrival_unconfirmed')
        destinations.append(ray)
        navigator.commands += 1
        if len(destinations) == 2:
            if outcome == 'arrival_failure':
                raise PanoramaCaptureError('visual_response_unavailable')
            if outcome == 'cancel':
                raise asyncio.CancelledError()
        result = {'verified': True, 'kind': 'visual_aim_verified', 'commands': navigator.commands,
            'measurement': {'center_error_pixels': 1}}
        if 'long' in outcome:
            if len(destinations) == 3:
                assert kwargs['velocity_probe'] == probe
                result['velocity_probe'] = await navigator.qualify_velocity(**kwargs['velocity_probe'])
            else:
                assert 'velocity_probe' not in kwargs
        else:
            assert 'velocity_probe' not in kwargs
        return result

    navigator.aim = AsyncMock(side_effect=aim)
    probe = {'axis': 'pan', 'direction': -1, 'speed': .2, 'duration_seconds': .24}
    if outcome.startswith('velocity_default'):
        probe.update(speed=.1, duration_seconds=1.2 if 'long' in outcome else .6)

    if outcome.startswith('velocity_slow'):
        probe.update(speed=.05, duration_seconds=.6)

    async def qualify_velocity(**values):
        assert values == probe
        assert len(destinations) == (3 if probe['speed'] == .1 else 2)
        scanner._restore.assert_not_awaited()
        if outcome.endswith('_failure'):
            raise PanoramaCaptureError('visual_response_unavailable')
        return {**probe, 'response_qualified': True}

    navigator.qualify_velocity = AsyncMock(side_effect=qualify_velocity)
    reference = {'destination': {'kind': 'preset', 'token': 'panorama-reference'}}
    reference_outcomes = {'prepared_reference', 'reference_binding_failed', 'reference_arrival_failed', 'reference_not_selected'}
    navigator.locate = AsyncMock(return_value={'rotation_matrix': np.eye(3).tolist()})
    navigator.approach_reference = AsyncMock()
    camera.bind_reference_destination = AsyncMock()
    if outcome == 'reference_binding_failed':
        camera.bind_reference_destination.side_effect = PanoramaCaptureError('return_binding_changed')
    if outcome == 'reference_arrival_failed':
        navigator.approach_reference.side_effect = PanoramaCaptureError('visual_native_reference_unconfirmed')
    selector = Mock(return_value=None if outcome == 'reference_not_selected' else reference)
    monkeypatch.setattr(panorama_navigation, 'select_direct_native_reference', selector)
    if outcome == 'reference_not_selected':
        monkeypatch.setattr(panorama_navigation, 'select_native_reference', Mock(return_value=None))
    if outcome in {'cleanup_failure', 'pending_cleanup_failure'}:
        camera.remove_return.side_effect = PanoramaCaptureError('return_cleanup_unconfirmed')
    if outcome == 'pending_cleanup_partial':
        camera.remove_return.side_effect = [None, PanoramaCaptureError('return_cleanup_unconfirmed')]
    monkeypatch.setattr(panorama_scan, '_Scan', lambda *args: scanner)
    monkeypatch.setattr(panorama_scan, '_write_image', lambda *args: None)
    monkeypatch.setattr(panorama_scan, '_match', lambda *args: {
        'verified': True, 'overlap': .99, 'displacement': 13 if outcome in {'visual_mismatch', 'pending_visual_mismatch', 'verify_only_rejected'} else 1})
    navigator_factory = Mock(return_value=navigator)
    monkeypatch.setattr(panorama_navigation, 'VisualNavigator', navigator_factory)
    service = object.__new__(PanoramaService)
    service.root, service.services = tmp_path, SimpleNamespace()
    service.camera_factory = lambda **kwargs: camera
    service._reserve = AsyncMock()
    service._navigation_scanners, service.busy, service.cancelled = {}, {}, set()
    service._attention_responses, service._attention_metadata = {}, {}
    service._save = lambda job: None
    service._current = AsyncMock()
    service.native_references = Mock(return_value=[])
    service.app = SimpleNamespace(state=SimpleNamespace(camera_source_panorama=SimpleNamespace(
        _context=AsyncMock(return_value=({}, {}, {"id": "wide", "enabled": True})))))
    service.localize_frame = AsyncMock(return_value={'status': 'localized', 'rotation_matrix': np.eye(3).tolist()})
    service._localizers = {('artifact', 'geometry'): SimpleNamespace(lens={}, model_digest='a' * 64)}
    navigator.localizer = service._localizers[('artifact', 'geometry')]
    service.native_references = Mock(return_value=[reference] if outcome in reference_outcomes else [])
    service.invalidate_native_reference = Mock()
    service._image_write = lambda *args: None
    service._image_url = lambda job, name: name
    service.reference_localizer = AsyncMock(return_value=SimpleNamespace(compare_reference=Mock(
        return_value={'verified': False, 'code': 'contextual_matching_unavailable'})))
    if outcome.startswith('contextual_'):
        monkeypatch.setattr(panorama_scan, '_match', lambda *args: {
            'verified': False, 'code': 'insufficient_correspondences'})
        comparator = Mock(return_value={'verified': outcome != 'contextual_rejected',
            'overlap': .99, 'displacement': 1, 'code': 'calibrated_correspondences_unqualified'})
        service.reference_localizer = AsyncMock(return_value=SimpleNamespace(compare_reference=comparator))

    if verify_only:
        operation = service._visual_operation_with_pinned_reference(None, job, None, verify_return_only=True)
        if outcome in {'verify_only_accepted', 'verify_only_no_preset'}:
            _, evidence = await operation
            assert evidence['verified'] is True and not job['navigation']['can_return']
            assert 'initial_path' not in scanner.checkpoint
        else:
            with pytest.raises(HTTPException):
                await operation
            if outcome != 'verify_only_missing':
                assert scanner.checkpoint['initial_path']
            camera.remove_return.assert_not_awaited()
        navigator.aim.assert_not_awaited()
        scanner._restore.assert_not_awaited()
        camera.close.assert_awaited_once()
        assert job['stop_confirmed'] is True
        return
    if pending_cleanup:
        operation = service._visual_operation_with_pinned_reference(None, job, None)
        if outcome in {'pending_cleanup', 'contextual_pending'}:
            _, evidence = await operation
            assert evidence['verified'] is True
            assert not scanner.checkpoint['pending_returns']
            assert 'initial_path' not in scanner.checkpoint
            assert job['navigation']['can_return'] is False
            camera.remove_return.assert_awaited_once_with(pending)
        else:
            with pytest.raises(HTTPException):
                await operation
            assert scanner.checkpoint['pending_returns']
            if outcome == 'pending_cleanup_partial':
                assert scanner.checkpoint['pending_returns'] == [{**pending, 'role': 'work'}]
                assert persisted[-1]['pending_returns'] == [{**pending, 'role': 'work'}]
            elif outcome in {'pending_visual_mismatch', 'pending_initial_missing'}:
                camera.remove_return.assert_not_awaited()
            assert job['navigation']['can_return'] is (outcome != 'pending_initial_missing')
        if outcome == 'contextual_pending':
            service.reference_localizer.assert_awaited_once_with('camera', 'wide', job['source_panorama'])
            comparator.assert_called_once_with(frame['image'], frame['image'])
        navigator.aim.assert_not_awaited()
        scanner._restore.assert_not_awaited()
        camera.close.assert_awaited_once()
        assert job['stop_confirmed'] is True
        return
    operation = service._visual_operation_with_pinned_reference(None, job,
        {'ray': [0, 0, 1]}, qualification_home={'ray': [0, 1, 0]},
        **({'maximum_commands': 2} if outcome == 'command_budget' else {}),
        **({'velocity_probe': probe} if outcome.startswith('velocity') else {}))
    if outcome in {'native', 'visual', 'prepared_reference', 'reference_not_selected', 'velocity', 'velocity_default', 'velocity_default_long', 'velocity_slow', 'contextual_visual'}:
        _, evidence = await operation
        assert [stage['stage'] for stage in evidence['stages']] == ['home', 'arrival', 'return']
        assert job['navigation']['physical_state'] == 'restored'
        assert not job['navigation']['can_return']
        assert not scanner.saved_return and 'initial_path' not in scanner.checkpoint
        if outcome in {'velocity', 'velocity_default', 'velocity_default_long', 'velocity_slow'}:
            navigator.qualify_velocity.assert_awaited_once_with(**probe)
            assert evidence['velocity_probe']['response_qualified'] is True
            assert job['_attention_trial']['velocity_probe'] == evidence['velocity_probe']
        if outcome in {'visual', 'contextual_visual'}:
            assert destinations[-1] == [1, 0, 0]
            camera.remove_return.assert_not_awaited()
        else:
            scanner._restore.assert_awaited_once_with(maximum_error_pixels=12,
                direction_provider=navigator.return_probe_direction)
            camera.remove_return.assert_awaited_once_with({'kind': 'preset', 'token': 'owned'})
    else:
        with pytest.raises(asyncio.CancelledError if outcome == 'cancel' else HTTPException):
            await operation
        assert job['navigation']['can_return']
        assert scanner.checkpoint['initial_path']
        assert scanner.checkpoint['visual_original_ray'] == [1, 0, 0]
        if outcome not in {'visual_mismatch', 'contextual_rejected'}:
            assert scanner.checkpoint['return'] == {'kind': 'preset', 'token': 'owned'}
    if outcome in {'contextual_visual', 'contextual_rejected'}:
        service.reference_localizer.assert_awaited_once_with('camera', 'wide', job['source_panorama'])
        comparator.assert_called_once_with(frame['image'], frame['image'])
    assert job['stop_confirmed'] is True
    camera.close.assert_awaited_once()
    if outcome == 'command_budget':
        navigator_factory.assert_called_once()
        assert navigator_factory.call_args.kwargs == {'maximum_commands': 2}
        assert navigator.commands == 2 and len(destinations) == 2
        scanner._restore.assert_not_awaited()
    if outcome == 'prepared_reference':
        assert navigator.approach_reference.await_count == 3
        assert camera.bind_reference_destination.await_count == 3
        assert [call.kwargs['maximum_error_pixels'] for call in navigator.aim.await_args_list] == [12, 12, 12]
        service.native_references.assert_called_with('camera', 'wide', job['source_panorama'],
            source={'id': 'wide', 'enabled': True})
    elif outcome in {'reference_binding_failed', 'reference_arrival_failed'}:
        navigator.aim.assert_not_awaited()
        camera.remove_return.assert_not_awaited()
        assert navigator.approach_reference.await_count == (outcome == 'reference_arrival_failed')
    else:
        navigator.approach_reference.assert_not_awaited()
    if outcome == 'reference_arrival_failed':
        service.invalidate_native_reference.assert_called_once_with(reference, 'visual_native_reference_unconfirmed')
    else:
        service.invalidate_native_reference.assert_not_called()


@pytest.mark.anyio
async def test_attention_progress_keeps_pinned_binding_and_does_not_replace_terminal_result(monkeypatch):
    service, job, _ = framing_service(monkeypatch)
    destination = group_destination(job)
    events = []
    async def aim(request, current, target, **options):
        evidence = {"kind": "visual_following_progress", "arrival_verified": False,
            "stop_confirmed": False, "subject_visibility_verified": False,
            "target_ray": options["target_provider"](), "measurement": {"center_error_pixels": 2.}}
        options["following_observer"](evidence)
        assert len(events) == 1
        return {}, {"target_ray": evidence["target_ray"], "verified": True}
    service._visual_operation_with_pinned_reference.side_effect = aim
    result = await service.navigate_attention(destination=destination, lease_id="attention", fence=7,
        command_id="command", follow_target_updates=True, target_provider=lambda: destination, progress_observer=events.append)
    assert events[0]["command_id"] == "command" and events[0]["lease_id"] == "attention" and events[0]["fence"] == 7
    assert events[0]["destination"] == destination
    assert events[0]["evidence"]["arrival_verified"] is False
    assert result["stop_confirmed"] is True


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["missing", "fresh", "expired", "future", "binding", "short", "axis", "home", "unqualified", "fast", "slow", "nan", "trial_failed", "capacity_expired", "capacity_missing", "one_direction", "other_direction_axis", "legacy_directions"])
async def test_response_readiness_is_passive_bound_and_never_renews_expiry(monkeypatch, case):
    from copy import deepcopy
    service, job, _ = framing_service(monkeypatch)
    service._map_validated = lambda _: True
    job["_attention_trial"] = {"status": "verified", "stages": [
        {"stage": "return", "target": {"ray": [0, 0, 1]}}], "velocity_probe": {
        "axis": "pan", "direction": 1, "speed": .1, "duration_seconds": .6,
        "response_qualified": True, "following_pulse_limit_seconds": 1.2}}
    cached = {"job_binding": {key: deepcopy(job.get(key)) for key in
        ("id", "revision", "source_id", "_source_digest", "_composition_digest", "source_panorama")},
        "observed_monotonic": 49., "bidirectional_axes": ["pan"],
        "response": {"response": {"pan": [.2, 0]}, "pulse_limits": {"pan": 1.2},
            "pulse_capacity": {"pan": {"observed_monotonic": 49.}}}}
    service._attention_responses = {"camera": cached}
    if case == "one_direction":
        cached["bidirectional_axes"] = []
    if case == "other_direction_axis":
        cached["bidirectional_axes"] = ["tilt"]
    if case == "legacy_directions":
        cached.pop("bidirectional_axes")
    if case == "capacity_expired":
        cached["response"]["pulse_capacity"]["pan"]["observed_monotonic"] = -251.
    if case == "capacity_missing":
        cached["response"].pop("pulse_capacity")
    if case == "missing":
        service._attention_responses.clear()
    if case == "expired":
        cached["observed_monotonic"] = -251.
    if case == "future":
        cached["observed_monotonic"] = 51.
    if case == "binding":
        cached["job_binding"]["revision"] = 1
    if case == "short":
        cached["response"]["pulse_limits"]["pan"] = .6
    if case == "axis":
        cached["response"]["response"].clear()
    if case == "home":
        job["_attention_trial"]["stages"][0]["target"]["ray"] = [1, 0, 0]
    if case == "unqualified":
        job.pop("_attention_qualification")
    if case == "fast":
        job["_attention_trial"]["velocity_probe"]["speed"] = .2
    if case == "slow":
        job["_attention_trial"]["velocity_probe"]["speed"] = .05
    if case == "nan":
        job["_attention_trial"]["velocity_probe"]["following_pulse_limit_seconds"] = float("nan")
    if case == "trial_failed":
        job["_attention_trial"]["status"] = "failed"
    before = deepcopy(service._attention_responses)
    result = await service.attention_response_status(camera_id="camera", source_id="wide",
        composition_id="yard", element_id="element", home_target={"x": 0, "z": 0})
    supported = case not in {"home", "unqualified", "fast", "slow", "nan", "trial_failed"}
    assert result["supported"] is supported
    assert result["preparation_required"] is (supported and case != "fresh")
    assert service._attention_responses == before
    service.services.call.assert_not_awaited()
    service._visual_operation_with_pinned_reference.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["success", "no_probe", "wrong_home", "moving_target", "not_returning", "lost_lease"])
async def test_response_preparation_uses_only_qualified_home_and_owned_return(monkeypatch, case):
    service, job, _ = framing_service(monkeypatch)
    destination = {key: job[key] for key in ("camera_id", "source_id", "composition_id", "element_id", "revision")}
    destination.update(job_id=job["id"], ray=[0, 0, 1])
    probe = {"axis": "pan", "direction": 1, "speed": .1, "duration_seconds": .6}
    job["_attention_trial"] = {"status": "verified", "stages": [
        {"stage": "return", "target": {"ray": [0, 0, 1]}}],
        "velocity_probe": {**probe, "response_qualified": True, "following_pulse_limit_seconds": 1.2}}
    service._visual_operation_with_pinned_reference.return_value = ("image", {"target_ray": [0, 0, 1]})
    if case == "no_probe":
        job["_attention_trial"].pop("velocity_probe")
    if case == "wrong_home":
        destination["ray"] = [1, 0, 0]
    if case == "lost_lease":
        service.services.call.return_value["active_lease"]["fence"] = 8
    operation = service.navigate_attention(destination=destination, lease_id="attention", fence=7,
        command_id="prepare", returning=case != "not_returning", prepare_response=True,
        **({"target_provider": lambda: destination} if case == "moving_target" else {}))
    if case != "success":
        with pytest.raises(HTTPException):
            await operation
        service._visual_operation_with_pinned_reference.assert_not_awaited()
    else:
        result = await operation
        assert result["returning"] is True
        arguments = service._visual_operation_with_pinned_reference.call_args.kwargs
        assert arguments["response_preparation"] == probe
        assert arguments["borrowed_control"] == {"lease_id": "attention", "fence": 7}
        assert "qualification_home" not in arguments


@pytest.mark.anyio
@pytest.mark.parametrize('destination', ['preset', 'visual'])
@pytest.mark.parametrize('change', ['none', 'camera', 'source', 'revision', 'geometry', 'profile', 'zoom', 'mount', 'expired', 'missing_identity', 'return_failure', 'artifact', 'model', 'source_digest', 'dimensions', 'node', 'localizer_failure', 'stop_failure', 'cleanup_cancel', 'reader', 'generation'])
async def test_return_session_reuses_only_bound_causal_directions(monkeypatch, tmp_path, destination, change):
    import copy
    import numpy as np
    from toposync_ext_cameras import panorama_navigation, panorama_scan
    from test_camera_panorama_direction_observations import command

    clock = [120.]
    monkeypatch.setattr(module.time, 'monotonic', lambda: clock[0])
    job = bound_job()
    identity = {'camera_id': 'camera', 'source_id': 'wide', 'profile_token': 'single-lens',
        'width': 16, 'height': 16, 'zoom': None, 'zoom_state': 'unreported', 'mount_revision': 1}
    camera = SimpleNamespace(discover=AsyncMock(return_value={'source_identity': copy.deepcopy(identity)}),
        acquire=AsyncMock(), position=AsyncMock(return_value={}), close=AsyncMock(), remove_return=AsyncMock())
    frame = {'image': np.zeros((16, 16, 3), np.uint8), 'received_monotonic': 119.9,
        'capture_evidence': {'capture_instance': 'stream', 'generation': 1, 'sequence': 100}}
    scanner = SimpleNamespace(acquired=False, physical_state='stopped', last_frame=frame, checkpoint={}, _check=lambda: None,
        saved_return=None, _stop=AsyncMock(return_value=True), _reference_window=AsyncMock(return_value=frame),
        refresh_stopped_frame=AsyncMock(return_value=frame), _persist=AsyncMock(),
        _private_image=lambda _: frame['image'])
    async def stop(**kwargs):
        scanner.physical_state = 'stopped'
    scanner._confirm_stop = AsyncMock(side_effect=stop)
    lens = {'width': 16, 'height': 16, 'fx': 10., 'fy': 10., 'cx': 7.5, 'cy': 7.5}
    located = {'status': 'localized', 'rotation_matrix': np.eye(3).tolist(), 'analysis_width': 960,
        'validation_matches': 24, 'validation_p95_pixels': 1., 'inlier_fraction': .8}
    localizer = SimpleNamespace(lens=lens, probe_observations=[], locate=Mock(return_value=located))
    real_navigator = panorama_navigation.VisualNavigator
    navigators = []
    def create_navigator(owner, reference):
        navigator = real_navigator(owner, reference)
        navigator.aim = AsyncMock(return_value={'target_ray': [1, 0, 0]})
        navigator.locate = AsyncMock(return_value=located)
        navigator._target_measurement = AsyncMock(return_value={'center_error_pixels': .3})
        if not navigators:
            navigator.commands = 2
            navigator.trace = [command(0), command(1)]
            navigator.response = {'tilt': np.array([0., .2])}
        navigators.append(navigator)
        return navigator
    monkeypatch.setattr(panorama_navigation, 'VisualNavigator', create_navigator)
    monkeypatch.setattr(panorama_scan, '_Scan', lambda *args: scanner)
    monkeypatch.setattr(panorama_scan, '_write_image', lambda *args: None)
    monkeypatch.setattr(panorama_scan, '_match', lambda *args: {'verified': True, 'overlap': .99, 'displacement': 1})
    service = object.__new__(PanoramaService)
    service.root, service.services = tmp_path, SimpleNamespace()
    service.camera_factory = lambda **kwargs: camera
    service._reserve = AsyncMock()
    service._navigation_scanners, service.busy, service.cancelled = {}, {}, set()
    service._attention_responses, service._attention_metadata = {}, {}
    service._save = lambda job: None
    service._current = AsyncMock()
    service.native_references = Mock(return_value=[])
    service.app = SimpleNamespace(state=SimpleNamespace(camera_source_panorama=SimpleNamespace(
        _context=AsyncMock(return_value=({}, {}, {"id": "wide", "enabled": True})))))
    service.localize_frame = AsyncMock(return_value={'status': 'localized'})
    localizer.compare_reference = Mock(return_value={'verified': False, 'code': 'contextual_matching_unavailable'})
    service.reference_localizer = AsyncMock(return_value=localizer)
    service._localizers = {('artifact', 'geometry'): localizer}
    service._attention_stopped_control = AsyncMock(return_value=True)
    service._image_write = lambda *args: None
    service._image_url = lambda job, name: name
    service.native_references = Mock(return_value=[])
    await service._visual_operation_with_pinned_reference(None, job, {'ray': [1, 0, 0]},
        borrowed_control={'lease_id': 'first-owner', 'fence': 1})
    cached = copy.deepcopy(service._attention_responses['camera'])
    assert len(cached['direction_observations']) == 2
    assert [item['observed_monotonic'] for item in cached['direction_observations']] == [100.9, 110.9]
    # A later operation starts with a new navigator and its own empty motor model.
    clock[0] = 130.
    frame['received_monotonic'] = 129.9
    scanner.saved_return = {'kind': 'preset', 'token': 'owned'} if destination == 'preset' else None
    scanner.checkpoint = {'initial_path': 'original.jpg', 'visual_original_ray': [1, 0, 0], 'pending_returns': []}
    job['_navigation_checkpoint'] = scanner.checkpoint
    async def restore(**kwargs):
        if change == 'return_failure':
            raise PanoramaCaptureError('return_framing_unconfirmed')
        scanner.physical_state = 'restored'
    scanner._restore = AsyncMock(side_effect=restore)
    if change in {'camera', 'source'}:
        job[change + '_id'] = 'other'
    elif change == 'revision':
        job['revision'] += 1
    elif change == 'geometry':
        job['_composition_digest'] = 'changed'
    elif change == 'artifact':
        job['source_panorama']['revision'] += 1
    elif change == 'model':
        job['source_panorama']['geometry']['model_digest'] = 'changed'
        service._localizers[('artifact', 'changed')] = localizer
    elif change == 'source_digest':
        job['_source_digest'] = 'changed'
    elif change == 'expired':
        clock[0] = 421.
        frame['received_monotonic'] = 420.9
    elif change in {'profile', 'zoom', 'mount', 'dimensions', 'node'}:
        key = {'profile': 'profile_token', 'zoom': 'zoom', 'mount': 'mount_revision', 'dimensions': 'width', 'node': 'node_token'}[change]
        camera.discover.return_value['source_identity'][key] = 'changed'
    elif change == 'missing_identity':
        camera.discover.return_value = {}
    elif change in {'reader', 'generation'}:
        frame['capture_evidence'] = {'capture_instance': 'replacement' if change == 'reader' else 'stream',
            'generation': 2 if change == 'generation' else 1, 'sequence': 1}
    if destination == 'visual':
        # This test exercises a real return: the initial image is outside tolerance.
        comparisons = iter([20., 1.])
        monkeypatch.setattr(panorama_scan, '_match', lambda *args: {
            'verified': True, 'overlap': .99, 'displacement': next(comparisons, 1.)})
    if change == 'return_failure' and destination == 'visual':
        monkeypatch.setattr(panorama_scan, '_match', lambda *args: {'verified': False})
    if change == 'localizer_failure':
        service.reference_localizer.side_effect = PanoramaCaptureError('panorama_visual_localization_failed')
        service.localize_frame.side_effect = PanoramaCaptureError('panorama_visual_localization_failed')
    elif change == 'stop_failure':
        scanner._confirm_stop.side_effect = PanoramaCaptureError('stop_unconfirmed')
    elif change == 'cleanup_cancel':
        scanner._confirm_stop.side_effect = module.asyncio.CancelledError()
    operation = service._visual_operation_with_pinned_reference(None, job, None)
    if change in {'return_failure', 'localizer_failure', 'stop_failure', 'cleanup_cancel'}:
        with pytest.raises((HTTPException, PanoramaCaptureError, module.asyncio.CancelledError)):
            await operation
        assert 'camera' not in service._attention_responses
    else:
        await operation
        np.testing.assert_equal(service._attention_responses['camera'], cached)
    if change == 'localizer_failure':
        return
    eligible = change in {'none', 'return_failure', 'stop_failure', 'cleanup_cancel', 'reader', 'generation'}
    if destination == 'preset':
        assert ('direction_provider' in scanner._restore.await_args.kwargs) is eligible
    if eligible or destination == 'visual':
        returned = navigators[-1]
        assert returned.response == {} and returned.commands == 0
        assert returned.prior_probe_observations == (cached['direction_observations'] if eligible else [])
        if change in {'reader', 'generation'}:
            fresh = await returned._locate_current()
            target = panorama_navigation._rotation_basis(np.eye(3)) @ np.array([0., .05, 1.])
            assert returned._probe_direction('tilt', target, fresh) == -1
            assert returned.observed_probe_directions() == cached['direction_observations']
            assert returned.response == {} and returned.direction_responses == {} and returned.commands == 0
        if eligible:
            returned.prior_probe_observations[0]['before_rotation'][0][0] = 99
            assert cached['direction_observations'][0]['before_rotation'][0][0] != 99


@pytest.mark.anyio
async def test_verify_only_return_remains_pinned_to_the_current_reference():
    from contextlib import asynccontextmanager
    job = bound_job()
    held = []
    @asynccontextmanager
    async def hold(camera, source):
        held.append((camera, source))
        yield
        held.pop()
    service = object.__new__(PanoramaService)
    service.reference_coordinator = SimpleNamespace(hold=hold)
    service._current = AsyncMock()
    service.native_references = Mock(return_value=[])
    service.app = SimpleNamespace(state=SimpleNamespace(camera_source_panorama=SimpleNamespace(
        _context=AsyncMock(return_value=({}, {}, {"id": "wide", "enabled": True})))))
    async def verify(request, current_job, target, **options):
        assert held == [('camera', 'wide')]
        assert current_job is job and target is None and options == {'verify_return_only': True}
        return 'verified.jpg', {}
    service._visual_operation_with_pinned_reference = AsyncMock(side_effect=verify)
    assert await service._visual_operation(None, job, None, verify_return_only=True) == ('verified.jpg', {})
    service._current.assert_awaited_once_with(job, None)
    assert not held


@pytest.mark.anyio
async def test_verify_only_rejects_a_pointing_target_before_opening_camera():
    service = object.__new__(PanoramaService)
    service.camera_factory = Mock(side_effect=AssertionError('No camera permitted'))
    with pytest.raises(PanoramaCaptureError) as failure:
        await service._visual_operation_with_pinned_reference(None, bound_job(), {'ray':[1,0,0]}, verify_return_only=True)
    assert failure.value.code == 'invalid_target'
    service.camera_factory.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("change", ["same", "source", "sequence", "extent", "none"])
async def test_target_image_provider_is_bound_to_the_observed_destination_without_changing_arrival(
    monkeypatch, change
):
    from copy import deepcopy
    import json

    service, job, _ = framing_service(monkeypatch)
    destination = subject_destination(job)
    framing = deepcopy(destination["framing"])
    if change == "source":
        framing["source_id"] = "zoom"
    if change == "sequence":
        framing["sequence"] += 1
    if change == "extent":
        framing["bbox01"] = [0.1, 0.1, 0.2, 0.2]
    seed = None if change == "none" else SimpleNamespace(framing=framing)

    async def aim(request, current, target, **options):
        assert options["target_image_provider"]() is (seed if change == "same" else None)
        assert options["target_provider"]() == destination["framing"]["panorama"]["center_ray"]
        return {}, {
            "target_ray": destination["framing"]["panorama"]["center_ray"],
            "verified": True,
        }

    service._visual_operation_with_pinned_reference.side_effect = aim
    result = await service.navigate_attention(
        destination=destination,
        lease_id="attention",
        fence=7,
        command_id="command",
        follow_target_updates=True,
        target_provider=lambda: destination,
        target_image_provider=lambda: seed,
    )
    assert result["destination"] == destination
    json.dumps(result)


@pytest.mark.anyio
async def test_image_diagnostic_does_not_advance_the_control_observation(monkeypatch):
    service, job, _ = framing_service(monkeypatch)
    first = subject_destination(job)
    latest = [first]
    second = subject_destination(
        job, sequence=2, published_at=1000.2, anchor=[0.6, 0, 0.8], center=[0.6, 0.8, 0]
    )
    seed = SimpleNamespace(framing=second["framing"])

    async def aim(request, current, target, **options):
        assert options["target_observation_provider"]()["sequence"] == 1
        latest[0] = second
        assert options["target_image_provider"]() is seed
        assert options["target_observation_provider"]()["sequence"] == 1
        assert options["target_provider"]() == [0.6, 0.8, 0]
        assert options["target_observation_provider"]()["sequence"] == 2
        return {}, {"target_ray": [0.6, 0.8, 0], "verified": True}

    service._visual_operation_with_pinned_reference.side_effect = aim
    result = await service.navigate_attention(
        destination=first,
        lease_id="attention",
        fence=7,
        command_id="command",
        follow_target_updates=True,
        target_provider=lambda: latest[0],
        target_image_provider=lambda: seed,
    )
    assert result["destination"] == second


@pytest.mark.anyio
@pytest.mark.parametrize("change", ["moving", "expired", "binding", "admitted_region"])
async def test_fixed_interest_provider_never_turns_updates_into_tracking(monkeypatch, change):
    from copy import deepcopy
    service, job, _ = framing_service(monkeypatch)
    destination = subject_destination(job, published_at=990. if change == "admitted_region" else 1000.)
    updated = deepcopy(destination)
    elapsed = [0.]
    monkeypatch.setattr(module.time, "monotonic", lambda: 50. + elapsed[0])

    def provider():
        if change == "expired" and elapsed[0]:
            raise RuntimeError("attention_interest_expired")
        return updated

    async def aim(request, current, target, **options):
        assert "target_provider" not in options and "target_observation_provider" not in options
        assert target["ray"] == destination["framing"]["panorama"]["center_ray"]
        elapsed[0] = 10.
        updated["ray"] = [1., 0., 0.]
        updated["framing"]["panorama"]["center_ray"] = [1., 0., 0.]
        if change == "binding":
            updated["revision"] += 1
        options["target_guard"]()
        return {}, {"verified": True, "target_ray": target["ray"]}

    service._visual_operation_with_pinned_reference.side_effect = aim
    operation = service.navigate_attention(destination=destination, lease_id="attention", fence=7,
        command_id="fixed", target_provider=provider)
    if change in {"expired", "binding"}:
        with pytest.raises(PanoramaCaptureError, match="attention_interest_expired" if change == "expired" else "panorama_reference_changed"):
            await operation
    else:
        result = await operation
        assert result["destination"] == destination
        assert result["evidence"]["framing_projection"]["subject_visibility_verified"] is False


@pytest.mark.anyio
@pytest.mark.parametrize("condition", ["ready", "unqualified", "stale_revision", "inactive", "source_changed",
    "failed_trial", "missing_return", "different_return", "outside_support", "invalid_ray", "malformed_stages"])
async def test_public_attention_home_comes_only_from_current_verified_round_trip(tmp_path, condition):
    from test_camera_panorama_mapping import _points, _ground_ray
    from toposync_ext_cameras.processing.panorama_mapping import estimate_panorama_mapping

    service = object.__new__(PanoramaService)
    service.root = tmp_path
    service.store = SimpleNamespace(get_settings=AsyncMock(return_value=SimpleNamespace(extensions={})))
    service._current = AsyncMock()
    job = bound_job()
    job.update(state="ready", points=_points(), checks=[], coverage_bounds={"min_x": 0, "max_x": 1},
        solution=estimate_panorama_mapping(_points()))
    job["source_panorama"]["geometry"]["projection"] = "equirectangular"
    home = _ground_ray(1, 2)
    job["_attention_trial"] = {"status": "verified", "stages": [
        {"stage": name, "target": {"ray": ray}} for name, ray in
        [("home", home), ("arrival", _ground_ray(3, 3)), ("return", home)]]}
    qualify(job)
    pointer = {"job_id": job["id"], "revision": job["revision"]}
    if condition == "unqualified":
        job.pop("_attention_qualification")
    elif condition == "stale_revision":
        job["_attention_qualification"]["revision"] -= 1
    elif condition == "inactive":
        pointer = {}
    elif condition == "source_changed":
        service._current.side_effect = HTTPException(409, {"code": "source_changed"})
    elif condition == "failed_trial":
        job["_attention_trial"]["status"] = "failed"
    elif condition == "missing_return":
        job["_attention_trial"]["stages"].pop()
    elif condition == "different_return":
        job["_attention_trial"]["stages"][2]["target"]["ray"] = _ground_ray(2, 2)
    elif condition in {"outside_support", "invalid_ray"}:
        for index in (0, 2):
            job["_attention_trial"]["stages"][index]["target"]["ray"] = (
                _ground_ray(20, 20) if condition == "outside_support" else [float("nan"), 0, 1])
    elif condition == "malformed_stages":
        job["_attention_trial"]["stages"] = [None]
    service._pointer = AsyncMock(return_value=pointer)
    public = await service._public(job)
    if condition == "ready":
        assert public["attention"]["qualified"] is True
        assert public["attention"]["home_target"] == pytest.approx({"x": 1., "z": 2.})
    else:
        assert public["attention"] == {"qualified": False, "home_target": None}
    assert not any(key.startswith("_") for key in public)
