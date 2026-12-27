"""Optical pointing bench. Real planner, directional responses, view comparison and dispatch guards."""

import asyncio
import json
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import numpy as np
import pytest
from test_camera_ptz_controller import _controller

from toposync_ext_cameras import panorama_optical_navigation as optical
from toposync_ext_cameras.panorama_capture import PanoramaCamera, PanoramaCaptureError
from toposync_ext_cameras.panorama_scan import DEFAULT_CONTINUOUS_PULSE_SPEED
from toposync_ext_cameras.processing.panorama_mapping import _rotation_basis


def rotation(angle):
    c, s = np.cos(angle), np.sin(angle)
    return [[c, 0., s], [0., 1., 0.], [-s, 0., c]]


def ray(angle):
    return _rotation_basis(rotation(angle))[:, 2].tolist()


class Bench:
    """A simulated stationary scene and one motor whose response is unknown to the planner."""

    lens = dict(width=960, height=540, fx=650, fy=650, cx=479.5, cy=269.5, distortion=[])
    model_digest = "a" * 64
    references = [dict(id="street", rotation_matrix=rotation(0))]
    model = dict(overlap_links=[])

    def __init__(self, job="trial", *, automatic=False, continuous=False):
        self.job = job
        self.automatic = automatic
        self.continuous = continuous
        self.camera_id, self.source_id = "front", "wide"
        self.lease = dict(lease_id="leased", fence=9)
        self.scene = np.random.default_rng(743).integers(0, 256, (540, 960, 3), dtype=np.uint8)
        self.sequence, self.angle, self.epoch = 0, 0., 12
        self.generation = 3
        self.valid = self.owner = self.stable = True
        self.commands = []
        self.reservations = []
        self.events = []
        self.services = self.camera = self
        self.last_pose = {}
        self.checkpoint = {}
        self.physical_state = "unknown"
        self.response = .34
        self.before_pulse = lambda: None
        self.stop_count = 0
        self.dispatch_guard = None
        self.maximum_outbound = 6

    def context(self, monkeypatch, *, observe_zoom=None, prefer_preset=False):
        monkeypatch.setattr(optical, "_Scan", lambda *args: self)
        return optical.borrowed_optical_navigation(
            self, camera_id=self.camera_id, source_id=self.source_id, localizer=self,
            borrowed_control=self.lease if self.automatic else None, job_id=self.job,
            directory=None, camera_settings={}, maximum_commands=12, check_control=self._check,
            reserve=self.reserve, revalidate=self.revalidate, before_departure=self.before_departure,
            observe_zoom=observe_zoom, prefer_preset=prefer_preset,
        )

    def camera_factory(self, **options):
        assert options.get("borrowed_control") == (self.lease if self.automatic else None)
        return self

    async def call(self, name, **kwargs):
        assert name == "cameras.control.snapshot"
        assert isinstance(kwargs["refresh_physical"], bool)
        return dict(active_lease=self.lease.copy(), motion_epoch=self.epoch, transport_binding_current=True,
                    geometry_safe=self.stable, motion_state="stable" if self.stable else "moving",
                    state="acquired")

    async def discover(self):
        return dict(source_identity={"camera_id": self.camera_id, "source_id": self.source_id},
                    axes={"pan": True}, relative_supported=not self.continuous, velocity_supported=self.continuous,
                    motion_automation={"auto_tracking": False, "automatic_return": False})

    async def prepare_continuous_move(self):
        assert self.events == ["acquire"]
        self.events.append("prepare_transport")
        return True

    async def acquire(self):
        self.events.append("acquire")

    async def acquire_with_capabilities(self):
        capabilities = await self.discover()
        self.prepared_motion_guard(capabilities, {})
        await self.acquire()
        return capabilities

    async def close(self):
        self.events.append("close")

    def _check(self):
        if not self.owner:
            raise PanoramaCaptureError("control_lost")

    async def before_departure(self):
        self.events.append("before_departure")

    def revalidate(self):
        assert not self.commands, "The detector cannot see the subject through the turn"
        self.events.append("subject")
        if not self.valid:
            raise PanoramaCaptureError("optical_subject_changed")

    def reserve(self, leg):
        if leg == "outbound" and self.reservations.count(leg) >= self.maximum_outbound:
            return None
        self.reservations.append(leg)
        return {"reservation_id": str(len(self.reservations)), "leg": leg}

    async def _persist(self):
        self.events.append("persist")

    async def position(self):
        return {}

    def target_reference(self, _target):
        return self.references[0]

    def locate(self, image, evidence):
        return dict(status="localized", rotation_matrix=rotation(self.angle), reference_id="street",
                    analysis_width=960, validation_matches=31, validation_p95_pixels=1.3,
                    inlier_fraction=.86, capture_evidence=evidence)

    def measure_target(self, *_args):
        return None

    async def _reference_window(self):
        self.sequence += 1
        frame = np.roll(self.scene, -round(self.angle * self.lens["fx"]), axis=1)
        return dict(image=frame, received_monotonic=time.monotonic(),
                    capture_evidence=dict(capture_instance=self.job, generation=self.generation, sequence=self.sequence))

    async def refresh_stopped_frame(self):
        return await self._reference_window()

    async def stop_receipt_is_current(self, receipt):
        return self.owner and receipt["motion_epoch"] == self.epoch

    async def _confirm_stop(self, **options):
        self.stop_count += 1
        self.physical_state = "stopped"

    async def _pulse(self, axis, direction, duration, **options):
        assert axis == "pan" and options["expected_frame"] is self.last_frame
        assert self.events[-1] == "persist"
        self.before_pulse()
        self.before_control_submit(False)
        self.dispatch_guard()
        baseline = {**self.last_frame["capture_evidence"], "received_monotonic": self.last_frame["received_monotonic"]}
        started = time.monotonic()
        self.commands.append((axis, direction, duration))
        prefix = f"{self.job}-{len(self.commands)}"
        receipt = dict(command_id=prefix, command_kind="relative_move", command_started_monotonic=started,
                       command_finished_monotonic=time.monotonic(), accepted=True, stale_after_execution=False)
        self.valid = False
        self.angle += self.response * direction * duration
        self.epoch += 2
        self.before_control_submit(True)
        self.last_stop_accepted_monotonic = time.monotonic()
        self.last_stop_receipt = dict(motion_epoch=self.epoch, command_id=prefix + "-stop",
                                      command_started_monotonic=self.last_stop_accepted_monotonic,
                                      command_finished_monotonic=time.monotonic())
        frame = await self._reference_window()
        self.last_movement_observation = dict(
            command_outcome="accepted", command_receipt=receipt, stop_receipt=self.last_stop_receipt,
            stop_command_accepted=True, physical_state="stopped", baseline=baseline, outcome="capture_stable",
        )
        if self.continuous:
            receipt["command_kind"] = "continuous_move"
            speed = options.get("speed", DEFAULT_CONTINUOUS_PULSE_SPEED)
            self.last_movement_observation["requested_velocity"] = {"pan": speed * direction, "tilt": 0.}
        return dict(frame=frame, stable=True, match=dict(verified=True, overlap=.95, support_scope="distributed_scene",
                    displacement=650 * abs(self.response * duration)), pose={})


