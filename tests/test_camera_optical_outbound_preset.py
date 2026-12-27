"""The same prepared preset as a panorama click, with independent proof for an event."""

import json
import time
from unittest.mock import AsyncMock

import numpy as np
import pytest

from test_camera_optical_visit import setup as setup
from test_camera_panorama_optical_navigation import Bench, ray, rotation
from toposync_ext_cameras.panorama_capture import PanoramaCaptureError
from toposync_ext_cameras.panorama_navigation import plan_native_approach


def point(angle, token, zoom=5211):
    return dict(id=token, revision=1, ray=ray(angle), rotation_matrix=rotation(angle),
                destination=dict(kind="preset", preserve_zoom=True, preset_token=token,
                                 optical_state=dict(source="Reolink.GetZoomFocus", position=zoom, minimum=1000, maximum=6000)))


class PresetBench(Bench):
    def __init__(self, job="trial", **options):
        super().__init__(job, continuous=True, **options)
        self.guard = point(0, "home")
        self.north = point(.13, "north")
        self.catalog = [self.guard, point(.129, "other-lens", 6000), self.north]
        self.recalls = []
        self.bind_reference_destination = AsyncMock()
        self.verify_bound_preset = AsyncMock()
        self.verify_return_optical_state = AsyncMock()
        self.before_recall = lambda: None
        self.actual = .13

    async def prepare(self, visit):
        self.visit = visit
        await visit.prepare_guard()
        await visit.prepare_preset(self.guard, 4.)
        visit.navigator.observe_native_reference = self.move

    async def move(self, destination, **kwargs):
        token = destination["preset_token"]
        if token == "north":
            assert kwargs["route_stop_candidate"] is not None
            assert self.last_frame is self.visit.navigator.route_origin_frame
            self.last_frame = await self.refresh_stopped_frame()
            self.before_recall()
            self.dispatch_guard()
        self.recalls.append(token)
        self.angle = self.actual if token == "north" else 0.
        self.epoch += 2
        self.last_stop_accepted_monotonic = time.monotonic()
        self.last_stop_receipt = dict(motion_epoch=self.epoch, command_id="stop")
        self.last_frame = await self.refresh_stopped_frame()
        self.last_movement_observation = dict(command_outcome="accepted", stop_command_accepted=True,
            physical_state="stopped", outcome="capture_stable",
            command_receipt=dict(command_id=self.job + token, accepted=True, stale_after_execution=False))

    async def recall(self, navigator, reference):
        assert reference == self.north
        return await navigator.approach_reference(reference["destination"], reference["ray"], purpose="route")

    async def restore(self, navigator, target):
        return await navigator.approach_reference(self.guard["destination"], target, purpose="route")


@pytest.mark.anyio
async def test_direct_event_uses_live_planner_without_a_sample_at_destination(monkeypatch):
    head = PresetBench("direct", automatic=True)
    async with head.context(monkeypatch, prefer_preset=True) as visit:
        await head.prepare(visit)
        target = ray(.129)
        visit.plan_live_point(target)
        visit.plan_preset(target, head.catalog, head.recall)
        result = await visit.outbound(target)
        assert result["movement_observed"] and result["commands"] == 1
        detached = await visit.detach_return()
        assert detached.preset_return and detached.samples is None
        await visit.return_to_guard(recall=head.restore)
        assert head.recalls == ["north", "home"]
        assert visit.export_response() is None


@pytest.mark.anyio
@pytest.mark.parametrize("changed", [False, True])
async def test_late_preset_remeasures_a_new_stopped_frame_without_recalling(monkeypatch, changed):
    head = PresetBench("late", automatic=True)
    async with head.context(monkeypatch, prefer_preset=True) as visit:
        await head.prepare(visit)
        target = ray(.129)
        visit.plan_live_point(target)
        visit.plan_preset(target, head.catalog, head.recall)
        depart = visit._preset_departure

        async def delayed(target):
            observed = await depart(target)
            if changed:
                head.angle = 0.
            return {**observed, "stopped_at": time.monotonic() - 2}

        monkeypatch.setattr(visit, "_preset_departure", delayed)
        if changed:
            with pytest.raises(PanoramaCaptureError, match="visual_route_off_center"):
                await visit.outbound(target)
        else:
            observed = await visit.outbound(target)
            assert observed["stopped_at"] == head.last_frame["received_monotonic"]
            assert observed["commands"] == 1
        assert head.recalls == ["north"]


