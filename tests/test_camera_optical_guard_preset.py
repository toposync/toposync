"""Native return is one reserved route to the original view, never a pulse sample."""

from unittest.mock import AsyncMock

import pytest

from test_camera_panorama_optical_navigation import Bench, ray
from toposync_ext_cameras import panorama_optical_navigation as optical
from toposync_ext_cameras.panorama_capture import PanoramaCaptureError


@pytest.mark.anyio
@pytest.mark.parametrize("second", ["stable", "moving", "changed", "revoked", "unknown"])
async def test_idle_read_never_crosses_a_motion_epoch_or_lease(monkeypatch, second):
    camera = Bench()
    attempts = 0
    sleep = AsyncMock()
    monkeypatch.setattr(optical.asyncio, "sleep", sleep)

    async def snapshot(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        status = "unknown" if attempts == 1 else second
        return dict(active_lease={} if status == "revoked" else camera.lease.copy(),
                    transport_binding_current=True, motion_epoch=12 + int(status == "changed"),
                    motion_state="stable" if status == "changed" else status,
                    geometry_safe=status in {"changed", "stable"}, state="acquired")

    camera.call = snapshot
    if second == "stable":
        assert await optical._idle_epoch(camera, camera._check, settling=True) == 12
        assert attempts == 2
    else:
        reason = {"changed": "visual_origin_changed", "revoked": "control_lost"}.get(second, "stop_unconfirmed")
        with pytest.raises(PanoramaCaptureError, match=reason):
            await optical._idle_epoch(camera, camera._check, settling=True)
        assert attempts == (10 if second == "unknown" else 2)
    assert not camera.commands


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["valid", "off_axis", "lost", "wrong_view", "stale"])
async def test_return_to_prepared_guard_never_falls_back_to_pulses(monkeypatch, case):
    bench = Bench(continuous=True)
    bench.bind_reference_destination = AsyncMock()
    bench.verify_bound_preset = AsyncMock()
    bench.verify_return_optical_state = AsyncMock()
    preset = {"kind": "preset", "preserve_zoom": True}
    point = dict(ray=ray(.012 if case == "off_axis" else 0), destination=preset)
    async with bench.context(monkeypatch) as nav:
        await nav.prepare_guard()
        if case == "off_axis":
            with pytest.raises(PanoramaCaptureError, match="optical_guard_changed"):
                await nav.prepare_preset(point, 4.)
            assert not bench.commands
            return
        await nav.prepare_preset(point, 4.)
        bench.verify_bound_preset.assert_awaited_once_with(preset)
        await nav.outbound(ray(.04))
        commands = list(bench.commands)

        async def arrive(*args, **kwargs):
            if case != "wrong_view":
                bench.angle = 0.
            bench.epoch += 2
            bench.last_stop_receipt["motion_epoch"] = bench.epoch
            bench.last_frame = await bench.refresh_stopped_frame()

        async def recall(navigator, target):
            if case == "stale":
                raise PanoramaCaptureError("route_points_changed")
            return await navigator.approach_reference(preset, target, purpose="route")

        nav.navigator.observe_native_reference = AsyncMock(side_effect=arrive)
        if case == "lost":
            bench.owner = False
        if case == "valid":
            result = await nav.return_to_guard(recall=recall)
            assert result["wide_return_confirmed"] and result["commands"] == 1
            assert nav.export_response() is None
        else:
            with pytest.raises(PanoramaCaptureError):
                await nav.return_to_guard(recall=recall)
        assert bench.reservations.count("return") == int(case in {"valid", "wrong_view"})
        assert bench.commands == commands


@pytest.mark.anyio
@pytest.mark.parametrize("interruption", ["settling", "moving", "epoch", "owner", "timeout", "provider_failure"])
async def test_guard_recheck_after_status_timeout_needs_the_same_stationary_lease(monkeypatch, interruption):
    camera = Bench()
    monkeypatch.setattr(optical.asyncio, "sleep", AsyncMock())
    calls = []

    async def snapshot(*args, **kwargs):
        state = ("timeout", interruption, "stable")[len(calls)]
        calls.append(state)
        return dict(active_lease={} if state == "owner" else camera.lease.copy(),
                    transport_binding_current=True, motion_epoch=12 + int(state == "epoch"),
                    motion_state=state if state in {"settling", "moving", "stable"} else "unknown",
                    move_status={"settling": "IDLE", "stable": "IDLE", "moving": "MOVING"}.get(state, "UNKNOWN"),
                    last_physical_read={"outcome": state if state in {"timeout", "provider_failure"} else "observed"},
                    geometry_safe=state == "stable", state="acquired")

    camera.call = snapshot
    if interruption == "settling":
        assert await optical._idle_epoch(camera, camera._check, guard_epoch=12) == 12
        assert calls == ["timeout", "settling", "stable"]
    else:
        reason = {"epoch": "visual_origin_changed", "owner": "control_lost"}.get(interruption, "stop_unconfirmed")
        with pytest.raises(PanoramaCaptureError, match=reason):
            await optical._idle_epoch(camera, camera._check, guard_epoch=12)
        assert len(calls) == 2
    assert not camera.commands and not camera.stop_count


@pytest.mark.anyio
async def test_timeout_during_preset_preparation_requires_new_guard_image_before_departure(monkeypatch):
    bench = Bench(continuous=True)
    bench.bind_reference_destination = AsyncMock()
    bench.verify_bound_preset = AsyncMock()
    point = dict(ray=ray(0), destination={"kind": "preset", "preserve_zoom": True})
    async with bench.context(monkeypatch) as nav:
        await nav.prepare_guard()
        original = bench.call
        reads = iter(("timeout", "settling", "stable"))

        async def snapshot(*args, **kwargs):
            current = await original(*args, **kwargs)
            state = next(reads, "stable")
            if state != "stable":
                timeout = state == "timeout"
                current.update(motion_state="unknown" if timeout else "settling", geometry_safe=False,
                               move_status="UNKNOWN" if timeout else "IDLE",
                               last_physical_read={"outcome": "timeout" if timeout else "observed"})
            return current

        bench.call = snapshot
        await nav.prepare_preset(point, 4.)
        bench.angle = .12
        with pytest.raises(PanoramaCaptureError) as failure:
            await nav.outbound(ray(.04))
        assert failure.value.code in {"visual_origin_changed", "visual_arrival_unconfirmed"}
        assert not bench.commands and not bench.reservations
