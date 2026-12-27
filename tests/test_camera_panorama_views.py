"""Fixed-view alignment across lighting changes, using synthetic inputs only."""

from unittest.mock import Mock

import cv2
import numpy as np
import pytest

from toposync_ext_cameras import panorama_views
from toposync_ext_cameras.panorama_views import ViewAlignment, ViewReference
from toposync_ext_cameras.processing.panorama_correspondences import frame_transform_metrics


SIZE = (960, 540)
FRAME = np.zeros(SIZE[::-1], np.uint8)
UNSUPPORTED = {"verified": False, "code": "insufficient_correspondences"}


def translation(x, y=0):
    return np.array([[1., 0., x], [0., 1., y], [0., 0., 1.]])


def measured(x):
    return frame_transform_metrics(translation(x), SIZE)


def match_results(monkeypatch, *results):
    matcher = Mock(side_effect=results)
    monkeypatch.setattr(panorama_views, "_match_features", matcher)
    return matcher


def test_fixed_views_are_described_once_and_only_the_current_frame_is_shared(monkeypatch):
    describe = Mock(wraps=panorama_views._frame_features)
    monkeypatch.setattr(panorama_views, "_frame_features", describe)
    matcher = match_results(monkeypatch, measured(2), UNSUPPORTED, measured(1), measured(4))
    view = ViewReference(FRAME, alternate=FRAME)
    assert describe.call_count == 2
    assert view.compare(FRAME) == ViewAlignment(True, 3, True)
    assert describe.call_count == 3
    assert view.compare(FRAME) == ViewAlignment(True, 4)
    assert describe.call_count == 4
    registration, direct, fallback, following = [call.args for call in matcher.call_args_list]
    assert registration[0] is direct[0] is following[0]
    assert registration[1] is fallback[0]
    assert direct[1] is fallback[1]
    assert following[1] is not direct[1]