@pytest.mark.anyio
@pytest.mark.parametrize("same_image", [False, True])
async def test_direct_preset_can_cross_disjoint_views_but_cannot_ignore_a_stationary_image(monkeypatch, same_image):
    head = PresetBench("disjoint", automatic=True)
    original = head.scene
    other = np.random.default_rng(184).integers(0, 256, original.shape, dtype=np.uint8)
    refresh = head.refresh_stopped_frame

    async def stopped():
        frame = await refresh()
        if head.angle:
            frame["image"] = original if same_image else other
        return frame

    head.refresh_stopped_frame = stopped
    async with head.context(monkeypatch, prefer_preset=True) as visit:
        await head.prepare(visit)
        target = ray(.129)
        visit.plan_live_point(target)
        visit.plan_preset(target, head.catalog, head.recall)
        if same_image:
            with pytest.raises(PanoramaCaptureError, match="motion_not_observed|optical_displacement_insufficient"):
                await visit.outbound(target)
        else:
            result = await visit.outbound(target)
            assert result["movement_observed"] and result["commands"] == 1
            assert visit.navigator.trace[0]["panorama_shift_radians"] == pytest.approx(head.actual)
            await visit.return_to_guard(recall=head.restore)
            assert head.recalls == ["north", "home"]


@pytest.mark.anyio
async def test_preset_round_trips_are_independent_of_pulses_and_pin_revision(monkeypatch):
    samples = []
    for i in range(3):
        head = PresetBench(f"trial-{i}")
        async with head.context(monkeypatch, prefer_preset=True) as visit:
            await head.prepare(visit)
            target = ray(.129)
            plan = plan_native_approach(head, dict(rotation_matrix=rotation(0)), target, [head.north])
            assert plan[0] == head.north
            visit.plan_preset(target, head.catalog, head.recall)
            result = await visit.outbound(target)
            assert result["movement_observed"] and result["commands"] == 1
            assert not visit.export_response()
            await visit.return_to_guard(recall=head.restore)
            assert head.recalls == ["north", "home"] and not head.commands
            assert "prepare_transport" not in head.events
            assert head.reservations == ["outbound", "return"]
            samples.append(json.loads(json.dumps(visit.export_response())))
    for changed in (True, False):
        head = PresetBench("event", automatic=True)
        async with head.context(monkeypatch) as visit:
            await head.prepare(visit)
            assert not visit.use_response(samples[:2])
            assert not visit.use_response([samples[0], samples[0], samples[2]])
            assert not visit.use_response([*samples[:2], dict(samples[2], preset_digest="wrong")])
            duplicate = dict(samples[2], preset_command=samples[0]["preset_command"])
            assert not visit.use_response([*samples[:2], duplicate])
            assert visit.use_response(samples, qualified_target=target)
            if changed:
                head.north["revision"] += 1
                with pytest.raises(PanoramaCaptureError, match="route_points_changed"):
                    visit.plan_preset(target, head.catalog, head.recall)
                assert not head.reservations
                continue
            visit.plan_preset(target, head.catalog, head.recall)
            await visit.outbound(target)
            await visit.return_to_guard(recall=head.restore)
            assert head.recalls == ["north", "home"] and visit.export_response() is None


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["unchanged", "subject", "owner", "generation", "stale", "rewound", "uncertain"])
async def test_preset_never_retries_or_pulses_after_unsafe_dispatch(monkeypatch, case):
    head = PresetBench()
    async with head.context(monkeypatch) as visit:
        await head.prepare(visit)

        def interrupt():
            if case == "subject":
                head.valid = False
            elif case == "owner":
                head.owner = False
            elif case == "generation":
                head.generation += 1
            elif case == "stale":
                head.last_frame["received_monotonic"] -= 2.
            elif case == "rewound":
                head.last_frame["capture_evidence"]["sequence"] -= 2
            elif case == "uncertain":
                raise PanoramaCaptureError("stop_unconfirmed")
        head.before_recall = interrupt
        if case == "unchanged":
            head.actual = 0.
        visit.plan_preset(ray(.13), head.catalog, head.recall)
        with pytest.raises(PanoramaCaptureError):
            await visit.outbound(ray(.13))
        assert not head.commands and not visit.export_response()
        assert head.recalls == (["north"] if case in ("generation", "unchanged") else [])
        assert head.dispatch_guard is None


