import React from "react";
import type { ToposyncHost } from "@toposync/plugin-api";
import { ManualPanel } from "../../../../../frontend/packages/pipeline-ui/ManualPanel";
import { CameraProviderPanel } from "./CameraProviderPanel";
import * as cards from "./CameraPanels";
import { PersonGroundConfigCard, PointingConfigCard } from "./HumanMotionPanels";

export function registerCameraPanels(host: ToposyncHost) {
  const components = {
    "camera.tracked_objects": CameraProviderPanel,
    "camera.event_gate": CameraProviderPanel,
    "camera.recording_reference": CameraProviderPanel,
    "camera.source": cards.CameraSourceConfigCard,
    "camera.onvif_event_source": cards.OnvifEventSourceConfigCard,
    "camera.person_ground_estimate": PersonGroundConfigCard,
    "camera.pointing_target": PointingConfigCard,
    "camera.velocity_estimation": cards.VelocityEstimationConfigCard,
    "camera.motion_gate": cards.MotionGateConfigCard,
    "camera.motion_bgsub_adaptive": cards.MotionBgSubAdaptiveConfigCard,
    "camera.motion_sample_bg": cards.MotionSampleBgConfigCard,
    "camera.image_crop": cards.ImageCropConfigCard,
    "camera.image_perspective_crop": cards.ImagePerspectiveCropConfigCard,
    "camera.image_adjust": cards.ImageAdjustConfigCard,
    "camera.image_privacy": cards.ImagePrivacyConfigCard,
    "camera.artifact_privacy": cards.ArtifactPrivacyConfigCard,
    "camera.image_resize": cards.ImageResizeConfigCard,
  };
  for (const [operatorId, Card] of Object.entries(components)) {
    host.registerPipelineOperatorPanel({
      id: operatorId + ".panel", operatorId,
      hideScalarFields: Card === CameraProviderPanel,
      fieldMetrics: operatorId.startsWith("camera.motion_") ? { threshold: "motion.score" } : undefined,
      render: props => <ManualPanel panel={props}><Card /></ManualPanel>,
    });
  }
}