def test_fixed_view_matches_real_features_without_advancing_the_origin():
    # Two distributed sets of landmarks are visible under different lighting.
    # Only the reviewed intermediate exposure sees both sets together.
    rng = np.random.default_rng(1024)
    day, night = [cv2.GaussianBlur(rng.integers(0, 256, FRAME.shape, np.uint8), (5, 5), 1)
                  for _ in range(2)]
    y, x = np.indices(FRAME.shape)
    twilight = cv2.convertScaleAbs(np.where((x // 96 + y // 90) % 2, day, night), alpha=.8)
    night = cv2.convertScaleAbs(night, alpha=.6)

    def exposure(texture, offset):
        moved = cv2.warpAffine(texture, translation(offset)[:2], SIZE)
        return cv2.cvtColor(moved, cv2.COLOR_GRAY2BGR)

    origin = exposure(day, 0)
    alternate = exposure(twilight, 7)
    view = ViewReference(origin, alternate=alternate)
    assert not ViewReference(origin).compare(exposure(night, 9)).confirmed
    # Both matching steps stay within 12 pixels. Only the combined 15 fails.
    for offset, accepted in ((9, True), (15, False), (2, True)):
        result = view.compare(exposure(night, offset))
        assert result.used_alternate
        assert result.confirmed is accepted
        assert result.displacement == pytest.approx(offset, abs=.3)
    direct = view.compare(origin)
    assert direct.confirmed and not direct.used_alternate
    assert direct.displacement == pytest.approx(0, abs=.01)
    assert view.compare(np.zeros_like(origin)) == ViewAlignment(False, None)


@pytest.mark.parametrize(("relative", "expected", "confirmed"), [
    (5, 12, True), (6, 13, False), (-7, 0, True), (-9, 2, True),
])
def test_two_drifts_share_a_single_displacement_budget(monkeypatch, relative, expected, confirmed):
    match_results(monkeypatch, measured(7), UNSUPPORTED, measured(relative))
    result = ViewReference(FRAME, alternate=FRAME).compare(FRAME)
    assert result == ViewAlignment(confirmed, expected, True)


def test_registration_precedes_the_local_transform(monkeypatch):
    # The local scale applies to the origin-to-alternate offset as well.
    local = translation(-5)
    local[0, 0] = 1.011
    weak = {"verified": False, "code": "correspondences_not_distributed"}
    match_results(monkeypatch, measured(8), weak, frame_transform_metrics(local, SIZE))
    result = ViewReference(FRAME, alternate=FRAME).compare(FRAME)
    assert result.confirmed and result.used_alternate
    assert result.displacement == pytest.approx((.8 * SIZE[0] + 8) * 1.011 - 5 - .8 * SIZE[0], abs=.001)


@pytest.mark.parametrize(("direct", "expected"), [
    (measured(3), ViewAlignment(True, 3)),
    (measured(13), ViewAlignment(False, 13)),
    ({**measured(4), "overlap": .84}, ViewAlignment(False, 4)),
    ({"verified": False, "code": "insufficient_texture"}, ViewAlignment(False, None)),
    ({"verified": False, "code": "correspondence_model_folded"}, ViewAlignment(False, None)),
    ({"verified": False, "code": "correspondence_model_failed"}, ViewAlignment(False, None)),
])
def test_alternate_never_overrides_direct_geometry_or_obstruction(monkeypatch, direct, expected):
    matcher = match_results(monkeypatch, measured(7), direct, measured(0))
    assert ViewReference(FRAME, alternate=FRAME).compare(FRAME) == expected
    assert matcher.call_count == 2


def test_different_rasters_are_rejected_before_matching_even_with_same_aspect_ratio(monkeypatch):
    matcher = match_results(monkeypatch)
    small = FRAME[::2, ::2]
    with pytest.raises(ValueError, match="view_dimensions_changed"):
        ViewReference(FRAME, alternate=small)
    assert ViewReference(FRAME).compare(small) == ViewAlignment(False, None)
    matcher.assert_not_called()


@pytest.mark.parametrize("invalid", [
    UNSUPPORTED, measured(13), {**measured(0), "overlap": .84},
    {**measured(0), "homography": None},
    {**measured(0), "homography": np.zeros((3, 3))},
    {**measured(0), "homography": np.eye(2)},
    {**measured(0), "homography": translation(np.nan)},
])
def test_optional_reference_requires_supported_registration(monkeypatch, invalid):
    match_results(monkeypatch, invalid)
    with pytest.raises(ValueError, match="alternate_view_unconfirmed"):
        ViewReference(FRAME, alternate=FRAME)


@pytest.mark.parametrize("local", [UNSUPPORTED, measured(14), {**measured(0), "homography": None}])
def test_indeterminate_registration_does_not_report_zero_or_a_local_displacement(monkeypatch, local):
    match_results(monkeypatch, measured(7), UNSUPPORTED, local)
    result = ViewReference(FRAME, alternate=FRAME).compare(FRAME)
    assert result == ViewAlignment(False, None, True)


def test_frame_transform_metrics_use_the_supplied_grid_and_preserve_real_shifts():
    result = frame_transform_metrics(translation(3, -4), (320, 180))
    assert result["verified"] and result["analysis_size"] == [320, 180]
    assert (result["shift_x"], result["shift_y"], result["displacement"]) == (3, -4, 5)
    assert result["overlap"] == pytest.approx((319 - 3) * (179 - 4) / (320 * 180))


@pytest.mark.parametrize(("matrix", "code"), [
    (translation(np.inf), "correspondence_model_failed"),
    (np.diag([0., 1., 1.]), "correspondence_model_folded"),
])
def test_unsupported_transform_has_no_displacement(matrix, code):
    assert frame_transform_metrics(matrix, SIZE) == {"verified": False, "code": code}


def test_two_lenses_use_only_pinned_originals_and_independently_registered_lighting(tmp_path, monkeypatch):
    reference = panorama_views.GuardViews(tmp_path)
    day = np.full((*FRAME.shape, 3), 192, np.uint8)
    dusk, night = day // 2, day // 4
    originals = reference.save(day, day)
    match_results(monkeypatch, measured(0), measured(0))
    checked = reference.check(dusk, dusk, originals=originals)
    alternate = reference.review(dusk, dusk, observation=checked, previous=None)
    assert alternate and not checked["used_alternate"]
    matcher = match_results(monkeypatch, *([UNSUPPORTED, measured(1), measured(2)] * 2))
    confirmed = reference.check(night, night, originals=originals, alternate=alternate)
    assert confirmed["used_alternate"] and matcher.call_count == 6
    assert reference.review(night, night, observation=confirmed, previous=alternate) is None
    match_results(monkeypatch, measured(17))
    with pytest.raises(panorama_views.PanoramaCaptureError, match="optical_guard_changed"):
        reference.check(night, night, originals=originals, alternate=alternate)
    (tmp_path / "alternate-zoom.jpg").write_bytes((tmp_path / "zoom.jpg").read_bytes())
    match_results(monkeypatch, measured(0), UNSUPPORTED)
    with pytest.raises(panorama_views.PanoramaCaptureError, match="optical_guard_changed"):
        reference.check(night, night, originals=originals, alternate=alternate)
    (tmp_path / "wide.jpg").unlink()
    with pytest.raises(panorama_views.PanoramaCaptureError, match="optical_guard_changed"):
        reference.check(night, night, originals=originals, alternate=alternate)


def test_fixed_view_ignores_screen_captions_but_rejects_real_displacement():
    rng = np.random.default_rng(89)
    scene = rng.integers(0, 256, FRAME.shape, np.uint8)
    changed = cv2.warpAffine(scene, translation(26)[:2], SIZE)
    changed[:28] = scene[:28]
    changed[-28:] = scene[-28:]
    reference = ViewReference(scene)
    assert all(28 < key.pt[1] < 512 for key in reference._origin.keys)
    assert reference.compare(scene).confirmed
    assert not reference.compare(changed).confirmed
    captions = scene.copy()
    captions[28:-28] = 0
    assert not ViewReference(captions).compare(captions).confirmed
