"""Exercise the product round trip with one simulated head and two frame sources."""

from __future__ import annotations

import time
from types import SimpleNamespace

import numpy as np
import pytest

from test_camera_panorama_optical_navigation import Bench, ray
from toposync_ext_cameras import panorama_optical_navigation as navigation
from toposync_ext_cameras import panorama_optical_visit as visits
from toposync_ext_cameras.panorama import PanoramaService
from toposync_ext_cameras.panorama_optical_bindings import PointTrial, qualification
from toposync_ext_cameras.panorama_optical_decision import PointPlan, predict, same_subject
from toposync_ext_cameras.panorama_route_coverage import LensAlignment
from toposync_ext_cameras.panorama_zoom import ZoomPhoto
from toposync_ext_cameras.processing.panorama_mapping import image_pixel_to_ray, ray_to_panorama_pixel


class Head(Bench):
    coverage_mask = np.ones((360, 720), dtype=np.uint8)
    zoom_angle = .13
    _atomic = staticmethod(PanoramaService._atomic)
    _read = staticmethod(PanoramaService._read)

    def __init__(self, path, job, *, automatic=False):
        super().__init__(job, automatic=automatic)
        self.capture_service = self.panorama = self
        self.dependencies = SimpleNamespace(services=self)
        self.path = path
        self.visual = SimpleNamespace(sources=self, parking=self)
        self.trial_directions = {}
        self.zoom_open = False
        self.zoom_sequence = 0
        self.linked = []
        self.confirmations = []
        self.reconciliation_allowed = False
        self.return_lost = self.revoked = self.ambiguous = False

    def _recovery(self, camera_id):
        return self.path / "recovery.json"

    def _authorize(self, request, camera_id):
        assert camera_id == "front"

    async def _context(self, *args):
        return {}, {}, {}

    async def current(self, context):
        return self.record, {}, self

    async def _reference_window(self):
        frame = await super()._reference_window()
        frame["capture_evidence"].update(published_at=time.time(), received_monotonic=frame["received_monotonic"])
        return frame

    def has(self, name):
        return True

    async def call(self, name, **kwargs):
        if name == "cameras.control.automation_suspension":
            assert not self.automatic
            return {"revision": 1}
        if name == "ptz_attention.optical_recovery_confirmed":
            self.confirmations.append(kwargs)
            return self.reconciliation_allowed
        if name == "vision.detector.analyze_images":
            detection = dict(label="person", score=.94, bbox01=[.44, .28, .56, .72])
            return [[detection] * (2 if self.ambiguous else 1) for _ in range(2)]
        if name == "occurrences.attach_capture":
            self.linked.append(kwargs)
            return "stored"
        return await super().call(name, **kwargs)

    async def original_valid(self):
        return not self.revoked

    def require(self, **kwargs):
        assert kwargs["optical_observation"] == self.observation.target
        return self.observation

    def target(self, angle):
        center = ray(self.angle + angle)
        x = 479.5 + 650 * np.tan(angle)
        points = [(x-10, 249.5), (x+10, 249.5), (x+10, 289.5), (x-10, 289.5)]
        pose = dict(self.locate(None, {}), lens=self.lens)
        corners = [image_pixel_to_ray(a, b, self.lens, rotation_matrix=pose["rotation_matrix"]) for a,b in points]
        policy = self.record["policy"]
        self.observation = SimpleNamespace(
            center=center, corners=corners, image_box=(.45, .45, .47, .53),
            image=np.zeros_like(self.scene), episode_id="episode", located=pose, expires_at=time.time()+1.25,
            reference=self.record["reference"], motion_epoch=self.epoch, capture_evidence={"capture_instance":self.job,
            "generation":self.generation, "sequence":1}, target=dict(subject_category="person", area_id="street",
                occupancy_id="vehicle", subject_id="pedestrian", event_type="person_near_car.street",
                capture_instance=self.job, generation=self.generation, sequence=1, published_at=time.time()), **policy)
        return self.observation


