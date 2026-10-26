"""Exact selected pixels are diagnostic evidence, never a motion authorization."""

import asyncio
from copy import deepcopy
from dataclasses import replace
import json

import cv2
import numpy as np
import pytest

from toposync.runtime.pipelines.image_geometry import image_geometry, transformed_geometry
from toposync.runtime.pipelines.runtime import Artifact
from toposync_ext_ptz_attention.framing import target_image_seed
from test_framing import observed_packet, observation, with_localization
from test_panorama_attention import environment, event, panorama_profile


def textured_packet(sequence=4, published=1000.0):
    packet = observed_packet()
    packet.payload["capture_evidence"].update(sequence=sequence, published_at=published)
    raster = cv2.resize(
        np.random.default_rng(1729).integers(0, 256, (25, 50, 3), np.uint8),
        (201, 101),
        interpolation=cv2.INTER_LINEAR,
    )
    packet = replace(
        packet,
        artifacts={
            "main": Artifact(
                "main",
                raster,
                metadata={
                    "image_geometry": image_geometry(201, 101, packet.payload["capture_evidence"])
                },
            )
        },
    )
    return with_localization(packet)


def following_frame(packet):
    raster = packet.artifacts["main"].data
    return {
        "image": cv2.warpAffine(raster, np.float32([[1, 0, 4], [0, 1, 2]]), (201, 101)),
        "capture_evidence": {
            **packet.payload["capture_evidence"],
            "sequence": 5,
            "published_at": 1000.1,
        },
    }


def test_crop_seed_and_full_image_measure_same_pixels_without_sharing_packet_memory():
    packet = textured_packet()
    source = packet.artifacts["main"]
    seed = target_image_seed(packet, observation(packet), now=1000.0)
    matrix = np.array([[1, 0, -50], [0, 1, 0], [0, 0, 1]])
    cropped = replace(
        packet,
        payload=deepcopy(packet.payload),
        artifacts={
            "main": Artifact(
                "main",
                source.data[:, 50:151].copy(),
                metadata=transformed_geometry(source, matrix, 101, 101),
            )
        },
    )
    cropped.payload["subject"]["bbox01"] = [0.3, 0.1, 0.7, 0.5]
    cropped_seed = target_image_seed(cropped, observation(cropped), now=1000.0)
    np.testing.assert_allclose(
        cropped_seed.points + cropped_seed.region[:2], seed.points + seed.region[:2]
    )
    assert not seed.gray.flags.writeable and not seed.points.flags.writeable
    assert not np.shares_memory(seed.gray, source.data)
    frame = following_frame(packet)
    for candidate in (seed, cropped_seed):
        result = candidate.measure(frame, now=1000.2)
        assert result["status"] == "measured"
        assert result["source_displacement_pixels"] == pytest.approx([4, 2], abs=0.1)
        assert result["identity_verified"] is False and result["arrival_verified"] is False
        assert result["subject_visibility_verified"] is False
        json.dumps(result)


@pytest.mark.parametrize(
    "failure",
    [
        "sequence",
        "generation",
        "instance",
        "timestamp",
        "source",
        "camera",
        "pixels_capture",
        "geometry",
        "expired",
        "future",
        "group",
        "dtype",
    ],
)
def test_seed_rejects_unbound_or_expired_pixels(failure):
    packet = textured_packet()
    framed = observation(packet)
    now = 1000.0
    if failure == "sequence":
        framed = framed.model_copy(update={"sequence": 5})
    if failure == "generation":
        framed = framed.model_copy(update={"generation": 2})
    if failure == "instance":
        framed = framed.model_copy(update={"capture_instance": "other"})
    if failure == "timestamp":
        framed = framed.model_copy(update={"published_at": 999.9})
    if failure == "source":
        framed = framed.model_copy(update={"source_id": "zoom"})
    if failure == "camera":
        framed = framed.model_copy(update={"camera_id": "other"})
    if failure == "pixels_capture":
        packet.artifacts["main"].metadata["image_geometry"]["capture_evidence"]["sequence"] = 3
    if failure == "geometry":
        packet.artifacts["main"].metadata["image_geometry"]["source_size"] = [401, 201]
    if failure == "expired":
        now = 1001.1
    if failure == "future":
        now = 999.0
    if failure == "group":
        framed = framed.model_copy(update={"member_event_ids": ("one", "two")})
    if failure == "dtype":
        packet = replace(
            packet,
            artifacts={
                "main": Artifact(
                    "main",
                    packet.artifacts["main"].data.astype(float),
                    metadata=packet.artifacts["main"].metadata,
                )
            },
        )
    assert target_image_seed(packet, framed, now=now) is None


