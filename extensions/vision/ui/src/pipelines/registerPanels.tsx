import React from "react";
import type { ToposyncHost } from "@toposync/plugin-api";
import { ManualPanel } from "../../../../../frontend/packages/pipeline-ui/ManualPanel";
import { VisionConfigCard, VisionGroupEventsConfigCard, VisionSpatialRelationEventConfigCard } from "./VisionPanels";
import { GestureConfigCard } from "./HumanMotionPanels";
import { BestFrameConfigCard } from "./BestFrame";
import { FilterSizeConfigCard, TrackedObjectActivityCard } from "./ObjectActivityPanels";
import { ObjectCropConfigCard } from "./ObjectCrop";

const components = {
  "vision.filter_size": FilterSizeConfigCard,
  "vision.tracked_object_activity": TrackedObjectActivityCard,
  "vision.classify_image": VisionConfigCard,
  "vision.track": VisionConfigCard,
  "vision.detect": VisionConfigCard,
  "vision.pose_estimate": VisionConfigCard,
  "vision.segment_instances": VisionConfigCard,
  "vision.group_events": VisionGroupEventsConfigCard,
  "vision.gesture_recognize": GestureConfigCard,
  "vision.spatial_relation_event": VisionSpatialRelationEventConfigCard,
  "vision.crop_objects": ObjectCropConfigCard,
  "vision.best_frame": BestFrameConfigCard,
};

export function registerVisionPanels(host: ToposyncHost) {
  for (const [operatorId, Card] of Object.entries(components)) {
    host.registerPipelineOperatorPanel({
      id: operatorId + ".panel", operatorId,
      hideScalarFields: Card === BestFrameConfigCard || Card === FilterSizeConfigCard || Card === TrackedObjectActivityCard,
      fieldMetrics: Card === VisionConfigCard && operatorId !== "vision.pose_estimate"
        ? { confidence_threshold: "vision.confidence" } : undefined,
      render: props => <ManualPanel panel={props}><Card /></ManualPanel>,
    });
  }
}