class Zoom:
    def __init__(self, head, dependencies, **kwargs):
        self.head, self.dependencies = head, dependencies
        self.height, self.width = head.scene.shape[:2]
        self.request = SimpleNamespace(source_id="tele")

    async def open(self):
        self.head.zoom_open = True

    async def close(self):
        self.head.zoom_open = False

    def begin_outbound(self, *, point):
        assert point

    def frame(self):
        self.head.zoom_sequence += 1
        image = np.roll(self.head.scene, -round(self.head.angle * 3900), axis=1)
        image[0, 0] = self.head.zoom_sequence
        evidence = dict(capture_instance="tele", generation=1, sequence=self.head.zoom_sequence,
                        published_at=time.time(), received_monotonic=time.monotonic())
        return dict(image=image, capture_evidence=evidence, observed_at=evidence["published_at"],
                    received_monotonic=evidence["received_monotonic"])

    async def photo(self, stage, *, stopped_at, collect_pair=False):
        assert stopped_at < time.monotonic()
        frame = self.frame()
        return ZoomPhoto(dict(status="captured", source_id="tele", generation=1, sequence=self.head.zoom_sequence,
                              departure_view_confirmed=stage == "return" and not self.head.return_lost),
                         frame, comparison=self.frame() if collect_pair else None)


def pairing(*, wide, zoom, stable):
    assert stable and wide["image"].shape == zoom["image"].shape
    transform = np.array([[6.,0.,480.-6*479.5],[0.,6.,270.-6*269.5]])
    return LensAlignment((960,540), (960,540), transform, 1.), {}


@pytest.fixture
def setup(monkeypatch, tmp_path):
    record = dict(camera_id="front", source_id="wide", binding_id="a"*32, revision=1, zoom_source_id="tele",
                  trials=[], reference={"artifact_id": "street"}, policy=dict(
                      area_revisions={"street":"rev"}, model_id="model", pipeline_id="park", policy_digest="digest"))
    monkeypatch.setattr(visits, "ZoomObserver", Zoom)
    monkeypatch.setattr(visits, "align_stopped_pair", pairing)

    def create(job, *, angle=.13, automatic=False, recover=False, departure=0., direct=False, live_point=False):
        head = Head(tmp_path, job, automatic=automatic)
        head.record = record
        monkeypatch.setattr(navigation, "_Scan", lambda *args: head)
        options = {}
        if automatic:
            head.angle = departure
            if direct:
                record["policy"]["event_focus"] = {"profile_id": "test"}
            observation = head.target(angle - departure)
            areas = ("street",) if direct else ()
            observation.subject_areas = areas
            targets = observation.target
            result, _ = predict(record, head, observation, direct_area_ids=areas)
            assert result["decision"] != "observe", result
            def reserve(returning):
                return dict(command=len(head.commands)+1, returning=returning)
            record["policy"]["confidence"] = .25
            plan = PointPlan(dict(**result, expires_at=time.time()+10), same_subject(targets), 12, 1, direct_area_ids=areas)
            options.update(control=head.lease, plan=plan, target_provider=lambda: targets,
                           reservations=(lambda:reserve(False),lambda:reserve(True)), original_valid=head.original_valid,
                           original=dict(reference={}, episode_id="episode", category="person", camera_id="front",
                                         source_id="wide", capture_instance=job, capture_generation=3, frame_sequence=1))
        else:
            options.update(request=SimpleNamespace(state=SimpleNamespace()))
            if not recover:
                u, v = ray_to_panorama_pixel(ray(angle))
                options.update(trial=PointTrial(revision=1, request_id=job.ljust(16,"x"), u=u, v=v, live_point=live_point))
        return head, visits.OpticalVisit(head, tmp_path, record, {"id":"tele"}, head,
                                       tmp_path/(job+".json"), job, job, **options)
    return create


