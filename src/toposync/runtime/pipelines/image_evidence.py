"""Bind optional diagnostic annotations to the pixels actually stored."""

from copy import deepcopy
import json

from .image_geometry import geometry_matrix, source_pixels


def stored_image_evidence(packet, artifact) -> dict | None:
    if artifact.private:
        return None
    camera = packet.payload.get("camera_id")
    source = packet.payload.get("camera_source_id")
    origin = None
    if all(isinstance(value, str) and 0 < len(value) <= 256 for value in (camera, source)):
        origin = {"camera_id": camera, "source_id": source}
    raw = packet.payload.get("image_evidence")
    if raw is None and origin:
        raw = {"annotations": []}
    if not isinstance(raw, dict):
        return None
    try:
        encoded = json.dumps(raw, allow_nan=False)
        if len(encoded.encode()) > 32768:
            return None
        result = json.loads(encoded)
    except (ValueError, TypeError, RecursionError):
        return None
    annotations = result.get("annotations")
    if not isinstance(annotations, list) or len(annotations) > 16:
        return None
    geometry = artifact.metadata.get("image_geometry") or {}
    size = geometry.get("image_size")
    shape = getattr(artifact.data, "shape", ())
    if len(shape) < 2 or size != [shape[1], shape[0]]:
        geometry = {}
        size = None
    result["image_size"] = size
    for item in annotations:
        if not isinstance(item, dict) or any(not isinstance(item.get(key), str) or len(item[key]) > 512
                                             for key in ("id", "label")):
            return None
        item.pop("polygon", None)
        item["overlay_status"] = "geometry_unavailable"
        evidence = item.get("capture_evidence")
        if not isinstance(evidence, dict) or evidence != geometry.get("capture_evidence"):
            item["overlay_status"] = "different_capture"
            continue
        try:
            import numpy as np

            observation = item.get("image_observation") or {}
            reference = observation.get("frame_reference") or {}
            if any(reference.get(key) != evidence.get(key) or key not in evidence
                   for key in ("capture_instance", "generation", "sequence")):
                continue
            original = observation["geometry"]
            ow, oh = original["image_size"]
            width, height = size
            target = geometry_matrix(geometry, width, height)
            source = geometry_matrix(original, ow, oh)
            if original["source_size"] != geometry["source_size"]:
                continue
            box = item["bbox01"]
            if len(box) != 4 or not all(type(v) in (int, float) and np.isfinite(v) and 0 <= v <= 1 for v in box):
                continue
            left, top, right, bottom = box
            if left >= right or top >= bottom:
                continue
            points = np.array([[left*ow, top*oh], [right*ow, top*oh],
                               [right*ow, bottom*oh], [left*ow, bottom*oh]])
            pixels = source_pixels(points, np.linalg.inv(target) @ source)
            # Do not invent a clipped box where an operator removed its support.
            if np.any(pixels < 0) or np.any(pixels > [width, height]):
                item["overlay_status"] = "outside_image"
                continue
            for domain in geometry.get("valid_domains", []):
                projected = source_pixels(pixels, np.asarray(domain["matrix"]))
                if np.any(projected < 0) or np.any(projected > domain["size"]):
                    raise ValueError("Outside valid image domain")
            item["polygon"] = pixels.tolist()
            item["overlay_status"] = "matched"
        except (ValueError, TypeError, KeyError, IndexError, np.linalg.LinAlgError):
            continue
    result.pop("origin", None)
    if origin:
        result["origin"] = origin
    return deepcopy(result)