@pytest.mark.anyio
async def test_no_useful_preset_keeps_original_pulse_path(monkeypatch):
    head = PresetBench()
    async with head.context(monkeypatch) as visit:
        await head.prepare(visit)
        visit.plan_preset(ray(-.13), head.catalog, head.recall)
        await visit.outbound(ray(-.13))
        assert head.commands and not head.recalls


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["stable", "changed", "lost"])
async def test_cold_reference_preserves_fenced_idle_or_aborts(monkeypatch, case):
    import asyncio
    from toposync_ext_cameras import panorama_optical_navigation as optical

    head = PresetBench()
    probe = asyncio.Event()
    closed = asyncio.Event()
    original = head._reference_window

    async def cold_reference():
        try:
            await asyncio.wait_for(probe.wait(), 2)
            return await original()
        finally:
            closed.set()

    async def observation(camera, owner):
        owner()
        probe.set()
        if case == "lost":
            raise PanoramaCaptureError("stop_unconfirmed")
        return head.epoch + int(case == "changed")

    monkeypatch.setattr(optical, "_idle_epoch", observation)
    head._reference_window = cold_reference
    action = optical._observe_guard(optical.observe_stopped_reference(head), head, head._check, head.epoch)
    if case == "stable":
        await action
        assert head.last_frame
    else:
        reason = "visual_origin_changed" if case == "changed" else "stop_unconfirmed"
        with pytest.raises(PanoramaCaptureError, match=reason):
            await action
    assert closed.is_set() and not head.commands and not head.recalls


def test_changed_route_cannot_complete_previous_method_or_multiply_marks():
    from toposync_ext_cameras.panorama_optical_bindings import qualification_progress

    trials = []
    for index, (digest, passes) in enumerate(zip(
        [None, None, "a", "a", "b", "b", "b", None], [1, 2, 1, 2, 1, 2, 3, 1], strict=True,
    )):
        response = {"preset_digest": digest * 64} if digest else {"axes": {"pan": {}}}
        trials.append(dict(id=str(index), response=response, arrival_alignment={"ok": True},
                           photo_seconds=1., error_pixels=2., point=[.3, .4]))
        assert qualification_progress({"trials": trials})["passes"] == [passes]


@pytest.mark.anyio
async def test_useful_approach_cannot_train_pulse_or_direct_proof(monkeypatch):
    head = PresetBench()
    async with head.context(monkeypatch) as visit:
        await head.prepare(visit)
        target = ray(.17)
        visit.plan_preset(target, head.catalog, head.recall)
        assert head.checkpoint["optical_preset_selection"]["purpose"] == "approach"
        budget = visit.navigator.maximum_commands
        try:
            await visit.outbound(target)
        except PanoramaCaptureError as error:
            assert error.code in {"visual_navigation_budget_exhausted", "visual_arrival_unconfirmed"}
        assert visit.navigator.maximum_commands == budget
        assert head.recalls == ["north"] and len(head.commands) == 1
        await visit.return_to_guard(recall=head.restore)
        assert head.recalls == ["north", "home"]
        assert visit.export_response() is None


@pytest.mark.anyio
async def test_three_native_marks_to_automatic_photo_and_return(monkeypatch, setup):
    from test_camera_optical_visit import Head
    from toposync_ext_cameras.panorama import PanoramaService, _digest
    from toposync_ext_cameras.panorama_optical_bindings import qualification

    class NativeHead(Head, PresetBench):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.visual.reference = AsyncMock(return_value=({}, None))
            self.bound_guard = AsyncMock(return_value=self.guard)
            self.prepared_references = AsyncMock(return_value=self.catalog)

        async def visit_reference(self, camera, navigator, *args):
            self.visit = self.trip.nav
            navigator.observe_native_reference = self.move
            return await PanoramaService.visit_reference(self, camera, navigator, *args)

    monkeypatch.setattr("test_camera_optical_visit.Head", NativeHead)

    def create(job, **options):
        head, trip = setup(job, **options)
        head.trip = trip
        head.record.update(selection=_digest({}), guard_point={"id": "home", "revision": 1})
        if head.automatic:
            trip.callbacks = (lambda: dict(command=1, returning=False), lambda: dict(command=2, returning=True))
        return head, trip

    for index, angle in enumerate((.12, .13, .14)):
        for repetition in range(3):
            head, trip = create(f"native-{index}-{repetition}", angle=angle)
            assert not qualification(head.record)
            result = await trip.run()
            assert result["status"] == "completed", result
            assert head.recalls == ["north", "home"] and not head.commands
            assert "prepare_transport" not in head.events
            assert trip.entry["preset_selection"]["purpose"] == "destination"
    assert qualification(head.record)
    head, trip = create("native-event", automatic=True)
    result = await trip.run()
    assert result["status"] == "completed", result
    assert result["return_verified"] and result["photo_verified"] and len(head.linked) == 1
    assert head.recalls == ["north", "home"] and not head.commands
    assert "prepare_transport" not in head.events
    assert result["reservations"] == [1, 2] and not trip.recovery.exists()