@pytest.mark.anyio
@pytest.mark.parametrize("response, restored", [(.11, True), (.13, False)])
async def test_short_departure_reports_measured_motion_without_claiming_arrival(setup, response, restored):
    head, visit = setup("short", angle=.026)
    head.continuous = True
    head.response = response
    result = await visit.run()
    stages = visit.entry["preparation_seconds"]
    assert 0 <= stages["acquired"] <= stages["idle"] <= stages["reference"] <= stages["position"] <= stages["ready"]
    assert result["reason"] == "optical_displacement_insufficient", str(result)
    assert result["movement_observed"] and not result["arrival_verified"] and not result["photo_verified"]
    assert result["outbound_commands"] == 1 and not head.record["trials"]
    # At 6x, the faster head's residual after its sole correction still exceeds tolerance.
    assert result["return_verified"] is restored and result["return_commands"] == 1, str(result)
    assert result["recovery_required"] is not restored
    if not restored:
        assert result["return_reason"] == "visual_control_resolution_unverified"


@pytest.mark.anyio
async def test_confirmed_guard_is_never_inferred_from_an_accepted_pulse(setup):
    head, trip = setup("first")
    head.return_lost = True
    result = await trip.run()
    assert result["photo_verified"] and result["arrival_verified"], result
    assert result["status"] == "failed" and result["recovery_required"] and not result["return_verified"]
    assert not head.record["trials"] and trip.recovery.exists()
    other, recovery = setup("check", recover=True)
    proof = await recovery.run()
    assert proof["return_verified"] and not proof["recovery_required"]
    assert not other.commands and not other.stop_count and not other.record["trials"]


@pytest.mark.anyio
@pytest.mark.parametrize("motion", ["settling", "moving", "changed"])
async def test_home_pair_can_finish_settling_only_in_the_original_epoch(setup, monkeypatch, motion):
    head, visit = setup("home-recheck")
    original = head.call
    sampled = False

    async def call(name, **kwargs):
        nonlocal sampled
        status = await original(name, **kwargs)
        if name == "cameras.control.snapshot" and head.zoom_sequence and not sampled:
            sampled = True
            status.update(geometry_safe=False, motion_state="moving" if motion == "moving" else "settling",
                          move_status="MOVING" if motion == "moving" else "IDLE",
                          last_physical_read={"outcome": "observed"})
            if motion == "changed":
                status["motion_epoch"] += 1
        return status

    monkeypatch.setattr(head, "call", call)
    result = await visit.run()
    assert sampled
    if motion == "settling":
        assert result["return_verified"] and result["arrival_verified"] and head.commands
    else:
        assert not head.commands
        assert result["reason"] == ("stop_unconfirmed" if motion == "moving" else "visual_origin_changed")


@pytest.mark.anyio
async def test_three_landmarks_then_auto_visit_same_subject_and_no_motion_control(setup):
    for index, angle in enumerate((.12, .13, .14)):
        for repetition in range(3):
            head, attempt = setup(f"trial-{index}-{repetition}", angle=angle)
            result = await attempt.run()
            assert result["status"] == "completed", result
            assert result["return_verified"] and result["arrival_verified"]
            assert result["commands"] == len(head.commands) == len(result["reservations"])
    assert qualification(head.record)
    auto, trip = setup("event", automatic=True)
    result = await trip.run()
    assert result["status"] == "completed", result
    assert result["movement_observed"] and result["return_verified"] and result["photo_verified"]
    assert len(auto.linked) == 1 and not trip.recovery.exists()
    parked, stay = setup("stay", automatic=True, angle=0.)
    result = await stay.run()
    assert result["status"] == "completed" and result["decision"] == "guard", result
    assert len(parked.linked) == 1 and not parked.commands and not parked.stop_count
    lost, unclear = setup("overlap", automatic=True)
    lost.ambiguous = True
    result = await unclear.run()
    assert result["return_verified"] and not result["photo_verified"] and not lost.linked, result
    revoked, refused = setup("revoked", automatic=True)
    revoked.revoked = True
    result = await refused.run()
    assert result["reason"] == "route_evidence_expired" and not revoked.commands and not revoked.linked

    interrupted, pending = setup("lost-on-return", automatic=True)
    interrupted.return_lost = True
    failed = await pending.run()
    assert failed["recovery_required"] and not failed["return_verified"]
    marker = interrupted._read(pending.recovery)
    assert marker["command_id"] == "lost-on-return" and marker["origin"] == "automatic"
    for authorized in (False, True):
        other, recovery = setup("verify-" + str(authorized), recover=True)
        other.reconciliation_allowed = authorized
        receipt = await recovery.run()
        assert receipt["return_verified"] and receipt["recovery_required"] is not authorized
        assert (receipt["status"] == "completed") is authorized
        assert len(other.confirmations) == 1 and not other.commands and not other.stop_count
        assert other.confirmations[0] == dict(
            camera_id="front", source_id="wide", zoom_source_id="tele", revision=1, binding_id="a"*32,
            command_id="lost-on-return", return_verified=True, physical_state="stopped")
        assert recovery.recovery.exists() is not authorized