@pytest.mark.anyio
async def test_controller_holds_automatic_stop_only_until_the_next_command_or_owner(tmp_path):
    controller, _, clock = _controller(tmp_path)

    async def call(name, **kwargs):
        return await {"cameras.control.snapshot": controller.snapshot, "cameras.control.submit": controller.submit}[
            name](**kwargs)

    lease = await controller.acquire(camera_id="wide", camera_source_id="main",
                                     owner_kind="automation", owner_id="event", ttl_s=30)
    camera = PanoramaCamera(
        camera_id="wide", source_id="main", owner_id="event", services=SimpleNamespace(call=call),
        capture_service=None, dependencies=None, resolve_onvif=None,
        borrowed_control={k: lease[k] for k in ("lease_id", "fence")},
    )
    camera._configuration = AsyncMock()
    receipt = await camera.stop()
    snapshot = await controller.snapshot(camera_id="wide", refresh_physical=True)
    assert snapshot["state"] == "holding" and snapshot["geometry_safe"] is False
    with pytest.raises(PanoramaCaptureError, match="stop_unconfirmed"):
        await optical._idle_epoch(camera, lambda: None)
    clock.now += .3
    await controller.snapshot(camera_id="wide", refresh_physical=True)
    clock.now += .8
    assert await camera.stop_receipt_is_current(receipt)
    assert await optical._idle_epoch(camera, lambda: None) == receipt["motion_epoch"]
    evidence = dict(capture_instance="bench", generation=1, sequence=3)
    scanner = SimpleNamespace(physical_state="unknown", last_stop_receipt=receipt,
                              last_stop_accepted_monotonic=time.monotonic(),
                              last_frame=dict(capture_evidence=evidence, received_monotonic=time.monotonic()))
    result = dict(verified=True, kind="visual_aim_verified", capture_evidence=evidence,
                  measurement={"center_error_pixels": 0.})
    assert not await optical._arrival_stop_is_current(scanner, camera, result)
    scanner.physical_state = "stopped"
    assert await optical._arrival_stop_is_current(scanner, camera, result)
    for altered in (dict(fence=lease["fence"] + 1), dict(lease_id="expired"), dict(motion_epoch=0)):
        assert not await camera.stop_receipt_is_current({**receipt, **altered})
    next_stop = await camera.stop()
    assert not await camera.stop_receipt_is_current(receipt)
    assert await camera.stop_receipt_is_current(next_stop)
    await controller.acquire(camera_id="wide", owner_kind="manual", owner_id="user")
    with pytest.raises(PanoramaCaptureError, match="control_lost"):
        await camera.stop_receipt_is_current(next_stop)