@pytest.mark.parametrize(
    "failure",
    [
        "epoch",
        "duplicate",
        "older",
        "timestamp",
        "expired",
        "future",
        "size",
        "transform",
        "geometry_capture",
    ],
)
def test_flow_refuses_incompatible_next_frame_without_refreshing_seed(failure):
    packet = textured_packet()
    seed = target_image_seed(packet, observation(packet), now=1000.0)
    frame = following_frame(packet)
    now = 1000.2
    if failure == "epoch":
        frame["capture_evidence"]["generation"] = 2
    if failure == "duplicate":
        frame["capture_evidence"]["sequence"] = 4
    if failure == "older":
        frame["capture_evidence"]["sequence"] = 3
    if failure == "timestamp":
        frame["capture_evidence"]["published_at"] = 1000.0
    if failure == "expired":
        now = 1001.1
    if failure == "future":
        now = 1000.05
    if failure == "size":
        frame["image"] = frame["image"][:90]
    if failure in ("transform", "geometry_capture"):
        frame["image_geometry"] = image_geometry(201, 101, frame["capture_evidence"])
        if failure == "transform":
            frame["image_geometry"]["to_source"][0][2] = 10
        else:
            frame["image_geometry"]["capture_evidence"]["sequence"] = 3
    result = seed.measure(frame, now=now)
    assert result["status"] == "unavailable" and "source_displacement_pixels" not in result
    assert seed.framing["sequence"] == 4 and seed.framing["published_at"] == 1000.0


def test_flow_loses_texture_without_certifying_occlusion_or_identity():
    packet = textured_packet()
    seed = target_image_seed(packet, observation(packet), now=1000.0)
    frame = following_frame(packet)
    frame["image"].fill(0)
    result = seed.measure(frame, now=1000.2)
    assert result["status"] == "unavailable" and result["reason"] == "target_flow_inconsistent"


@pytest.mark.asyncio
@pytest.mark.parametrize("finish", ["expiry", "pause", "closed", "different_active"])
async def test_selected_image_reaches_navigation_and_is_released(finish):
    clock, _, _, state, calls, _, store, controller = environment(
        mode="live_panorama", qualified=True, blocked=True
    )
    state["revision"] = 3
    profile = panorama_profile(
        mode="live_panorama",
        follow_view_updates=True,
        follow_observation_timeout_seconds=3,
        candidate_confirm_seconds=0.25,
    )
    store.replace_profile(profile)

    async def submit(sequence, lifecycle="update"):
        packet = textured_packet(sequence, clock())
        intent = event(clock, lifecycle=lifecycle).model_copy(
            update={
                "framing_observation": observation(packet),
                "capture_evidence": packet.payload["capture_evidence"],
            }
        )
        await controller.submit_intent(intent, observation_packet=packet)
        return packet, intent

    try:
        await submit(4, "open")
        runtime = controller._runtime_for(profile)
        assert runtime.target_image is None, "Unselected candidates must not retain images"
        clock.advance(0.3)
        await controller.tick_once()
        await asyncio.sleep(0)
        packet, intent = await submit(5)
        provider = calls[0]["target_image_provider"]
        seed = provider()
        assert seed is not None and seed.framing["sequence"] == 5
        assert runtime.target_image[0] == runtime.active_key
        assert "gray" not in json.dumps(controller.status()[0].model_dump(mode="json"))
        pixels = seed.gray.copy()
        packet.artifacts["main"].data.fill(0)
        np.testing.assert_array_equal(seed.gray, pixels)
        if finish == "expiry":
            clock.advance(1.1)
            await controller.tick_once()
            assert provider() is None
        elif finish == "pause":
            await controller.pause(profile.id)
        elif finish == "closed":
            await controller.submit_intent(intent.model_copy(update={"lifecycle": "close"}))
        else:
            runtime.active_key = "another"
            assert provider() is None
        assert runtime.target_image is None
    finally:
        await controller.shutdown()
        store.close()


def test_translated_texture_is_measured_but_independent_noise_is_refused():
    packet = textured_packet()
    packet.artifacts["main"].data[:] = np.random.default_rng(1729).integers(
        0, 256, (101, 201, 3), np.uint8
    )
    seed = target_image_seed(packet, observation(packet), now=1000.0)
    frame = following_frame(packet)
    result = seed.measure(frame, now=1000.2)
    assert result["status"] == "measured"
    assert result["source_displacement_pixels"] == pytest.approx([4, 2], abs=0.001)
    assert result["identity_verified"] is False
    frame["image"] = np.random.default_rng(999).integers(0, 256, (101, 201, 3), np.uint8)
    result = seed.measure(frame, now=1000.2)
    assert result["status"] == "unavailable" and result["reason"] == "target_flow_inconsistent"


def test_original_pose_is_copied_from_the_same_selected_packet():
    packet = textured_packet()
    located = packet.payload["mapping"]["visual_localization"]
    located.update(
        analysis_width=201, validation_matches=20, validation_p95_pixels=0.2, inlier_fraction=0.9
    )
    framed = observation(packet)
    seed = target_image_seed(packet, framed, now=1000.0)
    assert seed.frame_geometry["capture_evidence"] == packet.payload["capture_evidence"]
    assert seed.frame_geometry["source_binding"] == {
        "camera_id": framed.camera_id,
        "source_id": framed.source_id,
        "source_artifact_id": "artifact",
        "geometry_digest": "geometry",
    }
    located["rotation_matrix"][0][0] = 2
    assert seed.frame_geometry["rotation_matrix"][0][0] == 1
    located["capture_evidence"]["sequence"] += 1
    rejected = target_image_seed(packet, framed, now=1000.0)
    assert rejected is not None and rejected.frame_geometry is None


@pytest.mark.parametrize("mapping", [[], {"visual_localization": []}])
def test_malformed_origin_pose_does_not_invent_a_world_estimate(mapping):
    packet = textured_packet()
    framed = observation(packet)
    packet.payload["mapping"] = mapping
    seed = target_image_seed(packet, framed, now=1000.0)
    assert seed is not None and seed.frame_geometry is None