@pytest.mark.anyio
@pytest.mark.parametrize("prepare_pulse", [True, False])
async def test_return_preset_does_not_defer_known_outbound_pulse_preparation(setup, prepare_pulse):
    head, visit = setup("prepare-outbound")
    head.continuous = True
    visit.record["guard_point"] = {"id": "home", "revision": 1}
    visit.plan = SimpleNamespace(prepare_pulse=prepare_pulse)

    async def before_home():
        assert ("prepare_transport" in head.events) is prepare_pulse
        raise visits.PanoramaCaptureError("cancelled_before_departure")

    async def original():
        pass

    visit._latest = lambda: None
    visit._original = original
    visit._home = before_home
    result = await visit.run()
    assert result["reason"] == "cancelled_before_departure" and not head.commands


@pytest.mark.anyio
async def test_guard_projection_rejection_logs_the_estimate_without_dispatch(setup):
    head, visit = setup("guard-projection")
    records = []
    head.motion_log = SimpleNamespace(record=lambda event, **fields: records.append(fields))
    visit.record["guard_point"] = {"id": "point", "revision": 1}

    async def references():
        return [dict(ray=ray(.012), destination={"preset_token": "private"})]

    visit._guard_references = references
    result = await visit.run()
    assert result["reason"] == "optical_guard_changed" and not head.commands
    assert records[-1]["stage"] == "finished"
    projection = records[-1]["guard_projection"]
    assert projection == visit.entry["guard_projection"]
    assert set(projection) == {"wide_error_pixels", "magnification", "estimated_zoom_error_pixels", "tolerance_pixels"}
    assert projection["magnification"] == 6.
    assert projection["estimated_zoom_error_pixels"] == pytest.approx(projection["wide_error_pixels"] * 6)
    assert projection["wide_error_pixels"] < projection["tolerance_pixels"] < projection["estimated_zoom_error_pixels"]


@pytest.mark.anyio
async def test_rejected_pair_identifies_stage_and_both_frame_ages_without_dispatch(setup, monkeypatch):
    def reject_pair(**kwargs):
        raise visits.PanoramaCaptureError("zoom_frame_unverified")

    head, visit = setup("bad-pair")
    monkeypatch.setattr(visits, "align_stopped_pair", reject_pair)
    result = await visit.run()
    assert result["reason"] == "zoom_frame_unverified" and not head.commands
    failed = visit.entry["checkpoints"]["home_failed"]
    assert failed["phase"] == "alignment"
    assert failed["timing"]["wide_age_seconds"] >= failed["timing"]["zoom_age_seconds"] >= 0
    assert failed["timing"]["zoom_wait_seconds"] >= 0


@pytest.mark.anyio
async def test_failed_arrival_logs_the_existing_readback_and_alignment_stage_before_return(setup, monkeypatch):
    head, visit = setup("unaligned-arrival")
    records = []
    visit.service.motion_log = SimpleNamespace(record=lambda event, **fields: records.append(fields))

    def reject_arrival(**kwargs):
        if head.commands:
            head.last_pose = {"native_pan": 1527, "unrelated": "ignored"}
            raise visits.PanoramaCaptureError("zoom_alignment_unverified")
        return pairing(**kwargs)

    monkeypatch.setattr(visits, "align_stopped_pair", reject_arrival)
    result = await visit.run()
    assert result["return_verified"] and not result["photo_verified"]
    failed, = [record for record in records if record.get("stage") == "arrival_failed"]
    assert failed["readback"] == {"native_pan": 1527}
    assert failed["phase"] == "alignment" and failed["reason"] == "zoom_alignment_unverified"
    assert failed["timing"]["zoom_wait_seconds"] >= 0


