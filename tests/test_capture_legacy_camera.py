"""Legacy camera IDs require matching event and filename evidence."""

import pytest

from toposync.runtime.pipelines.captures import _legacy_camera


@pytest.mark.parametrize(
    "camera, valid",
    [
        ("9_Front-door", True),
        ("a" * 40, True),
        ("a" * 41, False),
        ("no_camera", False),
        ("", False),
        ("portão", False),
        ("front.door", False),
        ("front door", False),
    ],
)
def test_camera_id_uses_the_original_ascii_alphabet_and_size(camera, valid):
    marker = {
        "event_id": f"evt:camera:{camera}:main:session:1",
        "rel_path": f"files/1500__{camera}__person__track__event__open.jpg",
        "ts": 1.5,
    }
    assert _legacy_camera(marker) == (camera if valid else None)


@pytest.mark.parametrize(
    "suffix",
    [
        "main:session:",
        "main::1",
        ":session:1",
        "main:session:1:extra",
        "main:session",
        "a" * 512 + ":b:c",
    ],
)
def test_camera_id_rejects_malformed_events_even_when_filename_matches(suffix):
    marker = {
        "event_id": f"grp:camera:front:{suffix}",
        "rel_path": "1500__front__person__track__group_event__open.jpg",
        "ts": 1.5,
    }
    assert _legacy_camera(marker) is None
