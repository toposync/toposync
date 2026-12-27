"""Approved-route service through the same real navigator as the supervised trials."""

import time
from copy import deepcopy
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import cv2
import numpy as np
import pytest

import test_camera_attention_routes as attention
from test_camera_attention_routes import BASE, JOB_ID, TRIALS, trial
from test_camera_panorama_attention import qualify
from test_camera_panorama_mapping import _ground_ray
from toposync_ext_cameras import panorama_attention_routes
from toposync_ext_cameras.panorama_capture import PanoramaCaptureError
from toposync_ext_cameras.panorama_route_coverage import LensAlignment, align_lenses, coverage_decision

rig, zoom = attention.rig, attention.zoom
pytestmark = pytest.mark.anyio


def _services(rig):
    return {call.args[0]: call.args[1] for call in rig.service.services.register.call_args_list}


def _target():
    return {"world_anchor": {"x": 3, "z": 2.7}, "subject_type": "person",
            "framing": {"camera_id": "camera", "source_id": "wide", "generation": 1,
                        "capture_instance": "reader", "sequence": 2, "published_at": time.time(),
                        "boundary_contact": False, "panorama": {
                            "job_id": JOB_ID, "revision": 2, "composition_id": "yard",
                            "source_artifact_id": "artifact", "geometry_digest": "geometry",
                            "center_ray": _ground_ray(3, 2.7), "corner_rays": [
                                _ground_ray(x, z) for x, z in ((2.9, 2.6), (2.9, 2.8), (3.1, 2.8), (3.1, 2.6))]}}}


async def _approve(rig, zoom, monkeypatch):
    # Uniform synthetic frames cannot register. The fit itself is exercised separately below.
    fit = LensAlignment((101, 81), (230, 220), np.array([[3., 0, -35], [0., 3, -10]]), .2)
    monkeypatch.setattr(panorama_attention_routes, "reference_alignment", lambda *_: fit)
    zoom.source["video"].update(width=230, height=220)
    photo = zoom.photo.side_effect

    def captured(stage, *, stopped_at):
        result = photo(stage, stopped_at=stopped_at)
        result.frame.update(image=cv2.resize(result.frame["image"], (230, 220)),
                            capture_evidence={"capture_instance": "tele", "generation": 2,
                                              "sequence": zoom.photo.call_count, "published_at": time.time()})
        return result

    zoom.photo.side_effect = captured
    async with rig.connect() as client:
        for _ in range(10):
            route = (await client.post(TRIALS, json=trial(zoom_source_id="telephoto"))).json()
            assert route["status"] == "passed"
        approval = await client.post(f"{BASE}/{route['id']}/approve", json={
            "revision": route["revision"], "coverage_confirmed": True, "zoom_gain_confirmed": True})
        assert approval.status_code == 200, approval.text
        rig.commands.clear()
        rig.service.camera_factory.reset_mock()
        rig.service.services.call = AsyncMock(return_value={
            "active_lease": {"lease_id": "borrowed", "fence": 4}, "automation_ready": True,
            "geometry_safe": True, "motion_state": "stable"})
        rig.context = dict(camera_id="camera", source_id="wide", composition_id="yard", element_id="element",
                           job_id=JOB_ID, revision=2, route_id=route["id"], route_revision=approval.json()["revision"])
        rig.resolve = _services(rig)["cameras.panorama.resolve_attention_route"]
        rig.execute = _services(rig)["cameras.panorama.run_attention_route"]
        check = _services(rig)["cameras.panorama.check_attention_route"]
        assert not rig.service._attention_qualified(rig.job)
        assert (await check(**rig.context))["reason"] == "attention_physical_qualification_required"
        qualify(rig.job)
        checked = await check(**rig.context)
        assert checked["status"] == "ready" and "private-" not in str(checked)
        ready = await rig.resolve(**rig.context, target=_target())
        assert ready["status"] == "ready", ready
        assert ready["attention_qualified"] and 0 < ready["outbound_seconds"] < 9
        assert ready["coverage"]["subject_visibility_verified"] is False
        rig.service.camera_factory.assert_not_called()
        ready.pop("coverage")
        return dict(destination=ready, lease_id="borrowed", fence=4, command_id=uuid4().hex,
                    target_provider=_target, original_valid=AsyncMock(return_value=True))


