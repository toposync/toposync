"""Capture-bound image geometry shared by event observations."""

from toposync.runtime.pipelines.inspection import frame_reference
from toposync.runtime.pipelines.image_geometry import inspection_geometry
from toposync.runtime.pipelines.images import resolve_image_artifact_for_data
from toposync.runtime.pipelines.runtime import Packet


def observe_image(packet: Packet) -> dict | None:
    reference = frame_reference(packet)
    name, image = resolve_image_artifact_for_data(packet, input_artifact_name=None)
    shape = getattr(image, "shape", ())
    artifact = packet.artifacts.get(name)
    if (reference is None or not reference.get("device_id") or not reference.get("source_id")
            or reference.get("published_at") is None or artifact is None or len(shape) < 2):
        return None
    original = artifact.metadata.get("image_geometry")
    if not isinstance(original, dict) or original.get("capture_evidence") != packet.payload.get("capture_evidence"):
        return None
    geometry = inspection_geometry(original, shape[1], shape[0], reference)
    return {"frame_reference": reference, "geometry": geometry} if geometry is not None else None

