from __future__ import annotations

import numpy as np

from toposync_ext_cameras.processing.motion import MotionDetector


def test_motion_detector_handles_frame_size_change_without_crashing() -> None:
    detector = MotionDetector(threshold=0.01)

    first = np.zeros((48, 64, 3), dtype=np.uint8)
    resized = np.zeros((72, 96, 3), dtype=np.uint8)

    first_result = detector.process(first)
    resized_result = detector.process(resized)

    assert first_result.active is False
    assert first_result.score == 0.0
    assert resized_result.active is False
    assert resized_result.score == 0.0


def test_motion_detector_still_detects_motion_after_size_reset() -> None:
    detector = MotionDetector(threshold=0.001)

    initial = np.zeros((40, 40, 3), dtype=np.uint8)
    resized = np.zeros((60, 60, 3), dtype=np.uint8)
    changed = resized.copy()
    changed[10:25, 10:25] = 255

    detector.process(initial)
    detector.process(resized)
    idle_result = detector.process(resized)
    changed_result = detector.process(changed)

    assert idle_result.active is False
    assert idle_result.score == 0.0
    assert changed_result.score > 0.0
    assert changed_result.active is True


def test_small_motion_regions_do_not_open_global_gate_or_include_filtered_noise():
    detector = MotionDetector(threshold=0.01)
    first = np.zeros((2160, 3840, 3), dtype=np.uint8)
    changed = first.copy()
    changed[680:730, 540:580] = 255
    changed[120:122, 3500:3502] = 255
    detector.process(first)
    result = detector.process(changed)
    assert 0 < result.score < detector.threshold
    assert result.active is False
    assert len(result.bboxes01) == 1
    x1, y1, x2, y2 = result.bboxes01[0]
    assert x1 < 560 / 3840 < x2 and y1 < 705 / 2160 < y2
    assert x2 < 0.2 and y2 < 0.4


def test_filtered_noise_does_not_become_a_global_motion_region():
    detector = MotionDetector(threshold=0)
    first = np.zeros((1080, 1920, 3), dtype=np.uint8)
    changed = first.copy()
    changed[100:103, 100:103] = 255
    changed[900:903, 1800:1803] = 255
    detector.process(first)
    result = detector.process(changed)
    assert result.active is True
    assert result.bboxes01 == ()


def test_motion_region_limit_reports_actual_truncation():
    for count in (6, 7):
        first = np.zeros((2160, 3840, 3), dtype=np.uint8)
        changed = first.copy()
        for index in range(count):
            changed[600:650, 100 + index * 400:140 + index * 400] = 255
        detector = MotionDetector()
        detector.process(first)
        result = detector.process(changed)
        assert len(result.bboxes01) == 6
        assert result.bboxes_truncated is (count > 6)