async def test_approved_pair_rechecks_live_origin_and_returns_without_requiring_the_old_target(rig, zoom, monkeypatch):
    options = await _approve(rig, zoom, monkeypatch)
    route = deepcopy(rig.job["_attention_routes"])
    outbound, returning = Mock(return_value={"id": 1}), Mock(return_value={"id": 2})

    def target():
        assert not rig.commands, "The subject observation cannot gate the return"
        return _target()

    options.update(command_reservation=outbound, return_command_reservation=returning, target_provider=target)
    result = await rig.execute(**options)
    assert result["status"] == "completed", result
    assert result["arrival_verified"] and result["return_verified"]
    assert not result["recovery_required"] and result["physical_state"] == "stopped"
    assert result["commands"] == 2 and rig.commands == ["private-door", "private-guard"]
    assert result["stages"][1]["zoom"]["capture_evidence"]["source_id"] == "telephoto"
    assert rig.job["_attention_routes"] == route
    outbound.assert_called_once()
    returning.assert_called_once()
    options["original_valid"].assert_awaited_once_with()
    assert rig.service.camera_factory.call_args.kwargs["borrowed_control"] == {"lease_id": "borrowed", "fence": 4}
    async with rig.connect():
        execute = _services(rig)["cameras.panorama.run_attention_route"]
        assert await execute(**options) == result
        assert rig.commands == ["private-door", "private-guard"]


async def test_rejects_unbound_or_stale_observation_and_never_uses_event_supplied_gain(rig, zoom, monkeypatch):
    options = await _approve(rig, zoom, monkeypatch)
    for changes in ({"revision": True}, {"revision": 1}, {"route_revision": 3},
                    {"element_id": "other"}, {"source_id": "other"}, {"route_id": "unknown"}):
        assert (await rig.resolve(**{**rig.context, **changes}, target=_target()))["status"] == "unavailable"
    for key, value in (("boundary_contact", True), ("published_at", time.time() - 2), ("camera_id", "other")):
        target = _target()
        target["framing"][key] = value
        assert (await rig.resolve(**rig.context, target=target))["status"] == "unavailable"
    target = _target()
    target.update(world_anchor={"x": 1, "z": 1}, coverage={"safe_fraction": 1})
    assert (await rig.resolve(**rig.context, target=target))["reason"] == "route_target_outside_region"
    options["destination"]["ray"] = _ground_ray(0, 0)
    assert (await rig.execute(**options))["commands"] == 0
    zoom.source["origin"]["profile_token"] = "changed"
    assert (await rig.resolve(**rig.context, target=_target()))["status"] == "unavailable"
    rig.service.camera_factory.assert_not_called()
    assert not rig.commands


@pytest.mark.parametrize("change", ["manual", "expired", "lost", "budget", "epoch"])
async def test_does_not_order_a_recall_to_obtain_or_recover_a_vetoed_origin(rig, zoom, monkeypatch, change):
    options = await _approve(rig, zoom, monkeypatch)
    if change == "manual":
        rig.view = rig.references[1]
    elif change == "lost":
        options["fence"] = 3
    elif change == "budget":
        options.update(command_reservation=lambda: None, return_command_reservation=lambda: {})
    else:
        next_target = _target()
        next_target["framing"]["generation"] = 2
        options["target_provider"] = Mock(side_effect=[_target(), None if change == "expired" else next_target])
    result = await rig.execute(**options)
    assert not rig.commands and result["status"] == "failed" and result["commands"] == 0, result
    assert "route_id" not in rig.job["_navigation_checkpoint"]
    if change != "lost":
        assert result["physical_state"] == "stopped" and not result["recovery_required"], result


