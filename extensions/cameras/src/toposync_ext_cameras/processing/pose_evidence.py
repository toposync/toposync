"""Shared image-pose evidence for spatial estimates."""


def foot_mask_conflicts(pose: dict) -> set[str]:
    """Foot landmarks contradicted by another person’s mask in this image."""
    metadata = pose.get("metadata")
    names = metadata.get("foot_mask_conflicts") if isinstance(metadata, dict) else None
    if pose.get("skeleton_id") != "mediapipe_pose_33" or not isinstance(names, list):
        return set()
    return {
        name for name in ("left_heel", "right_heel", "left_foot_index", "right_foot_index")
        if name in names
    }
