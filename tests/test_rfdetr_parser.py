from __future__ import annotations

import numpy as np
import pytest

from toposync_ext_vision.processing.parsers import parse_rfdetr_outputs
from toposync_ext_vision.processing.trackers import ByteWorldTrackerBackend
from toposync_ext_vision.registry import ModelManifest


def _build_manifest(
    *,
    box_format: str = "cxcywh01",
    source: str = "test",
    labels: list[str] | None = None,
) -> ModelManifest:
    return ModelManifest(
        model_id="rfdetr_det_small",
        display_name="RF-DETR Small",
        task="detection",
        runtime="onnxruntime",
        artifact_format="onnx",
        artifact_path="models/rfdetr_det_small.onnx",
        input={
            "width": 512,
            "height": 512,
            "layout": "nchw",
            "color_order": "rgb",
            "tensor_name": "input",
            "normalization": {
                "mean": [123.675, 116.28, 103.53],
                "std": [58.395, 57.12, 57.375],
            },
        },
        postprocess={
            "type": "rfdetr_detr",
            "output_name": "dets",
            "label_output_name": "labels",
            "box_format": box_format,
        },
        classes={
            "source": source,
            "labels": labels if labels is not None else ["person", "car", "dog"],
        },
    )


def test_rfdetr_parser_decodes_top_query_class_pairs() -> None:
    manifest = _build_manifest()
    outputs = {
        "dets": np.asarray(
            [
                [
                    [0.5, 0.5, 0.2, 0.4],
                    [0.2, 0.3, 0.2, 0.2],
                ]
            ],
            dtype=np.float32,
        ),
        "labels": np.asarray(
            [
                [
                    [-10.0, 5.0, -8.0],
                    [4.0, -8.0, -9.0],
                ]
            ],
            dtype=np.float32,
        ),
    }

    detections = parse_rfdetr_outputs(outputs, manifest=manifest)

    assert [item.label for item in detections] == ["car", "person"]
    assert detections[0].bbox01 == pytest.approx((0.4, 0.3, 0.6, 0.7), abs=1e-6)
    assert detections[1].bbox01 == pytest.approx((0.1, 0.2, 0.3, 0.4), abs=1e-6)
    assert detections[0].metadata.get("parser") == "rfdetr_detr"


def test_rfdetr_parser_can_decode_declared_xyxy_boxes() -> None:
    manifest = _build_manifest(box_format="xyxy01")
    outputs = {
        "dets": np.asarray([[[0.1, 0.2, 0.3, 0.4]]], dtype=np.float32),
        "labels": np.asarray([[[0.0, 5.0, -8.0]]], dtype=np.float32),
    }

    detections = parse_rfdetr_outputs(outputs, manifest=manifest)

    assert detections[0].bbox01 == pytest.approx((0.1, 0.2, 0.3, 0.4), abs=1e-6)


def test_one_query_can_offer_several_labels_but_only_one_track_per_frame():
    manifest = _build_manifest(labels=["person", "car", "boat"])
    tracker = ByteWorldTrackerBackend(open_confidence_threshold=0.5, continue_confidence_threshold=0.25)
    # A second query has an identical box. It is a separate measurement and must survive.
    boxes = np.asarray([[[.5, .5, .3, .5]] * 3], dtype=np.float32)
    identifiers = {}
    for stamp, (car, boat) in enumerate([(1.3, .3), (.2, .5), (1.4, -.4)], start=1):
        outputs = {
            "dets": boxes,
            "labels": np.asarray([[[-8, car, boat], [1, -8, -8], [-8, -8, -8]]], dtype=np.float32),
        }
        candidates = parse_rfdetr_outputs(outputs, manifest=manifest)
        assert {item.label for item in candidates} == {"car", "boat", "person"}
        tracks = tracker.update("garage", None, candidates, frame_ts=stamp)
        assert sorted(item.label for item in tracks) == ["car", "person"]
        for track in tracks:
            assert identifiers.setdefault(track.label, track.tracking_id) == track.tracking_id

    # A category filter can still request an alternative classification.
    [alternative] = parse_rfdetr_outputs(outputs, manifest=manifest, categories={"boat"})
    assert alternative.label == "boat"


def test_rfdetr_parser_maps_official_coco_category_ids() -> None:
    manifest = _build_manifest(source="coco80", labels=[])
    logits = np.full((1, 1, 91), -10.0, dtype=np.float32)
    logits[0, 0, 1] = 5.0
    outputs = {
        "dets": np.asarray([[[0.5, 0.5, 0.2, 0.4]]], dtype=np.float32),
        "labels": logits,
    }

    detections = parse_rfdetr_outputs(outputs, manifest=manifest, categories={"person"})

    assert len(detections) == 1
    assert detections[0].label == "person"
    assert detections[0].label_id == 1
    assert detections[0].bbox01 == pytest.approx((0.4, 0.3, 0.6, 0.7), abs=1e-6)


def test_rfdetr_parser_skips_empty_coco_category_slots() -> None:
    manifest = _build_manifest(source="coco80", labels=[])
    logits = np.full((1, 1, 91), -10.0, dtype=np.float32)
    logits[0, 0, 12] = 5.0
    outputs = {
        "dets": np.asarray([[[0.5, 0.5, 0.2, 0.4]]], dtype=np.float32),
        "labels": logits,
    }

    assert parse_rfdetr_outputs(outputs, manifest=manifest) == []


def test_rfdetr_parser_respects_category_filter() -> None:
    manifest = _build_manifest()
    outputs = {
        "dets": np.asarray([[[0.5, 0.5, 0.2, 0.4]]], dtype=np.float32),
        "labels": np.asarray([[[0.0, 5.0, -8.0]]], dtype=np.float32),
    }

    detections = parse_rfdetr_outputs(outputs, manifest=manifest, categories={"person"})

    assert detections == []