@pytest.mark.anyio
async def test_guard_reads_stable_view_without_stop_or_manual_preemption(monkeypatch):
    bench = Bench(automatic=True)
    async with bench.context(monkeypatch) as visit:
        observed = await visit.prepare_guard()
        assert observed["commands"] == 0 and observed["center_error_pixels"] == pytest.approx(0)
        assert observed["frame_geometry"]["capture_evidence"] == visit.guard_frame["capture_evidence"]
        assert visit.guard_ray == pytest.approx(ray(0))
        assert visit.guard_epoch == bench.epoch
        assert not np.shares_memory(visit.guard_frame["image"], visit.last_frame["image"])
        with pytest.raises(PanoramaCaptureError, match="visual_response_unavailable"):
            await visit.outbound(ray(.12))
    assert not bench.commands and not bench.stop_count and bench.events == ["acquire", "close"]


@pytest.mark.anyio
@pytest.mark.parametrize("outcome", ["idle", "read_failed", "moved"])
async def test_guard_joins_one_position_read_during_reference_and_rechecks_epoch(monkeypatch, outcome):
    bench = Bench()
    window_open = asyncio.Event()
    reading = asyncio.Event()
    original = bench._reference_window

    async def window():
        window_open.set()
        await asyncio.wait_for(reading.wait(), 1)
        return await original()

    async def position():
        await asyncio.wait_for(window_open.wait(), 1)
        reading.set()
        if outcome == "read_failed":
            raise PanoramaCaptureError("position_unavailable")
        if outcome == "moved":
            bench.epoch += 1
        return {"native_pan": 10}

    bench._reference_window = window
    bench.position = AsyncMock(side_effect=position)

    async def observe():
        async with bench.context(monkeypatch) as visit:
            await visit.prepare_guard(ray(0))
            assert bench.last_pose == {"native_pan": 10}

    if outcome == "idle":
        await observe()
    else:
        reason = "position_unavailable" if outcome == "read_failed" else "visual_origin_changed"
        with pytest.raises(PanoramaCaptureError, match=reason):
            await observe()
    bench.position.assert_awaited_once()
    assert not bench.commands and not bench.reservations and bench.events[-1] == "close"


