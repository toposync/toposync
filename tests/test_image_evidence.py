from dataclasses import replace
import asyncio
import copy

import numpy as np
import pytest

from toposync.runtime.pipelines.image_evidence import stored_image_evidence
from toposync.runtime.pipelines.image_geometry import image_geometry, transformed_geometry
from toposync.runtime.pipelines.runtime import Artifact, Packet
from toposync.runtime.pipelines.storage import PipelineStorageManager, PipelineStorageLimits
from test_vision_spatial_relation_event import _group_packet, _near_members
from toposync_ext_vision.processing.tasks.spatial_relation_event import VisionSpatialRelationEventRuntime


def evidence_packet():
    capture = {"capture_instance": "a", "generation": 0, "sequence": 1, "published_at": 1.0}
    geometry = image_geometry(100, 100, capture)
    item = {"id": "person", "label": "person", "bbox01": [.2, .2, .4, .4],
            "capture_evidence": capture, "image_observation": {
                "frame_reference": capture, "geometry": geometry}}
    packet = Packet.create(stream_id="test", payload={"image_evidence": {"annotations": [item]}})
    artifact = Artifact(name="main", data=np.zeros((100, 100, 3), dtype=np.uint8),
                        metadata={"image_geometry": geometry})
    return packet, artifact


def test_overlay_maps_crop_and_resize_without_changing_original():
    packet, original = evidence_packet()
    before = copy.deepcopy(packet.payload)
    # Crop (10, 10) then enlarge twice: source box 20..40 becomes 20..60.
    transform = np.array([[2, 0, -20], [0, 2, -20], [0, 0, 1]])
    artifact = replace(original, data=np.zeros((160, 160, 3), dtype=np.uint8),
                       metadata=transformed_geometry(original, transform, 160, 160))
    result = stored_image_evidence(packet, artifact)
    assert result["annotations"][0]["polygon"] == [[20, 20], [60, 20], [60, 60], [20, 60]]
    assert packet.payload == before
    assert original.data.max() == 0


@pytest.mark.parametrize("failure", ["capture", "geometry", "size", "outside", "nonfinite"])
def test_overlay_never_draws_unbound_or_invalid_boxes(failure):
    packet, artifact = evidence_packet()
    item = packet.payload["image_evidence"]["annotations"][0]
    if failure == "capture":
        item["capture_evidence"] = {**item["capture_evidence"], "sequence": 2}
    elif failure == "geometry":
        item["image_observation"]["geometry"]["to_source"] = [[0, 0, 0]] * 3
    elif failure == "size":
        artifact = replace(artifact, data=np.zeros((50, 50, 3)))
    elif failure == "outside":
        item["bbox01"] = [-.1, .1, .4, .4]
    else:
        item["bbox01"][0] = float("nan")
    result = stored_image_evidence(packet, artifact)
    assert result is None or "polygon" not in result["annotations"][0]


@pytest.mark.parametrize("extrapolated,expected", [(True, "extrapolated"), (False, "within_support"), (None, "unknown")])
def test_relation_preserves_selected_pair_and_extrapolation_remains_eligible(extrapolated, expected):
    members = _near_members()
    for member in members:
        if extrapolated is not None:
            member["world_projection"] = {"status": "estimated", "extrapolated": extrapolated}
    packet = _group_packet(members=members)
    runtime = VisionSpatialRelationEventRuntime({"dwell_seconds": 0})
    result = asyncio.run(runtime.process_packet(packet, None))[0]
    evidence = result.payload["image_evidence"]
    assert evidence["distance_quality"] == expected
    assert evidence["distance"] == 2
    assert [item["id"] for item in evidence["annotations"]] == ["evt:person:1", "evt:vehicle:1"]
    assert evidence["annotations"][0]["capture_evidence"] == packet.payload["capture_evidence"]
    assert result.payload["spatial_relation_event"]["matched_members"] == evidence["annotations"]


def test_evidence_survives_restart_and_disappears_with_deleted_image(tmp_path):
    def manager():
        return PipelineStorageManager(data_dir=tmp_path, files_dir=tmp_path / "files")
    store = manager()
    packet, artifact = evidence_packet()
    packet.payload.update(camera_id="front", camera_source_id="wide",
                          source=dict(device_id="front", source_id="wide"),
                          capture_evidence=artifact.metadata["image_geometry"]["capture_evidence"])
    evidence = stored_image_evidence(packet.with_artifact(artifact), artifact)
    assert evidence["source_frame"]["sequence"] == 1
    saved = store.store_blob(pipeline_name="test", node_id="save", artifact_name="main",
        layer_label="main", filename_hint="test", ext="png", mime_type="image/png", blob=b"original",
        image_evidence=evidence, limits=PipelineStorageLimits(max_bytes_per_pipeline=10000, min_free_bytes=0))
    store.close()
    store = manager()
    assert store.image_evidence(saved.rel_path) == evidence
    assert (tmp_path / "files" / saved.rel_path).read_bytes() == b"original"
    assert store.image_evidence("../../missing") is None
    store.purge_pipeline("test")
    assert store.image_evidence(saved.rel_path) is None
    store.close()


