"""Wide-camera directions and measured telephoto projection, without a motion driver."""

from dataclasses import replace
import time
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from toposync_ext_cameras.panorama_capture import PanoramaCaptureError
from toposync_ext_cameras.panorama_optical_geometry import (
    align_stopped_pair, optical_aim, optical_point, optical_view, require_optical_ray, return_magnification,
)
from toposync_ext_cameras.panorama_route_coverage import LensAlignment
from toposync_ext_cameras.processing.panorama_mapping import (
    _rotation_basis, image_pixel_to_ray, panorama_pixel_to_ray, ray_to_panorama_pixel,
)


def test_return_limit_uses_both_normalized_views():
    matrix = np.array([[0., -2.129, 110.], [2.129, 0., 440.]])
    alignment = LensAlignment((3840, 2160), (1920, 1080), matrix, 5.)
    assert return_magnification(alignment) == pytest.approx(4.258)
    assert return_magnification(replace(alignment, matrix=matrix / 5)) == 1.


@pytest.fixture
def scene():
    lens = dict(width=960, height=540, cx=480., cy=270., fx=720., fy=720., distortion=[])
    localizer = SimpleNamespace(lens=lens, coverage_mask=np.ones((1200, 2400), np.uint8),
                                target_reference=lambda _: {"id": "supported"})
    return dict(localizer=localizer, origin=dict(rotation_matrix=np.eye(3).tolist(), analysis_width=960,
                validation_p95_pixels=1.), alignment=_alignment())


def _alignment(dx=22., dy=-14.):
    matrix = np.array([[2., 0., -720. + dx], [0., 2., -380. + dy]])
    return LensAlignment((960, 540), (480, 320), matrix, .5)


def _rays(scene, x=640, y=270, half_width=20, half_height=42):
    horizontal, vertical = half_width, half_height
    return [image_pixel_to_ray(u, v, scene["localizer"].lens, rotation_matrix=scene["origin"]["rotation_matrix"])
            for u, v in [(x, y), (x-horizontal, y-vertical), (x+horizontal, y-vertical),
                         (x+horizontal, y+vertical), (x-horizontal, y+vertical)]]


def _at(mask, ray):
    u, v = ray_to_panorama_pixel(ray)
    return int(v * mask.shape[0]), int(u * mask.shape[1])


@pytest.mark.parametrize(("dx", "dy"), [(0., 0.), (22., -14.), (-22., 14.)])
def test_click_and_box_use_the_same_direction_and_correct_both_offset_signs(scene, dx, dy):
    scene["alignment"] = _alignment(dx, dy)
    rays = _rays(scene)
    click = panorama_pixel_to_ray(*require_optical_ray(scene["localizer"], rays[0]))
    point = optical_point(**scene, center_ray=click)
    result = optical_aim(**scene, subject="person", rays=rays, arrival_error_pixels=1.)
    np.testing.assert_allclose(result["ray"], point["ray"], atol=1e-10)
    np.testing.assert_allclose(_rotation_basis(point["rotation_matrix"])[:, 2], result["ray"], atol=1e-12)
    assert result["decision"] == "move" and not result["transfer_verified"]
    assert point["center_error_pixels"] < .01
    assert result["coverage"]["arrival"]["center_error_pixels"] < .01
    assert not result["coverage"]["subject_visibility_verified"]

    # Independent optical check at the resulting pose. An uncorrected
    # wide-centred point should reproduce the literal two-axis offset.
    plain = optical_point(**{**scene, "alignment": _alignment(0, 0)}, center_ray=click)
    np.testing.assert_allclose(plain["ray"], click, atol=1e-10)
    for plan, expected in ((plain, [dx, dy]), (point, [0, 0])):
        pose = {**scene["origin"], "rotation_matrix": plan["rotation_matrix"]}
        projection = optical_view(**scene, pose=pose, rays=rays, subject="person")
        np.testing.assert_allclose(projection["offset_pixels"], expected, atol=1e-8)
        np.testing.assert_allclose(projection["center_pixels"], np.array([240, 160]) + expected, atol=1e-8)
        assert len(projection["corners_pixels"]) == 4 and not projection["subject_visibility_verified"]
        if plan is point:
            np.testing.assert_allclose(projection["axis_ray"], rays[0], atol=1e-10)