@pytest.mark.anyio
@pytest.mark.parametrize("changed", [False, True])
async def test_departure_rechecks_binding_after_slow_pose_read_before_reserving(monkeypatch, changed):
    bench = Bench()
    elapsed = 0.
    checked = None

    async def read_position():
        nonlocal elapsed
        elapsed += 1.43
        return {}

    async def verify_binding():
        nonlocal checked
        if changed and elapsed:
            raise PanoramaCaptureError("optical_binding_changed")
        checked = elapsed

    def require_fresh_subject():
        if checked is None or elapsed - checked >= 1.25:
            raise PanoramaCaptureError("route_evidence_expired")
        original()

    bench.before_departure = verify_binding
    original = bench.revalidate
    bench.revalidate = require_fresh_subject
    async with bench.context(monkeypatch) as visit:
        await visit.prepare_guard(ray(0))
        bench.position = read_position
        if changed:
            with pytest.raises(PanoramaCaptureError, match="optical_binding_changed"):
                await visit.outbound(ray(.13))
            assert not bench.commands and not bench.reservations
        else:
            assert (await visit.outbound(ray(.13)))["movement_observed"]
            assert checked == 1.43


@pytest.mark.anyio
async def test_real_navigator_on_simulated_motor_rechecks_once_then_aims_at_fixed_point(monkeypatch):
    bench = Bench()
    async with bench.context(monkeypatch) as visit:
        guard = await visit.prepare_guard(ray(0))
        arrived = await visit.outbound(ray(.13))
        assert arrived["movement_observed"] and arrived["commands"] >= 2
        assert arrived["center_error_pixels"] <= 12 and arrived["stopped_at"] > guard["stopped_at"]
        returned = await visit.return_to_guard()
        assert returned["wide_return_confirmed"] and returned["commands"] >= 1
        assert returned["center_error_pixels"] <= 12
        assert visit.navigator.commands == len(bench.commands) == len(bench.reservations)
        assert bench.reservations == ["outbound"] * arrived["commands"] + ["return"] * returned["commands"]
        assert bench.events.index("before_departure") < bench.events.index("subject")
        with pytest.raises(PanoramaCaptureError, match="return_reference_unavailable"):
            await visit.return_to_guard()


@pytest.mark.anyio
@pytest.mark.parametrize("continuous", [False, True])
async def test_three_measured_round_trips_survive_reload_without_promoting_transient_pulse_capacity(
    monkeypatch, continuous,
):
    samples = []
    for i in range(3):
        bench = Bench(f"trial-{i}", continuous=continuous)
        async with bench.context(monkeypatch) as visit:
            assert bench.events.count("prepare_transport") == int(continuous)
            await visit.prepare_guard()
            assert visit.export_response() is None
            await visit.outbound(ray(.13))
            assert visit.export_response() is None
            await visit.return_to_guard()
            assert visit.export_response() is not None
            samples.append(json.loads(json.dumps(visit.export_response(), allow_nan=False)))
    automatic = Bench("event", automatic=True, continuous=continuous)
    async with automatic.context(monkeypatch) as visit:
        await visit.prepare_guard()
        assert automatic.events.count("prepare_transport") == int(continuous)
        assert not visit.use_response(samples[:2])
        assert not visit.use_response([samples[0], samples[1], samples[1]])
        assert not visit.use_response([*samples[:2], dict(samples[2], binding="changed")])
        assert not visit.use_response([*samples[:2], dict(samples[2], version=2)])
        assert not visit.use_response([*samples[:2], dict(samples[2], guard_ray=ray(.2))])
        assert not visit.use_response([*samples[:2], dict(samples[2], target_ray=ray(-.2))])
        assert not visit.use_response([*samples[:2], dict(samples[2], frame=samples[0]["frame"])])
        assert not visit.use_response(samples, qualified_target=ray(.5))
        for key, invalid in (
            ("commands", samples[0]["axes"]["pan"]["commands"]),
            ("1", samples[2]["axes"]["pan"]["-1"]),
            ("-1", [.001, samples[2]["axes"]["pan"]["-1"][1]]),
        ):
            entry = {**samples[2]["axes"]["pan"], key: invalid}
            assert not visit.use_response([*samples[:2], dict(samples[2], axes={"pan": entry})])
        assert not visit.navigator.response
        assert visit.use_response(samples)
        assert not visit.navigator.pulse_capacity
        assert not visit.navigator.probe_durations
        await visit.outbound(ray(.13))
        await visit.return_to_guard()
        assert all(step["kind"] == "correction" for step in visit.navigator.trace)
        assert visit.export_response() is None
    nearby = Bench("within-qualified-hull", automatic=True, continuous=continuous)
    async with nearby.context(monkeypatch) as visit:
        await visit.prepare_guard()
        assert visit.use_response(samples, qualified_target=ray(.16))
        with pytest.raises(PanoramaCaptureError, match="visual_response_unavailable"):
            await visit.outbound(ray(.17))
        assert not nearby.commands
        await visit.outbound(ray(.16))
        await visit.return_to_guard()
        assert all(step["kind"] == "correction" for step in visit.navigator.trace)


