"""Source, area, angular qualification and single-subject decisions without a device."""

from copy import deepcopy
from dataclasses import replace
import time

import numpy as np
import pytest

from toposync.runtime.config_store import Pipeline
from toposync_ext_cameras.optical_observations import OpticalObservation
from toposync_ext_cameras.panorama_capture import PanoramaCaptureError
from toposync_ext_cameras.panorama_optical_bindings import (
    REPETITIONS, alignment_data, alignment_from, guard_pixel, pipeline_binding, qualification,
    qualified_marks, source_reference,
)
from toposync_ext_cameras.panorama_optical_decision import PointPlan, predict, same_subject
from toposync_ext_cameras.panorama_optical_geometry import optical_view
from toposync_ext_cameras.processing.optical_framing import source_box
from toposync_ext_cameras.processing.panorama_mapping import image_pixel_to_ray, panorama_pixel_to_ray

import test_camera_panorama_optical_geometry as geometry
from test_camera_parking_optical import graph


scene = geometry.scene
REFERENCE = {"artifact_id": "pano", "revision": 3, "geometry_digest": "digest"}


def _pipeline():
    return Pipeline(name="street", graph=graph("profile"))


def _marks(alignment):
    samples = []
    for index, (x, y) in enumerate(((140, 10), (170, 10), (170, 40), (-170, -30))):
        for attempt in range(REPETITIONS):
            samples.append(dict(id=f"trial-{index}-{attempt}", point=[index / 10, .5], pixel=[x, y],
                                photo_seconds=1. + index + attempt / 2, error_pixels=1. + index,
                                response={"pan": {"measured": True}}, arrival_alignment=alignment_data(alignment)))
    return samples


@pytest.fixture
def record(scene):
    lens = scene["localizer"].lens
    pose = scene["origin"]
    axis = image_pixel_to_ray(lens["cx"], lens["cy"], lens, rotation_matrix=pose["rotation_matrix"])
    policy = pipeline_binding(_pipeline(), "one", "wide", REFERENCE)
    return dict(reference=REFERENCE, policy=policy, trials=_marks(scene["alignment"]), guard={
        "ray": axis, "rotation_matrix": pose["rotation_matrix"], "alignment": alignment_data(scene["alignment"])})


def _observation(scene, record, *, x=640, y=290, category="person", height=84):
    lens = scene["localizer"].lens
    pose = dict(scene["origin"], lens=lens, status="localized", validation_matches=20, inlier_fraction=.95)
    size = [lens["width"], lens["height"]]
    box = np.asarray([x-20, y-height/2, x+20, y+height/2]) / (np.tile(size, 2)-1)
    transform = {"image_size": size, "source_size": size, "to_source": np.eye(3).tolist()}
    center, *corners = source_box(transform, box).rays(transform, pose)
    policy = record["policy"]
    evidence = dict(capture_instance="reader", generation=2, sequence=4, published_at=time.time())
    return OpticalObservation(
        camera_id="one", source_id="wide", located=pose, center=center, corners=tuple(corners),
        target=dict(area_id="front", subject_id="one", subject_category=category, occupancy_id="new", **evidence,
                    event_type="person_near_car.front" if category == "person" else "car_arrival.front"),
        reference=dict(REFERENCE), area_revisions=deepcopy(policy["area_revisions"]),
        pipeline_id=policy["pipeline_id"], policy_digest=policy["policy_digest"], model_id=policy["model_id"],
        motion_epoch=5, expires_at=time.time() + 1.25, capture_evidence=evidence, geometry=transform,
        base=center, error_radians=.01, box=tuple(box), image_box=tuple(box), episode_id="episode",
        image=np.zeros((size[1], size[0], 3), np.uint8))


