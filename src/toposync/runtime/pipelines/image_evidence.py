"""Bind optional diagnostic annotations to the pixels actually stored."""

from copy import deepcopy
import json

from .image_geometry import geometry_matrix, source_pixels


def _source_crop(packet, artifact):
    """Only describe unscaled crops from a known, untransformed source."""
    meta = artifact.metadata
    name = meta.get("source_artifact_name")
    parent = packet.artifacts.get(name) if isinstance(name, str) else None
    if parent is None or parent is artifact or parent.private:
        return None
    box = meta.get("bbox01")
    if (
        not isinstance(box, list)
        or len(box) != 4
        or not all(type(v) in (int, float) and 0 <= v <= 1 for v in box)
    ):
        return None
    geometry = parent.metadata.get("image_geometry") or {}
    evidence = packet.payload.get("capture_evidence")
    shape = getattr(parent.data, "shape", ())
    if (
        len(shape) < 2
        or not isinstance(evidence, dict)
        or geometry.get("capture_evidence") != evidence
        or geometry.get("source_size") != [shape[1], shape[0]]
        or geometry.get("image_size") != geometry["source_size"]
        or geometry.get("valid_domains")
        or geometry.get("to_source") != [[1, 0, 0], [0, 1, 0], [0, 0, 1]]
    ):
        return None
    height, width = round((box[3] - box[1]) * shape[0]), round((box[2] - box[0]) * shape[1])
    if min(width, height) <= 0 or tuple(getattr(artifact.data, "shape", ())[:2]) != (height, width):
        return None
    instance = evidence.get("capture_instance")
    if (
        not isinstance(instance, str)
        or not 0 < len(instance) <= 256
        or any(
            type(evidence.get(k)) is not int or evidence[k] < 0 for k in ("generation", "sequence")
        )
    ):
        return None
    return {
        "bbox01": box,
        "capture_instance": instance,
        "generation": evidence["generation"],
        "sequence": evidence["sequence"],
    }


def _source_frame(packet, artifact, origin):
    from .presentation import frame_presentation

    if packet.artifacts.get(artifact.name) is not artifact:
        return None
    presentation = frame_presentation(packet, artifact.name)
    if not presentation or not (geometry := presentation["geometry"]):
        return None
    frame = presentation["frame"]
    if frame["device_id"] != origin["camera_id"] or frame["source_id"] != origin["source_id"]:
        return None

    import numpy as np

    width, height = presentation["image_size"]
    # Check intermediate domains too: a crop followed by padding can look like identity.
    for domain in [*geometry["valid_domains"],
                   {"size": geometry["source_size"], "matrix": geometry["to_source"]}]:
        sx, sy = domain["size"][0] / width, domain["size"][1] / height
        expected = [[sx, 0, (sx - 1) / 2], [0, sy, (sy - 1) / 2], [0, 0, 1]]
        if not np.allclose(domain["matrix"], expected, rtol=0, atol=1e-7):
            return None

    result = {key: frame[key] for key in ("capture_instance", "generation", "sequence")}
    result.update(version=1, source_size=geometry["source_size"], time_basis="unknown")
    clock = packet.payload["source"].get("clock_domain")
    if isinstance(clock, str) and 0 < len(clock) <= 128:
        result["clock_domain"] = clock
    media = packet.payload.get("media")
    if isinstance(media, dict) and type(media.get("ts")) in (int, float) and np.isfinite(media["ts"]):
        if media.get("time_reference") == {"kind": "host_observation"}:
            result["time_basis"] = "host_observation"
        elif not media.get("time_reference"):
            result["time_basis"] = "media"
    if packet.metadata.get("ptz_view_requires_qualification"):
        epoch = packet.metadata.get("ptz_motion_epoch")
        result["view_epoch"] = (
            epoch if packet.metadata.get("ptz_geometry_safe") is True and type(epoch) is int else None
        )
    return result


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
        encoded = json.dumps({k: v for k, v in raw.items() if k != "source_frame"}, allow_nan=False)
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
    result.pop("source_crop", None)
    result.pop("origin", None)
    if origin:
        result["origin"] = origin
        if crop := _source_crop(packet, artifact):
            result["source_crop"] = crop
        elif size and (frame := _source_frame(packet, artifact, origin)):
            result["source_frame"] = frame
            if len(json.dumps(result, allow_nan=False).encode()) > 32768:
                del result["source_frame"]
    return deepcopy(result)