@pytest.mark.anyio
async def test_persistence_ignores_inconsistent_or_unconfirmed_transport(monkeypatch):
    bench = Bench()
    async with bench.context(monkeypatch) as visit:
        await visit.prepare_guard()
        await visit.outbound(ray(.13))
        await visit.return_to_guard()
        assert visit.export_response()
        visit.navigator.trace[-1]["movement_observation"]["command_receipt"]["stale_after_execution"] = True
        assert visit.export_response() is None


@pytest.mark.anyio
async def test_return_cannot_be_certified_by_the_localized_axis_alone(monkeypatch):
    bench = Bench()
    async with bench.context(monkeypatch) as visit:
        await visit.prepare_guard()
        await visit.outbound(ray(.13))
        # The angular readout returns to zero. The scene seen by the wide lens does not.
        changed = np.random.default_rng(37).integers(0, 256, bench.scene.shape, dtype=np.uint8)
        bench.before_pulse = lambda: setattr(bench, "scene", changed)
        with pytest.raises(PanoramaCaptureError, match="return_framing_unconfirmed"):
            await visit.return_to_guard()
        assert visit.export_response() is None


@pytest.mark.anyio
async def test_no_corrective_pulse_or_return_after_conflicting_motion_feedback(monkeypatch):
    bench = Bench()
    original = bench._pulse

    async def interrupted(*args, **kwargs):
        result = await original(*args, **kwargs)
        return {**result, "motion_feedback_stop": "visual_feedback_direction_changed"}

    bench._pulse = interrupted
    async with bench.context(monkeypatch) as visit:
        await visit.prepare_guard()
        with pytest.raises(PanoramaCaptureError):
            await visit.outbound(ray(.13))
        with pytest.raises(PanoramaCaptureError, match="return_reference_unavailable"):
            await visit.return_to_guard()
        assert len(bench.commands) == 1


@pytest.mark.anyio
async def test_motion_epoch_changes_during_telephoto_inspection_invalidate_guard(monkeypatch):
    bench = Bench(automatic=True)
    async with bench.context(monkeypatch) as visit:
        await visit.prepare_guard()
        bench.epoch += 1
        with pytest.raises(PanoramaCaptureError, match="visual_origin_changed"):
            await visit.confirm_stopped()
        assert not bench.commands and not bench.stop_count