@pytest.mark.parametrize("change", ["manual", "lost", "lost_reply"])
async def test_ambiguous_move_or_external_intervention_never_recalls_the_old_guard(rig, zoom, monkeypatch, change):
    options = await _approve(rig, zoom, monkeypatch)
    capture = zoom.photo.side_effect
    recall = rig.return_to.side_effect

    def photo(stage, **kwargs):
        output = capture(stage, **kwargs)
        if stage == "arrival":
            if change == "manual":
                rig.view = rig.references[0]
            else:
                rig.service.services.call.return_value["active_lease"]["fence"] += 1
        return output

    async def lose_reply(destination):
        await recall(destination)
        raise PanoramaCaptureError("movement_unconfirmed")

    if change == "lost_reply":
        rig.return_to.side_effect = lose_reply
    else:
        zoom.photo.side_effect = photo
    result = await rig.execute(**options)
    assert result["status"] == "failed" and result["commands"] == 1, result
    assert result["recovery_required"] and not result["return_verified"]
    assert (await rig.execute(**options))["status"] == "failed"
    assert rig.commands == ["private-door"]


def test_alignment_between_distinct_lenses_uses_held_out_image_regions():
    image = np.random.default_rng(4).integers(0, 255, size=(540, 960), dtype=np.uint8)
    zoom_image = cv2.resize(image[120:420, 240:720], (960, 600))
    alignment = align_lenses(image, zoom_image)
    np.testing.assert_allclose(alignment.matrix, [[2, 0, -480], [0, 2, -240]], atol=1.)
    with pytest.raises(PanoramaCaptureError, match="zoom_alignment_unverified"):
        align_lenses(image, np.zeros_like(zoom_image))


def test_lens_alignment_retains_the_low_contrast_center_and_rejects_a_reflection():
    # The two exposures share fine detail, but the wide lens also sees a
    # high-contrast surround that competes for the strongest keypoints.
    wide = np.random.default_rng(81).integers(0, 255, size=(900, 1600), dtype=np.uint8)
    center = wide[225:675, 400:1200]
    zoom_image = cv2.resize(center, (1600, 900))
    center[:] = 80 + center // 3

    alignment = align_lenses(wide, zoom_image)
    np.testing.assert_allclose(alignment.matrix, [[2, 0, -800], [0, 2, -450]], atol=1.)
    with pytest.raises(PanoramaCaptureError, match="zoom_alignment_unverified"):
        align_lenses(wide, cv2.flip(zoom_image, 1))


def test_subject_and_coverage_limits_have_distinct_vetoes():
    home = {"safe_margin_pixels": -1., "fraction": .45}
    destination = {"center_safe": True, "safe_margin_pixels": -1., "safe_fraction": .60, "scale": [1.15, 1.15]}
    assert coverage_decision(home, destination, "person") == "route_person_cropped"
    assert coverage_decision(home, destination, "car") == ""
    assert coverage_decision(home, {**destination, "safe_fraction": .59}, "car") == "route_car_cropped"
    assert coverage_decision(home, {**destination, "scale": [1.5, 1.14]}, "car") == "route_scale_gain_insufficient"
    assert coverage_decision(home, {**destination, "center_safe": False}, "car") == "route_target_off_center"
    assert coverage_decision({**home, "fraction": .46}, destination, "car") == "route_coverage_gain_insufficient"
    assert coverage_decision({**home, "safe_margin_pixels": 0}, destination, "car") == "route_home_already_covers"


def test_wide_high_resolution_preserves_native_detail_and_maps_back_to_full_frame_pixels():
    # The telephoto only sees the middle of the wide view. Halving the wide
    # frame first discards fine structure and loses the held-out matches.
    wide = np.random.default_rng(13).integers(0, 255, size=(2160, 3840), dtype=np.uint8)
    zoom_image = cv2.resize(wide[810:1350, 1440:2400], (1920, 1080))
    alignment = align_lenses(wide, zoom_image)
    np.testing.assert_allclose(alignment.matrix, [[2, 0, -2880], [0, 2, -1620]], atol=2.)
    assert alignment.wide_size == (3840, 2160)