def test_pipeline_policy_pins_geometry_source_model_and_area_masks():
    binding = dict(id="pano", revision=3, geometry={"projection": "equirectangular", "model_digest": "digest"})
    assert source_reference(binding) == REFERENCE
    with pytest.raises(PanoramaCaptureError, match="source_panorama_geometry_incompatible"):
        source_reference({**binding, "geometry": {"projection": "image_plane"}})
    pipeline = _pipeline()
    policy = pipeline_binding(pipeline, "one", "wide", REFERENCE)
    assert policy["pipeline_id"] == "street" and policy["model_id"] == "model"
    assert list(policy["area_revisions"]) == ["front"]
    assert pipeline_binding(pipeline, "other", "wide", REFERENCE) is None
    assert pipeline_binding(pipeline, "one", "other", REFERENCE) is None
    assert pipeline_binding(pipeline, "one", "wide", {**REFERENCE, "revision": 4}) is None
    nodes = {node["operator"]: node for node in pipeline.graph["nodes"]}
    nodes["camera.parking_activity"]["config"]["areas"][0]["region"]["strokes"][0]["diameter01"] = .1
    changed = pipeline_binding(pipeline, "one", "wide", REFERENCE)
    assert changed["area_revisions"] != policy["area_revisions"]
    assert changed["policy_digest"] != policy["policy_digest"]
    pipeline.graph["nodes"].append(deepcopy(nodes["vision.detect"]))
    assert pipeline_binding(pipeline, "one", "wide", REFERENCE) is None


def test_only_repeated_samples_in_a_tested_direction_qualify_and_determine_the_worst_cost(record):
    assert len(qualified_marks(record)) == 4
    assert qualification(record) is True
    proof = qualification(record, [160, 20])
    assert proof.duration == 4. and proof.arrival_error == 3.
    assert all(trial["pixel"] == [170, 10] for trial in proof.samples)
    assert proof.remaining_duration == 4.
    for trial in record["trials"]:
        trial["preparation_seconds"] = .5
    assert qualification(record, [160, 20]).remaining_duration == 3.5
    assert qualification(record, [151, 12]).samples[-1]["pixel"] == [140, 10]
    assert qualification(record, [161, 15]).samples[-1]["pixel"] == [170, 10]
    assert qualification(record, [171, 20]) is None
    assert qualification(record, [-160, 20]) is None
    assert qualification(record, [160, -20]) is None
    assert qualification(record, [90, 5]) is None
    # One tested point on the opposite side covers that exact point only.
    assert qualification(record, [-170, -30]).duration == 5.
    assert qualification(record, [-169, -30]) is None
    assert qualification({"trials": record["trials"][:2 * REPETITIONS]}) is None


@pytest.mark.parametrize("change", ["duplicate", "missing_response", "missing_alignment", "too_slow", "impossible_clock", "bad_error"])
def test_invalid_trials_do_not_complete_a_mark(record, change):
    first = record["trials"][0]
    if change == "duplicate":
        first["id"] = record["trials"][1]["id"]
    elif change == "missing_response":
        first.pop("response")
    elif change == "missing_alignment":
        first.pop("arrival_alignment")
    elif change == "too_slow":
        first["photo_seconds"] = 9.
    elif change == "impossible_clock":
        first["preparation_seconds"] = first["photo_seconds"]
    else:
        first["error_pixels"] = float("nan")
    assert len(qualified_marks(record)) == 3
    assert qualification(record, [160, 20]) is None


def test_direct_point_requires_subject_inside_authorized_area_even_with_vehicle(scene, record):
    from dataclasses import replace
    from toposync_ext_cameras.panorama_capture import PanoramaCaptureError

    record["guard_point"] = {"id": "return", "revision": 1}
    record["policy"]["event_focus"] = {"profile_id": "test"}
    observation = _observation(scene, record, x=690)
    areas = (observation.target["area_id"],)
    with pytest.raises(PanoramaCaptureError, match="optical_area_unconfirmed"):
        predict(record, scene["localizer"], observation, direct_area_ids=areas)
    observation = replace(observation, subject_areas=areas)
    result, (_, proof) = predict(record, scene["localizer"], observation, direct_area_ids=areas)
    assert result["decision"] == "move" and proof is None
    assert result["reason"] == "optical_direct_point"
    with pytest.raises(PanoramaCaptureError, match="optical_area_unconfirmed"):
        predict(record, scene["localizer"], observation, direct_area_ids=("other",))