@pytest.mark.anyio
@pytest.mark.parametrize("reason", ["stale", "epoch", "manual", "motion", "decoder", "unreachable"])
async def test_first_transport_checks_subject_epoch_position_and_control(monkeypatch, reason):
    bench = Bench()
    if reason == "motion":
        bench.stable = False
    with pytest.raises(PanoramaCaptureError):
        async with bench.context(monkeypatch) as visit:
            await visit.prepare_guard()
            if reason == "epoch":
                bench.epoch += 1
            elif reason == "decoder":
                bench.last_frame["capture_evidence"]["generation"] += 1
            elif reason in ("manual", "stale"):
                bench.before_pulse = lambda: setattr(bench, "owner" if reason == "manual" else "valid", False)
            await visit.outbound([0, 0, 0] if reason == "unreachable" else ray(.13))
    assert not bench.commands and not bench.stop_count


@pytest.mark.anyio
@pytest.mark.parametrize("reason", ["control", "decoder", "external", "uncertain"])
async def test_no_return_over_another_owner_or_unconfirmed_endpoint(monkeypatch, reason):
    bench = Bench()
    async with bench.context(monkeypatch) as visit:
        await visit.prepare_guard()
        await visit.outbound(ray(.13))
        before = list(bench.commands)
        if reason == "decoder":
            bench.generation += 1
        elif reason == "external":
            bench.angle += .09
        elif reason == "control":
            bench.owner = False
        else:
            bench.epoch += 1
        with pytest.raises(PanoramaCaptureError):
            await visit.return_to_guard()
    assert bench.commands == before
    assert not bench.stop_count


@pytest.mark.anyio
async def test_stopped_partial_outbound_reserves_distinct_return_budget(monkeypatch):
    bench = Bench()
    bench.maximum_outbound = 1
    async with bench.context(monkeypatch) as visit:
        await visit.prepare_guard()
        with pytest.raises(PanoramaCaptureError, match="visual_navigation_budget_exhausted"):
            await visit.outbound(ray(.13))
        assert bench.reservations == ["outbound"]
        returned = await visit.return_to_guard()
        assert returned["wide_return_confirmed"] and returned["commands"] >= 1
        assert bench.reservations[1:] == ["return"] * returned["commands"]
        assert visit.export_response() is None


@pytest.mark.anyio
@pytest.mark.parametrize("overshoot", [False, True])
async def test_short_pulse_inside_wide_tolerance_still_requires_telephoto_return(monkeypatch, overshoot):
    bench = Bench(continuous=True)
    bench.response = .13  # About ten analysis pixels on the wide view at the initial pulse.
    async with bench.context(monkeypatch) as visit:
        await visit.prepare_guard()
        with pytest.raises(PanoramaCaptureError, match="optical_displacement_insufficient"):
            await visit.outbound(ray(.026))
        assert visit.movement_observed
        assert len(bench.commands) == 1
        if overshoot:
            bench.response *= 2
            with pytest.raises(PanoramaCaptureError, match="visual_navigation_budget_exhausted"):
                await visit.return_to_guard(magnification=4.258)
            assert bench.reservations == ["outbound", "return"]
            assert visit.export_response() is None
            return
        returned = await visit.return_to_guard(magnification=4.258)
        assert returned["commands"] == 1
        assert returned["wide_return_confirmed"]
        assert returned["center_error_pixels"] * 4.258 <= 12


@pytest.mark.anyio
@pytest.mark.parametrize("change", ["none", "epoch", "decoder", "view"])
async def test_late_zoom_renews_only_the_same_guard(monkeypatch, change):
    bench = Bench(automatic=True)
    async with bench.context(monkeypatch) as visit:
        await visit.prepare_guard()
        first = visit.guard_frame["capture_evidence"]["sequence"]
        if change == "epoch":
            bench.epoch += 1
        if change == "decoder":
            bench.generation += 1
        if change == "view":
            bench.angle += .1
        if change == "none":
            renewed = await visit.renew_guard()
            capture = renewed["frame_geometry"]["capture_evidence"]
            assert capture["sequence"] == visit.guard_frame["capture_evidence"]["sequence"] > first
        else:
            with pytest.raises(PanoramaCaptureError):
                await visit.renew_guard()
    assert not bench.commands