@pytest.mark.anyio
@pytest.mark.parametrize("missing", ["accepted", "command_id", "stale_after_execution"])
async def test_incomplete_receipt_never_authorizes_a_following_pulse(monkeypatch, missing):
    head = PresetBench()
    async with head.context(monkeypatch) as visit:
        await head.prepare(visit)

        async def incomplete(destination, **options):
            await head.move(destination, **options)
            del head.last_movement_observation["command_receipt"][missing]

        visit.navigator.observe_native_reference = incomplete
        visit.plan_preset(ray(.17), head.catalog, head.recall)
        with pytest.raises(PanoramaCaptureError, match="movement_unconfirmed"):
            await visit.outbound(ray(.17))
        assert head.recalls == ["north"] and not head.commands
        assert not visit.export_response()


@pytest.mark.anyio
async def test_only_incompatible_zoom_does_not_replace_existing_pulse_route(monkeypatch):
    head = PresetBench()
    async with head.context(monkeypatch) as visit:
        await head.prepare(visit)
        visit.plan_preset(ray(.129), head.catalog[:-1], head.recall)
        assert head.checkpoint["optical_preset_selection"]["candidates"] == 0
        await visit.outbound(ray(.129))
        assert head.commands and not head.recalls


@pytest.mark.anyio
@pytest.mark.parametrize("angle, reaches", [(.16, True), (.17, False)])
async def test_event_refines_one_measured_preset_with_independent_pulse_trials(monkeypatch, angle, reaches):
    presets, pulses = [], []
    for index in range(3):
        head = PresetBench(f"preset-{index}")
        async with head.context(monkeypatch) as visit:
            await head.prepare(visit)
            visit.plan_preset(ray(.13), head.catalog, head.recall)
            await visit.outbound(ray(.13))
            await visit.return_to_guard(recall=head.restore)
            presets.append(visit.export_response())
        bench = Bench(f"pulse-{index}", continuous=True)
        async with bench.context(monkeypatch) as visit:
            await visit.prepare_guard()
            await visit.outbound(ray(.13))
            await visit.return_to_guard()
            pulses.append(visit.export_response())
    head = PresetBench("event", automatic=True)
    async with head.context(monkeypatch, prefer_preset=True) as visit:
        await head.prepare(visit)
        target = ray(angle)
        assert visit.use_response(presets, qualified_target=target)
        assert not visit.prepare_refinement(presets)
        assert not visit.prepare_refinement(pulses[:2])
        assert not visit.prepare_refinement([*pulses[:2], dict(pulses[2], binding="changed")])
        assert not visit.prepare_refinement([*pulses[:2], dict(pulses[2], job_id=presets[0]["job_id"])])
        assert visit.prepare_refinement(pulses)

        async def prepare_after_recall():
            assert head.recalls == ["north"] and not head.commands
            head.events.append("prepare_transport")

        head.prepare_continuous_move = prepare_after_recall
        visit.plan_preset(target, head.catalog, head.recall)
        assert head.checkpoint["optical_preset_selection"]["purpose"] == "approach"
        if reaches:
            arrived = await visit.outbound(target)
            assert arrived["movement_observed"] and arrived["commands"] == 2
        else:
            with pytest.raises(PanoramaCaptureError, match="visual_navigation_budget_exhausted"):
                await visit.outbound(target)
        assert head.recalls == ["north"] and len(head.commands) == 1
        await visit.return_to_guard(recall=head.restore)
        assert head.recalls == ["north", "home"] and visit.export_response() is None