def test_direct_point_uses_one_verified_home_and_never_prices_an_interpolated_route(scene, record):
    record["guard_point"] = {"id": "return", "revision": 1}
    record["policy"]["event_focus"] = {"profile_id": "test"}
    observation = _observation(scene, record, x=690)
    areas = (observation.target["area_id"],)
    observation = replace(observation, subject_areas=areas)
    trial = dict(record["trials"][0], photo_seconds=13., response=None)
    record["trials"] = [trial]
    assert not qualification(record)
    decision, (_, proof) = predict(record, scene["localizer"], observation, direct_area_ids=areas)
    assert decision["decision"] == "move" and proof is None and decision["outbound_seconds"] == 13.
    record["trials"] = []
    assert predict(record, scene["localizer"], observation, direct_area_ids=areas)[0]["decision"] == "observe"


def test_qualified_projection_uses_selected_person_and_charged_worst_error(scene, record):
    localizer = scene["localizer"]
    observation = _observation(scene, record)
    result, (aim, proof) = predict(record, localizer, observation)
    assert result["decision"] == "move" and result["reason"] == "optical_point_ready"
    assert result["outbound_seconds"] == proof.duration == 4.
    assert result["target_coverage"] > result["guard_coverage"] + .15
    assert aim["transfer_verified"] and aim["center_error_pixels"] < .01
    assert aim["coverage"]["arrival"]["error_pixels"] == pytest.approx(10.5)
    point = result["panorama_point"]
    np.testing.assert_allclose(panorama_pixel_to_ray(point["x"], point["y"]), observation.center)
    assert not np.allclose(aim["ray"], observation.center)
    np.testing.assert_allclose(guard_pixel(localizer.lens, record["guard"]["rotation_matrix"], observation.center),
                               [160., 20.], atol=1e-9)
    np.testing.assert_allclose(alignment_from(record["guard"]["alignment"]).matrix, scene["alignment"].matrix)
    # The independent final pair must be compatible with the fit used in the trial.
    with pytest.raises(PanoramaCaptureError, match="zoom_transfer_unverified"):
        predict(record, localizer, observation, pose=observation.located, alignment=geometry._alignment(35, -14))


@pytest.mark.parametrize(("change", "reason"), [
    ("no_guard", "attention_physical_qualification_required"),
    ("no_trials", "optical_point_unqualified"),
    ("outside", "optical_point_unqualified"),
    ("different_guard", "optical_guard_changed"),
    ("different_lens", "optical_guard_changed"),
    ("cropped", "route_person_cropped"),
])
def test_unproven_points_remain_observations(scene, record, change, reason):
    observation = _observation(scene, record, x=660 if change == "outside" else 640,
                               height=190 if change == "cropped" else 84)
    pose = deepcopy(observation.located)
    if change == "no_guard":
        record.pop("guard")
    elif change == "no_trials":
        record["trials"] = []
    elif change == "different_guard":
        record["guard"]["ray"] = observation.center
    elif change == "different_lens":
        pose["lens"]["fx"] *= 2
    result, operation = predict(record, scene["localizer"], observation, pose=pose)
    assert operation is None
    assert result["decision"] == "observe" and result["reason"] == reason
    assert result["outbound_seconds"] == 0


def test_inside_guard_needs_no_motion_qualification_and_missing_coverage_never_dispatches(scene, record):
    record["trials"] = []
    observation = _observation(scene, record, x=490, category="car")
    result, operation = predict(record, scene["localizer"], observation)
    assert operation is None and result["decision"] == "guard"
    assert result["guard_coverage"] == result["target_coverage"] and result["reason"] == "route_home_already_covers"
    scene["localizer"].coverage_mask.fill(0)
    with pytest.raises(PanoramaCaptureError, match="visual_target_unreachable"):
        predict(record, scene["localizer"], observation)