@pytest.mark.anyio
async def test_departure_rechecks_transient_idle_without_accepting_another_epoch(monkeypatch):
    bench = Bench(automatic=True)
    async with bench.context(monkeypatch) as visit:
        await visit.prepare_guard()
        monkeypatch.setattr(optical, "IDLE_POLL_SECONDS", .001)
        snapshot = bench.call
        visit._leg = "outbound"

        async def read(*args, **kwargs):
            result = await snapshot(*args, **kwargs)
            assert kwargs["refresh_physical"]
            state = pending.pop(0)
            if state != "stable":
                result.update(motion_state=state, move_status="UNKNOWN" if state == "unknown" else "IDLE",
                              geometry_safe=False, last_physical_read=dict(
                                  outcome="timeout" if state == "unknown" else "observed"))
            return result

        monkeypatch.setattr(bench, "call", read)
        for missing in ([], ["unknown"]):
            pending = missing + ["settling", "settling", "stable"]
            await visit.confirm_stopped()
            assert not pending
        pending = ["unknown", "unknown", "stable"]
        with pytest.raises(PanoramaCaptureError, match="stop_unconfirmed"):
            await visit.confirm_stopped()
        assert pending == ["stable"]
    assert not bench.commands


@pytest.mark.anyio
async def test_guard_preparation_uses_controller_status_but_departure_refreshes_it(monkeypatch):
    bench = Bench(automatic=True)
    requests = []
    original = bench.call

    async def snapshot(*args, **kwargs):
        requests.append(kwargs["refresh_physical"])
        return await original(*args, **kwargs)

    monkeypatch.setattr(bench, "call", snapshot)
    async with bench.context(monkeypatch) as visit:
        assert requests and all(requests)
        requests.clear()
        await visit.prepare_guard()
        assert requests and not any(requests)
        await visit.confirm_stopped()
        assert requests[-1] is True
        bench.epoch += 1
        with pytest.raises(PanoramaCaptureError, match="visual_origin_changed"):
            await visit.confirm_stopped(preparing_guard=True)
    assert not bench.commands


@pytest.mark.anyio
@pytest.mark.parametrize("change", ["none", "decoder", "view", "epoch"])
async def test_guard_can_renew_expired_measurement_only_for_same_stopped_view(monkeypatch, change):
    bench = Bench(automatic=True)
    async with bench.context(monkeypatch) as visit:
        original = visit.navigator.verify_stopped_view
        captures = []

        async def verify(*args, **kwargs):
            observation = await original(*args, **kwargs)
            captures.append(bench.sequence)
            if len(captures) == 1:
                bench.last_frame["received_monotonic"] -= 2
                if change == "decoder":
                    bench.generation += 1
                elif change == "view":
                    bench.angle += .09
                elif change == "epoch":
                    bench.epoch += 1
            return observation

        monkeypatch.setattr(visit.navigator, "verify_stopped_view", verify)
        if change == "none":
            result = await visit.prepare_guard()
            assert len(captures) == 2 and captures[1] > captures[0]
            assert result["frame_geometry"]["capture_evidence"]["sequence"] == captures[1]
        else:
            with pytest.raises(PanoramaCaptureError):
                await visit.prepare_guard()
        assert not bench.commands


@pytest.mark.anyio
@pytest.mark.parametrize("fail", [False, True])
async def test_borrowed_control_opens_zoom_during_discovery_before_verifying_guard(monkeypatch, fail):
    bench = Bench(automatic=True)
    opening = asyncio.Event()
    closed = asyncio.Event()
    original = bench.acquire_with_capabilities

    async def acquire():
        await asyncio.wait_for(opening.wait(), timeout=1)
        if fail:
            raise PanoramaCaptureError("control_lost")
        return await original()

    @asynccontextmanager
    async def zoom(camera):
        assert camera is bench and not bench.commands
        opening.set()
        try:
            yield
        finally:
            closed.set()

    monkeypatch.setattr(bench, "acquire_with_capabilities", acquire)
    if fail:
        with pytest.raises(PanoramaCaptureError, match="control_lost"):
            async with bench.context(monkeypatch, observe_zoom=zoom):
                pytest.fail("No navigation after a failed acquisition")
    else:
        async with bench.context(monkeypatch, observe_zoom=zoom) as visit:
            assert bench.events == ["acquire"] and not closed.is_set()
            await visit.prepare_guard()
    assert closed.is_set() and not bench.commands and bench.events[-1] == "close"