def test_zero_rotation_is_identity_and_covered_subject_stays_at_home(scene):
    rays = _rays(scene, x=469, y=277)
    plan = optical_aim(**scene, rays=rays, subject="person", arrival_error_pixels=0.)
    np.testing.assert_array_equal(plan["rotation_matrix"], scene["origin"]["rotation_matrix"])
    assert plan["decision"] == "home" and plan["reason"] == "route_home_already_covers"


def test_mask_wraps_at_the_panorama_seam_without_testing_the_other_half(scene):
    scene["origin"]["rotation_matrix"] = np.diag([-1., 1., -1.]).tolist()
    mask = scene["localizer"].coverage_mask
    mask[:, 100:-100] = 0
    rays = _rays(scene, x=480)
    assert {int(ray_to_panorama_pixel(ray)[0] > .5) for ray in rays[1:]} == {0, 1}
    assert optical_aim(**scene, rays=rays, subject="person", arrival_error_pixels=1.)["decision"] == "home"
    mask[_at(mask, rays[1])] = 0
    with pytest.raises(PanoramaCaptureError, match="visual_target_unreachable"):
        optical_aim(**scene, rays=rays, subject="person", arrival_error_pixels=1.)


@pytest.mark.parametrize("missing", ["subject", "axis", "margin", "interior", "reference", "mask"])
def test_each_missing_optical_proof_blocks_the_visit(scene, missing):
    localizer = scene["localizer"]
    rays = _rays(scene)
    axis = optical_point(**scene, center_ray=rays[0])["ray"]
    mask = localizer.coverage_mask
    row, column = _at(mask, rays[0])
    if missing == "subject":
        mask[row, column] = 0
    elif missing == "axis":
        mask[_at(mask, axis)] = 0
    elif missing == "margin":
        row, column = _at(mask, axis)
        mask[row, column + 1] = 0
    elif missing == "interior":
        mask[row + 9, column] = 0
    elif missing == "reference":
        localizer.target_reference = lambda ray: None if np.allclose(axis, ray) else {}
    else:
        localizer.coverage_mask = None
    with pytest.raises(PanoramaCaptureError, match="visual_target_unreachable|coverage_unavailable"):
        optical_aim(**scene, rays=rays, subject="person", arrival_error_pixels=4.)


@pytest.mark.parametrize("change", ["singular", "reflection", "nonfinite", "axis_outside", "resolution", "pose",
                                    "antipodal", "not_unit", "missing_error", "unknown_arrival_error"])
def test_invalid_transform_or_unknown_error_never_yields_a_direction(scene, change):
    alignment = scene["alignment"]
    center = _rays(scene)[0]
    if change == "singular":
        alignment.matrix[0] = alignment.matrix[1]
    elif change == "reflection":
        alignment.matrix[0, 0] *= -1
    elif change == "nonfinite":
        alignment.matrix[0, 0] = np.nan
    elif change == "axis_outside":
        alignment.matrix[0, 2] = 2000
    elif change == "resolution":
        scene["alignment"] = replace(alignment, wide_size=(640, 480))
    elif change == "pose":
        scene["origin"]["rotation_matrix"][0][0] = 3
    elif change == "antipodal":
        center = -np.asarray(_rays(scene, x=469, y=277)[0])
    elif change == "not_unit":
        center = [2, 0, 0]
    elif change == "missing_error":
        scene["origin"].pop("validation_p95_pixels")
    else:
        scene["arrival_error_pixels"] = float("nan")
    with pytest.raises(PanoramaCaptureError):
        optical_point(**scene, center_ray=center)