def test_evidence_api_uses_file_visibility_and_preserves_legacy(tmp_path, monkeypatch):
    from test_pipelines_api import _create_client
    with _create_client(tmp_path, monkeypatch) as client:
        store = client.app.state.pipeline_storage_manager
        saved = store.store_blob(pipeline_name="test", node_id="save", artifact_name="main",
            layer_label="main", filename_hint="test", ext="png", mime_type="image/png", blob=b"image",
            limits=PipelineStorageLimits(max_bytes_per_pipeline=10000, min_free_bytes=0))
        response = client.get("/api/pipeline-image-evidence", params={"rel_path": saved.rel_path})
        assert response.status_code == 200
        assert response.json() == {"evidence": None}
        assert response.headers["cache-control"] == "no-store"
        assert client.get("/api/pipeline-image-evidence", params={"rel_path": "../../missing"}).status_code == 404


def test_group_preserves_projection_and_anchor_for_relation():
    from test_vision_group_events import _event_packet, _runtime
    packet = _event_packet(1, "person")
    packet.payload["world_projection"] = {"status": "estimated", "extrapolated": True}
    packet.payload["subject"]["source_anchor"] = {"uv": [.2, .8]}
    output = asyncio.run(_runtime().process_packet(packet, None))[0]
    member = output.payload["subject"]["members"][0]
    assert member["world_projection"] == packet.payload["world_projection"]
    assert member["source_anchor"] == packet.payload["subject"]["source_anchor"]


def test_attention_retains_pair_evidence_within_existing_limit():
    from toposync_ext_ptz_attention.models import AttentionIntent
    members = _near_members()
    packet = _group_packet(members=members)
    result = asyncio.run(VisionSpatialRelationEventRuntime({"dwell_seconds": 0}).process_packet(packet, None))[0]
    evidence = result.payload["spatial_relation_event"]
    preserved = AttentionIntent._bounded_event_evidence(evidence)
    assert preserved["matched_members"] == evidence["matched_members"]
    assert preserved["distance_quality"] == "unknown"


def test_unannotated_image_preserves_source_without_claiming_geometry():
    packet = Packet.create(stream_id="stream", payload={"camera_id": "a", "camera_source_id": "b"})
    artifact = Artifact("main", object())
    evidence = stored_image_evidence(packet, artifact)
    assert evidence == {"annotations": [], "image_size": None, "origin": {"camera_id": "a", "source_id": "b"}}
    assert stored_image_evidence(packet, replace(artifact, private=True)) is None


def test_crop_origin_requires_matching_public_parent():
    packet, parent = evidence_packet()
    capture = parent.metadata["image_geometry"]["capture_evidence"]
    packet = replace(packet, payload={"camera_id":"a","camera_source_id":"b","capture_evidence":capture},
                     artifacts={"main": parent})
    crop = Artifact("part", np.zeros((50,50,3)), metadata={"source_artifact_name":"main","bbox01":[0,0,.5,.5]})
    assert stored_image_evidence(packet,crop)["source_crop"]["sequence"] == 1
    assert "source_crop" not in stored_image_evidence(packet,replace(crop,data=parent.data))
    assert "source_crop" not in stored_image_evidence(replace(packet,artifacts={"main":replace(parent,private=True)}),crop)


def test_stored_frame_is_bound_to_actual_pixels_and_source():
    from toposync_ext_cameras.pipelines.postprocess import _resize_packet_artifacts_opencv

    packet, original = evidence_packet()
    packet.payload.update(camera_id="front", camera_source_id="wide",
                          source=dict(device_id="front", source_id="wide", clock_domain="clock"),
                          capture_evidence=original.metadata["image_geometry"]["capture_evidence"],
                          media={"ts": 1.0}, image_evidence={"annotations": [], "source_frame": {"fake": True}})
    packet = packet.with_artifact(original)
    expected = dict(version=1, source_size=[100, 100], capture_instance="a", generation=0,
                    sequence=1, clock_domain="clock", time_basis="media")
    assert stored_image_evidence(packet, original)["source_frame"] == expected
    for private in (False, True):
        small = _resize_packet_artifacts_opencv(packet.with_artifact(replace(original, private=private)),
                                                artifact_name="main", max_edge_px=50, allow_upscale=False)
        artifact = small.artifacts["main"]
        assert artifact.private is private
        evidence = stored_image_evidence(small, artifact)
        if private:
            assert evidence is None
        else:
            assert evidence["image_size"] == [50, 50] and evidence["source_frame"] == expected
            artifact.metadata["image_geometry"]["to_source"][0][2] = 0
            assert "source_frame" not in stored_image_evidence(small, artifact)
    assert "source_frame" not in stored_image_evidence(packet, replace(original))
    packet.payload["camera_source_id"] = "other"
    assert "source_frame" not in stored_image_evidence(packet, original)
    packet.payload["camera_source_id"] = "wide"
    packet.payload["image_evidence"]["padding"] = "x" * 32550
    assert "source_frame" not in stored_image_evidence(packet, original)
