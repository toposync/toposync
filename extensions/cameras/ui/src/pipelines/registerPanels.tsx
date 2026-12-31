import React from "react";
import type { ToposyncHost } from "@toposync/plugin-api";
import { ManualPanel } from "../../../../../frontend/packages/pipeline-ui/ManualPanel";
import { CameraProviderPanel } from "./CameraProviderPanel";
import { lazyView } from "../../../../../frontend/shared/lazyView";
import { PersonGroundConfigCard, PointingConfigCard } from "./HumanMotionPanels";

export function registerCameraPanels(host: ToposyncHost) {
  const card = (name: keyof typeof import("./CameraPanels")) => lazyView(
    () => import("./CameraPanels").then(module => module[name]),
    (key, fallback) => host.i18n.t(key, {}, fallback),
  );
  const components = {
    "camera.tracked_objects": CameraProviderPanel,
    "camera.event_gate": CameraProviderPanel,
    "camera.recording_reference": CameraProviderPanel,
    "camera.source": card("CameraSourceConfigCard"),
    "camera.onvif_event_source": card("OnvifEventSourceConfigCard"),
    "camera.person_ground_estimate": PersonGroundConfigCard,
    "camera.pointing_target": PointingConfigCard,
    "camera.velocity_estimation": card("VelocityEstimationConfigCard"),
    "camera.motion_gate": card("MotionGateConfigCard"),
    "camera.motion_bgsub_adaptive": card("MotionBgSubAdaptiveConfigCard"),
    "camera.motion_sample_bg": card("MotionSampleBgConfigCard"),
    "camera.image_crop": card("ImageCropConfigCard"),
    "camera.image_perspective_crop": card("ImagePerspectiveCropConfigCard"),
    "camera.image_adjust": card("ImageAdjustConfigCard"),
    "camera.image_privacy": card("ImagePrivacyConfigCard"),
    "camera.artifact_privacy": card("ArtifactPrivacyConfigCard"),
    "camera.image_resize": card("ImageResizeConfigCard"),
  };
  for (const [operatorId, Card] of Object.entries(components)) {
    host.registerPipelineOperatorPanel({
      id: operatorId + ".panel", operatorId,
      hideScalarFields: Card === CameraProviderPanel,
      fieldMetrics: operatorId.startsWith("camera.motion_") ? { threshold: "motion.score" } : undefined,
      render: props => <ManualPanel panel={props}><Card /></ManualPanel>,
    });
  }
  return {
    OnvifStateGateConfigCard: card("OnvifStateGateConfigCard"),
    CameraMappingConfigCard: card("CameraMappingConfigCard"),
    AreaRestrictionConfigCard: card("AreaRestrictionConfigCard"),
  };
}