def test_independent_transfer_and_measured_arrival_error_bound_the_available_margin(scene):
    rays = _rays(scene)
    initial = optical_aim(**scene, rays=rays, subject="person", arrival_error_pixels=0.)
    visit = optical_aim(**scene, rays=rays, subject="person", arrival_error_pixels=5.,
                        visit_alignment=_alignment(22.1, -14.1))
    assert not initial["transfer_verified"] and visit["transfer_verified"]
    assert visit["coverage"]["arrival"]["error_pixels"] == pytest.approx(
        initial["coverage"]["arrival"]["error_pixels"] + 10)
    assert not optical_aim(**scene, rays=rays, subject="person", arrival_error_pixels=0.,
                           visit_alignment=scene["alignment"])["transfer_verified"]
    with pytest.raises(PanoramaCaptureError, match="zoom_transfer_unverified"):
        optical_aim(**scene, rays=rays, subject="person", arrival_error_pixels=0., visit_alignment=_alignment(42, 14))
    with pytest.raises(PanoramaCaptureError, match="zoom_source_changed"):
        optical_aim(**scene, rays=rays, subject="person", arrival_error_pixels=0.,
                    visit_alignment=replace(_alignment(), zoom_size=(480, 318)))


def test_margin_can_veto_a_person_while_a_car_retains_a_qualified_detail(scene):
    rays = _rays(scene, x=670, half_height=100)
    for category in ("person", "car"):
        result = optical_aim(**scene, rays=rays, subject=category, arrival_error_pixels=1.)
        assert result["decision"] == ("move" if category == "car" else "reject")
        assert result["coverage"]["partial_car"] is (category == "car")
        if category == "person":
            assert result["reason"] == "route_person_cropped"


def _sample(image, name, seconds_ago=0., *, physical=False):
    received = time.monotonic() - seconds_ago
    return {"image": image, "capture_evidence": {
        "capture_instance": name, "generation": 1, "sequence": 1, "published_at": time.time() - seconds_ago,
        "received_monotonic": received, "physical_timestamp_verified": physical,
        "captured_monotonic": received - .015 if physical else None}}


@pytest.mark.parametrize("physical", [True, False])
def test_stopped_samples_report_physical_skew_only_for_two_verified_capture_times(physical):
    image = np.random.default_rng(19).integers(0, 255, size=(540, 960), dtype=np.uint8)
    zoom = cv2.resize(image[120:420, 240:720], (960, 600))
    alignment, evidence = align_stopped_pair(
        wide=_sample(cv2.cvtColor(image, cv2.COLOR_GRAY2BGR), "wide", .1, physical=True),
        zoom=_sample(zoom, "zoom", physical=physical), stable=True)
    np.testing.assert_allclose(alignment.matrix, [[2, 0, -480], [0, 2, -240]], atol=1.)
    matched, _ = align_stopped_pair(wide=_sample(image, "wide"), zoom=_sample(zoom, "zoom"),
                                    stable=True, verified_alignment=alignment)
    assert matched is alignment
    for sample in (_sample(zoom[:-1], "zoom"), _sample(zoom, "zoom", 2.), _sample(zoom, "wide")):
        with pytest.raises(PanoramaCaptureError, match="zoom_frame_unverified"):
            align_stopped_pair(wide=_sample(image, "wide"), zoom=sample,
                               stable=True, verified_alignment=alignment)
    assert evidence["received_skew_seconds"] == pytest.approx(.1, abs=.01)
    if physical:
        assert evidence["capture_skew_seconds"] == pytest.approx(.1, abs=.01)
    else:
        assert evidence["capture_skew_seconds"] is None and evidence["timing_basis"] == "local_observation"


@pytest.mark.parametrize("change", ["moving", "stale", "same", "future", "bad_timestamp", "blank"])
def test_unusable_pairs_fail_before_any_geometric_decision(change):
    blank = np.zeros((300, 400), np.uint8)
    wide, zoom = _sample(blank, "wide"), _sample(blank, "zoom")
    if change == "stale":
        wide = _sample(blank, "wide", 1.26)
    elif change == "same":
        zoom = wide
    elif change == "future":
        zoom = _sample(blank, "zoom", -.5)
    elif change == "bad_timestamp":
        zoom["capture_evidence"]["physical_timestamp_verified"] = True
    with pytest.raises(PanoramaCaptureError):
        align_stopped_pair(wide=wide, zoom=zoom, stable=change != "moving")