async def test_fresh_priority_decisions_remain_available_during_preparation_and_dispatch_veto_is_final(
        rig, zoom, monkeypatch):
    options = await _approve(rig, zoom, monkeypatch)
    photo = zoom.photo.side_effect
    available = True
    latest = []

    async def refresh(stage, **kwargs):
        if stage == "home":
            latest.append(await rig.resolve(**rig.context, target=_target()))
        return photo(stage, **kwargs)

    async def veto(destination):
        nonlocal available
        available = False
        rig.dispatch_guard()
        pytest.fail("The transport must not receive a closed target")

    options["target_provider"] = lambda: _target() if available else None
    zoom.photo.side_effect = refresh
    rig.return_to.side_effect = veto
    result = await rig.execute(**options)
    assert latest[0]["status"] == "ready"
    assert result["status"] == "failed" and result["commands"] == 0
    assert result["reason"] == "attention_interest_expired" and not result["recovery_required"]
    assert not rig.commands


@pytest.mark.parametrize("blocked_leg", [1, 2])
async def test_external_change_in_the_last_frame_blocks_only_the_pending_recall(rig, zoom, monkeypatch, blocked_leg):
    from toposync_ext_cameras.panorama_scan import _Scan

    async with rig.connect() as client:
        move = _Scan._move

        async def supervised(scanner, command, **kwargs):
            assert "expected_frame" not in kwargs
            return await move(scanner, command, **kwargs)

        monkeypatch.setattr(_Scan, "_move", supervised)
        assert (await client.post(TRIALS, json=trial())).json()["status"] == "passed"
        monkeypatch.setattr(_Scan, "_move", move)
    options = await _approve(rig, zoom, monkeypatch)

    async def compare_origin(scanner, command, **kwargs):
        assert kwargs["expected_frame"] is scanner.last_frame
        if len(rig.commands) + 1 == blocked_leg:
            raise PanoramaCaptureError("correction_precondition_changed")
        return await move(scanner, command, **kwargs)

    monkeypatch.setattr(_Scan, "_move", compare_origin)
    result = await rig.execute(**options)
    assert result["status"] == "failed" and result["reason"] == "correction_precondition_changed"
    assert result["commands"] == len(rig.commands) == blocked_leg - 1
    assert result["recovery_required"] is (blocked_leg == 2)
    assert (await rig.execute(**options)) == result


async def test_lost_qualification_or_zoom_capture_identity_cannot_prove_a_new_trip(rig, zoom, monkeypatch):
    options = await _approve(rig, zoom, monkeypatch)
    rig.job.pop("_attention_qualification")
    assert (await rig.resolve(**rig.context, target=_target()))["reason"] == "attention_physical_qualification_required"
    assert (await rig.execute(**options))["reason"] == "attention_physical_qualification_required"
    rig.service.camera_factory.assert_not_called()
    qualify(rig.job)
    photo = zoom.photo.side_effect

    def missing_identity(stage, **kwargs):
        result = photo(stage, **kwargs)
        result.frame.pop("capture_evidence")
        return result

    zoom.photo.side_effect = missing_identity
    result = await rig.execute(**options)
    assert result["status"] == "failed" and result["reason"] == "zoom_frame_unverified"
    assert not rig.commands


async def test_rejects_damaged_mechanical_record_and_slow_photo_before_borrowing_control(rig, zoom, monkeypatch):
    options = await _approve(rig, zoom, monkeypatch)
    check = _services(rig)["cameras.panorama.check_attention_route"]
    stage = rig.job["_attention_routes"][rig.context["route_id"]]["trials"][0]["stages"][1]
    for field, value, reason in (("center_error_pixels", 12.5, "route_not_ready"),
                                 ("commands", 2, "route_not_ready"),
                                 ("photo_seconds", 9., "route_too_slow"),
                                 ("image_url", None, "zoom_reference_unavailable")):
        original = stage[field]
        stage[field] = value
        assert (await check(**rig.context))["reason"] == reason
        assert (await rig.resolve(**rig.context, target=_target()))["reason"] == reason
        assert (await rig.execute(**options))["reason"] == reason
        stage[field] = original
    rig.service.camera_factory.assert_not_called()
    rig.service.services.call.assert_not_awaited()