@pytest.mark.anyio
async def test_zoom_decodes_before_wide_reference_and_closes_on_preparation_failure(setup, monkeypatch):
    head, visit = setup("warm-zoom")
    observations = []

    async def reject_reference(scanner, *, read_position, prepared):
        assert read_position == head.position and callable(prepared)
        observations.append(head.zoom_open)
        raise visits.PanoramaCaptureError("stop_unconfirmed")

    monkeypatch.setattr(navigation, "observe_stopped_reference", reject_reference)
    result = await visit.run()
    assert observations == [True] and not head.zoom_open
    assert result["reason"] == "stop_unconfirmed" and not head.commands


@pytest.mark.anyio
async def test_off_center_zoom_preserves_measurement_and_return_without_qualifying(setup, monkeypatch):
    head, trip = setup("offset")
    errors = iter((240., 180.))
    monkeypatch.setattr(visits, "_marker_error", lambda *args: next(errors))
    result = await trip.run()
    assert result["reason"] == "zoom_point_unconfirmed"
    assert result["return_verified"] and not result["photo_verified"] and not head.record["trials"]
    rejected = trip.entry["checkpoints"]["marker_rejected"]
    assert rejected["departure_error_pixels"] == 240.
    assert rejected["error_pixels"] == 180.
    assert 0 < rejected["tolerance_pixels"] < 180.


@pytest.mark.anyio
@pytest.mark.parametrize("change", ["none", "epoch", "binding", "expired", "return_lost", "short_leg"])
async def test_only_a_stopped_round_trip_can_guide_the_next_trial_sign(setup, change, monkeypatch):
    def two_times_zoom(**_):
        transform = np.array([[2., 0., -479.], [0., 2., -269.]])
        return LensAlignment((960, 540), (960, 540), transform, 1.), {}

    monkeypatch.setattr(visits, "align_stopped_pair", two_times_zoom)
    first, trip = setup("probe-first", angle=.13)
    first.continuous = True
    first.return_lost = change == "return_lost"
    if change == "short_leg":
        # End the supervised leg after measured pulses, before confirming the marker.
        outbound = navigation.OpticalNavigation.outbound

        async def exhausted(visit, target):
            await outbound(visit, target)
            raise visits.PanoramaCaptureError("visual_navigation_budget_exhausted")

        monkeypatch.setattr(navigation.OpticalNavigation, "outbound", exhausted)
    result = await trip.run()
    if change == "short_leg":
        assert result["reason"] == "visual_navigation_budget_exhausted"
        assert not result["photo_verified"] and not first.record["trials"]
        monkeypatch.setattr(navigation.OpticalNavigation, "outbound", outbound)
    if first.return_lost:
        assert not result["return_verified"] and not first.trial_directions
        return
    assert result["return_verified"], str(result)
    assert len(trip.nav.navigator.observed_probe_directions()) >= 2
    assert first.trial_directions
    second, attempt = setup("probe-second", angle=-.13)
    second.trial_directions = first.trial_directions
    second.continuous = True
    second.epoch = first.epoch + int(change == "epoch")
    if change == "binding":
        second.record["revision"] += 1
    if change == "expired":
        for observation in first.trial_directions["front"][1]:
            observation["observed_monotonic"] -= 301
    await attempt.run()
    decision = attempt.entry["navigation"][0]["probe_direction_decision"]
    if change in {"none", "short_leg"}:
        assert decision["reason"] == "qualified_direction" and decision["votes"] >= 2
        assert second.commands[0][1] == -1
    else:
        assert decision["retained_observations"] == 0
    assert attempt.entry["navigation"][0]["kind"] == "probe"
