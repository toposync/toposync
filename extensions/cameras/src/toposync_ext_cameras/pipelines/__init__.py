from .operators import (
    CameraSourceConfig,
    MotionBgSubAdaptiveConfig,
    MotionGateConfig,
    MotionSampleBgConfig,
    ObjectDetectionYOLOConfig,
    ObjectTrackingYOLOConfig,
    YoloBackend,
    YoloBackendConfig,
    YoloObject,
    register_camera_pipeline_operators as register_camera_core_pipeline_operators,
)
from .postprocess import (
    AreaRestrictionConfig,
    ArtifactPrivacyConfig,
    CameraMappingConfig,
    ImageCropConfig,
    ImagePrivacyConfig,
    ImagePerspectiveCropConfig,
    ImageAdjustConfig,
    ImageResizeConfig,
    VelocityEstimationConfig,
    register_camera_postprocess_operators,
)


def register_camera_pipeline_operators(registry):  # noqa: ANN001
    register_camera_core_pipeline_operators(registry)
    from .visual_region import register_visual_region_operator
    register_visual_region_operator(registry)
    from .region_occurrence import register_region_occurrence_operator
    from .parking_activity import register_parking_activity_operator
    register_region_occurrence_operator(registry)
    register_parking_activity_operator(registry)
    try:
        from toposync_ext_vision.pipelines import register_vision_pipeline_operators
    except Exception:
        return
    register_vision_pipeline_operators(registry)

__all__ = [
    "CameraSourceConfig",
    "MotionBgSubAdaptiveConfig",
    "MotionGateConfig",
    "MotionSampleBgConfig",
    "ObjectTrackingYOLOConfig",
    "ObjectDetectionYOLOConfig",
    "YoloObject",
    "YoloBackend",
    "YoloBackendConfig",
    "ArtifactPrivacyConfig",
    "ImageCropConfig",
    "ImagePrivacyConfig",
    "ImagePerspectiveCropConfig",
    "ImageAdjustConfig",
    "ImageResizeConfig",
    "CameraMappingConfig",
    "AreaRestrictionConfig",
    "VelocityEstimationConfig",
    "register_camera_core_pipeline_operators",
    "register_camera_pipeline_operators",
    "register_camera_postprocess_operators",
]