@pytest.mark.parametrize("revocation", [False, 1, None, OSError("unavailable")])
async def test_revoked_original_after_guard_verification_never_reserves_or_replays_a_command(
        rig, zoom, monkeypatch, revocation):
    options = await _approve(rig, zoom, monkeypatch)
    zoom.photo.reset_mock()
    original = options["original_valid"]
    original.side_effect = [revocation, True]
    options.update(command_reservation=Mock(return_value={}), return_command_reservation=Mock(return_value={}))
    result = await rig.execute(**options)
    assert result["reason"] == "route_evidence_expired"
    assert result["commands"] == 0 and result["physical_state"] == "stopped" and not result["recovery_required"]
    assert zoom.photo.await_args.args == ("home",)
    assert await rig.execute(**options) == result
    original.assert_awaited_once_with()
    options["command_reservation"].assert_not_called()
    options["return_command_reservation"].assert_not_called()
    assert not rig.commands


def test_lens_alignment_recovers_faint_texture_but_rejects_unrelated_exposures():
    random = np.random.default_rng(72)
    wide = 100 + random.integers(0, 255, size=(540, 960), dtype=np.uint8) // 12
    zoom = cv2.resize(wide[120:420, 240:720], (960, 600))
    alignment = align_lenses(wide, zoom)
    np.testing.assert_allclose(alignment.matrix, [[2, 0, -480], [0, 2, -240]], atol=1.)
    unrelated = 100 + random.integers(0, 255, size=zoom.shape, dtype=np.uint8) // 12
    with pytest.raises(PanoramaCaptureError, match="zoom_alignment_unverified"):
        align_lenses(wide, unrelated)


def test_alignment_redistributes_sparse_matches_before_fitting():
    random = np.random.default_rng(49)
    wide = random.integers(0, 255, size=(1080, 1920), dtype=np.uint8)
    center = wide[270:810, 480:1440]
    zoom = center.copy()
    # A small textured corner leaves too few matches for the global fit
    # after reserving independent blocks for validation.
    center[:] = 100 + zoom // 12
    center[:100, :100] = zoom[:100, :100]
    alignment = align_lenses(wide, zoom)
    np.testing.assert_allclose(alignment.matrix, [[1, 0, -480], [0, 1, -270]], atol=1.)


def test_alignment_recovers_texture_outside_a_strong_band_but_requires_shared_detail():
    # The surround competes for the wide lens's feature budget. Only the
    # upper quarter of the common field retains its original contrast.
    random = np.random.default_rng(149)
    wide = random.integers(0, 255, size=(1080, 1920), dtype=np.uint8)
    center = wide[270:810, 480:1440]
    zoom = center.copy()
    center[130:] = 100 + center[130:] // 10

    alignment = align_lenses(wide, zoom)
    np.testing.assert_allclose(alignment.matrix, [[1, 0, -480], [0, 1, -270]], atol=1.)

    # Even hundreds of correct matches in the top band alone are insufficient.
    zoom[130:] = random.integers(0, 255, size=zoom[130:].shape, dtype=np.uint8)
    with pytest.raises(PanoramaCaptureError, match="zoom_alignment_unverified"):
        align_lenses(wide, zoom)


@pytest.mark.parametrize("distributed", [False, True])
def test_sparse_high_resolution_alignment_retries_at_reduced_descriptor_scale(monkeypatch, distributed):
    from toposync_ext_cameras import panorama_route_coverage as coverage

    wide = np.random.default_rng(331).integers(0, 256, size=(720, 1280), dtype=np.uint8)
    zoom = cv2.resize(wide[90:630, 160:1120], (1920, 1080))
    fit = coverage._fit_lenses

    def sparse(first, second, **kwargs):
        if "zoom_limit" not in kwargs or (distributed and kwargs.get("grid") != 3):
            raise coverage._InsufficientSupport("zoom_alignment_unverified")
        return fit(first, second, **kwargs)

    monkeypatch.setattr(coverage, "_fit_lenses", sparse)
    result = align_lenses(wide, zoom)
    assert result.zoom_size == (1920, 1080)
    np.testing.assert_allclose(result.matrix, [[2, 0, -319.5], [0, 2, -179.5]], atol=1.)
    with pytest.raises(PanoramaCaptureError, match="zoom_alignment_unverified"):
        align_lenses(wide, cv2.flip(zoom, 1))