@pytest.mark.parametrize("change", ["pipeline_id", "policy_digest", "model_id", "area_id", "area_revision",
                                    "source_revision", "expired", "future", "too_old", "no_policy"])
def test_invalid_observation_binding_never_reaches_the_geometry(scene, record, change):
    observation = _observation(scene, record)
    if change in {"pipeline_id", "policy_digest", "model_id"}:
        observation = replace(observation, **{change: "other"})
    elif change == "area_id":
        observation.target["area_id"] = "another"
    elif change == "area_revision":
        observation.area_revisions["front"] = "other"
    elif change == "source_revision":
        observation.reference["revision"] += 1
    elif change == "expired":
        observation = replace(observation, expires_at=time.time())
    elif change in {"future", "too_old"}:
        observation.target["published_at"] = time.time() + (5 if change == "future" else -2)
    else:
        record.pop("policy")
    scene["localizer"].coverage_mask.fill(0)
    with pytest.raises(PanoramaCaptureError) as failure:
        predict(record, scene["localizer"], observation)
    expected = "route_observation_expired" if change in ("expired", "future", "too_old") else "optical_area_unconfirmed"
    assert failure.value.code == expected


@pytest.mark.parametrize("key", ["subject_id", "occupancy_id", "event_type", "area_id", "generation",
                                 "capture_instance", "subject_category", "sequence", "motion_epoch", "expired"])
def test_refresh_cannot_retarget_an_existing_point_or_extend_its_deadline(scene, record, key):
    observation = _observation(scene, record)
    plan = PointPlan({"expires_at": time.time() + 1}, same_subject(observation.target),
                     observation.motion_epoch, observation.target["sequence"])
    observation.target["sequence"] += 1
    plan.validate(observation)
    if key == "motion_epoch":
        observation = replace(observation, motion_epoch=observation.motion_epoch + 1)
    elif key == "expired":
        plan.destination["expires_at"] = time.time()
    elif key == "sequence":
        observation.target[key] -= 2
    else:
        observation.target[key] = "other"
    with pytest.raises(PanoramaCaptureError, match="optical_plan_expired|optical_subject_changed"):
        plan.validate(observation)


def test_repeated_shift_at_nearby_mark_is_corrected_and_costed_again_at_dispatch(scene, record):
    localizer = scene["localizer"]
    observation = _observation(scene, record)
    for trial, offset in zip(qualification(record, [160, 20]).samples, [7.5, 7.75, 8.], strict=True):
        trial["arrival_alignment"]["matrix"][0][2] += offset
    result, (aim, proof) = predict(record, localizer, observation,
                                   pose=observation.located, alignment=scene["alignment"])
    assert result["decision"] == "move"
    assert aim["transfer_error_pixels"] == pytest.approx(8.5)
    assert aim["coverage"]["arrival"]["error_pixels"] == pytest.approx(19.)
    assert aim["center_error_pixels"] < .01
    arrival = optical_view(localizer=localizer, subject="person", rays=(observation.center, *observation.corners),
                           origin=observation.located, pose=aim, alignment=proof.destination_alignment)
    assert arrival["error_pixels"] == pytest.approx(19.)
    assert arrival["safe_margin_pixels"] == pytest.approx(aim["coverage"]["arrival"]["safe_margin_pixels"])
    assert arrival["center_error_pixels"] < .01
    # A new target between other marks cannot borrow the shift.
    _, (near, _) = predict(record, localizer, _observation(scene, record, x=631, y=282))
    assert near["transfer_error_pixels"] == 0.


def _change_zoom_scale(fit):
    matrix = np.asarray(fit["matrix"])
    center = np.array(fit["zoom_size"]) / 2
    matrix[:, :2] *= 1.05
    matrix[:, 2] = center + (matrix[:, 2] - center) * 1.05
    fit["matrix"] = matrix.tolist()


def test_stationary_center_does_not_hide_disagreement_near_zoom_edges(scene, record):
    observation = _observation(scene, record)
    first = qualification(record, [160, 20]).samples[0]["arrival_alignment"]
    _change_zoom_scale(first)
    with pytest.raises(PanoramaCaptureError, match="zoom_transfer_unverified"):
        predict(record, scene["localizer"], observation)