@pytest.mark.anyio
async def test_zoom_opens_during_stationary_preparation_and_closes_before_control(monkeypatch):
    bench = Bench()
    stable = asyncio.Event()
    snapshot = bench.call
    state = []
    opening = asyncio.Event()

    async def read_idle(*args, **kwargs):
        await asyncio.wait_for(opening.wait(), timeout=1)
        result = await snapshot(*args, **kwargs)
        stable.set()
        return result

    @asynccontextmanager
    async def zoom(camera):
        assert camera is bench and bench.events == ["acquire"]
        opening.set()
        await asyncio.wait_for(stable.wait(), timeout=1)
        state.append("open")
        try:
            yield
        finally:
            assert "close" not in bench.events
            state.append("closed")

    monkeypatch.setattr(bench, "call", read_idle)
    async with bench.context(monkeypatch, observe_zoom=zoom):
        assert state == ["open"]
    assert state == ["open", "closed"]
    assert not bench.commands and bench.events[-1] == "close"


@pytest.mark.anyio
async def test_zoom_failure_prevents_dispatch_and_releases_control(monkeypatch):
    bench = Bench()

    reading = asyncio.Event()
    drained = asyncio.Event()

    async def pending_snapshot(*args, **kwargs):
        reading.set()
        try:
            await asyncio.Event().wait()
        finally:
            assert "close" not in bench.events
            drained.set()

    @asynccontextmanager
    async def unavailable(camera):
        await asyncio.wait_for(reading.wait(), timeout=1)
        raise PanoramaCaptureError("zoom_source_unavailable")
        yield

    monkeypatch.setattr(bench, "call", pending_snapshot)
    with pytest.raises(PanoramaCaptureError, match="zoom_source_unavailable"):
        async with bench.context(monkeypatch, observe_zoom=unavailable):
            pytest.fail("A missing zoom reader cannot authorize motion")
    assert drained.is_set()
    assert not bench.commands and bench.events[-1] == "close"


@pytest.mark.anyio
async def test_preset_preference_defers_protocol_discovery_until_a_pulse_is_needed(monkeypatch):
    bench = Bench("preset-candidate", continuous=True)
    async with bench.context(monkeypatch, prefer_preset=True) as visit:
        await visit.prepare_guard()
        assert "prepare_transport" not in bench.events
        await visit.outbound(ray(.13))
        assert bench.events.count("prepare_transport") == 1
        await visit.return_to_guard()


@pytest.mark.anyio
async def test_pulse_discovery_shares_passive_open_but_never_competes_with_idle(monkeypatch):
    bench = Bench(continuous=True)
    opening = asyncio.Event()
    prepared = asyncio.Event()
    read = bench.call

    async def prepare():
        await asyncio.wait_for(opening.wait(), timeout=1)
        await asyncio.sleep(0)
        prepared.set()
        return True

    async def snapshot(*args, **kwargs):
        assert prepared.is_set()
        return await read(*args, **kwargs)

    @asynccontextmanager
    async def zoom(camera):
        opening.set()
        yield

    monkeypatch.setattr(bench, "prepare_continuous_move", prepare)
    monkeypatch.setattr(bench, "call", snapshot)
    async with bench.context(monkeypatch, observe_zoom=zoom) as visit:
        await visit.prepare_guard()
    assert not bench.commands and bench.events[-1] == "close"