def test_bound_includes_box_edges_even_when_the_predicted_center_never_moves(scene, record):
    for trial in qualification(record, [160, 20]).samples:
        _change_zoom_scale(trial["arrival_alignment"])
    observation = _observation(scene, record)
    result, (aim, proof) = predict(record, scene["localizer"], observation)
    assert result["decision"] == "move" and aim["center_error_pixels"] < .01
    assert aim["transfer_error_pixels"] > 3.
    larger = _observation(scene, record, height=108)
    arrival = optical_view(localizer=scene["localizer"], subject="person", rays=(larger.center, *larger.corners),
                           origin=larger.located, pose=aim, alignment=proof.destination_alignment)
    assert arrival["error_pixels"] > aim["coverage"]["arrival"]["error_pixels"]


def test_projected_uncertainty_cannot_hide_a_hole_just_outside_the_subject(scene, record):
    observation = _observation(scene, record)
    mask = scene["localizer"].coverage_mask
    row, column = geometry._at(mask, observation.corners[1])
    mask[row, column + 3] = 0
    assert predict(record, scene["localizer"], observation)[0]["decision"] == "move"
    for trial in qualification(record, [160, 20]).samples:
        trial["arrival_alignment"]["matrix"][0][2] += 32.
    with pytest.raises(PanoramaCaptureError, match="visual_target_unreachable"):
        predict(record, scene["localizer"], observation)


def test_qualification_progress_counts_independent_complete_trials_only(record):
    from toposync_ext_cameras.panorama_optical_bindings import qualification_progress

    assert qualification_progress(record)["completed_marks"] == 4
    first = record["trials"][0]
    record["trials"] = [first, deepcopy(first), dict(first, id="expired", photo_seconds=10.)]
    assert qualification_progress(record) == dict(required_marks=3, repetitions=3, completed_marks=0, passes=[1])


def test_fixed_preset_reuses_only_the_measured_shot_and_checks_every_arrival(scene, record):
    from toposync_ext_cameras.processing.panorama_mapping import ray_to_panorama_pixel

    localizer = scene["localizer"]
    marker = _observation(scene, record, x=650, y=280)
    _, (aim, _) = predict(record, localizer, marker)
    observation = _observation(scene, record, x=660, y=280)
    for item in record["trials"][3:6]:
        item["point"] = list(ray_to_panorama_pixel(marker.center))
        item["response"] = dict(preset_digest="a" * 64, target_rotation=aim["rotation_matrix"],
                                target_ray=aim["ray"])
    result, (fixed, proof) = predict(record, localizer, observation)
    assert result["decision"] == "move" and proof.uses_preset
    np.testing.assert_allclose(fixed["ray"], aim["ray"], atol=1e-6)
    assert qualification(record, [180, 10]) is None
    record["trials"][3]["response"]["target_rotation"] = scene["origin"]["rotation_matrix"]
    assert predict(record, localizer, observation)[1] is None


def test_direct_area_uses_current_origin_and_rejects_a_changed_dispatch_view(scene, record):
    record["guard_point"] = {"id": "return", "revision": 1}
    record["policy"]["event_focus"] = {"profile_id": "test"}
    observation = _observation(scene, record, x=690)
    areas = (observation.target["area_id"],)
    observation = replace(observation, subject_areas=areas)
    record["guard"]["ray"] = observation.center
    result, _ = predict(record, scene["localizer"], observation, direct_area_ids=areas)
    assert result["decision"] == "move"
    changed = dict(observation.located, rotation_matrix=[[0., 0., 1.], [0., 1., 0.], [-1., 0., 0.]])
    refused, operation = predict(record, scene["localizer"], observation, pose=changed, direct_area_ids=areas)
    assert operation is None and refused["reason"] == "visual_origin_changed"
    weak = dict(observation.located, validation_matches=1)
    assert predict(record, scene["localizer"], observation, pose=weak, direct_area_ids=areas)[1] is None
