import React from "react";
import { GestureConfigCard, PersonGroundConfigCard, PointingConfigCard } from "./HumanMotionPanels";
import type { PipelineOperatorPanel } from "@toposync/plugin-api";
import { buildPipelineStepReferenceRequest } from "./pipelineStepSnapshots";
import { usePipelineReferenceCapture } from "./pipelineReferenceCapture";

import type { CameraContextsResponse, CamerasIndexResponse, PipelineOperatorDefinition } from "../../../../../util/api";
import { i18n } from "../../../../../util/i18n";

import type { CameraAreaOption, InteractiveStep, SelectOption, TelemetryFieldInspectorRequest } from "../../types";

import {
  CategoryGateConfigCard,
  CinematicDirectorConfigCard,
  DebounceConfigCard,
  DebugConfigCard,
  DemandGateConfigCard,
  FilterConfigCard,
  HomeAssistantBooleanStateConfigCard,
  HomeAssistantNotifyConfigCard,
  NotifyConfigCard,
  PublishVideoConfigCard,
  VelocityThrottleConfigCard,
  ScheduleGateConfigCard,
  StationaryEventConfigCard,
  StoreImagesConfigCard,
  ThrottleConfigCard,
} from "./CorePanels";
import {
  AreaRestrictionConfigCard,
  ArtifactPrivacyConfigCard,
  CameraMappingConfigCard,
  CameraSourceConfigCard,
  ImageAdjustConfigCard,
  ImageCropConfigCard,
  ImagePrivacyConfigCard,
  ImagePerspectiveCropConfigCard,
  ImageResizeConfigCard,
  MotionBgSubAdaptiveConfigCard,
  MotionGateConfigCard,
  MotionSampleBgConfigCard,
  ObjectCropConfigCard,
  OnvifEventSourceConfigCard,
  OnvifStateGateConfigCard,
  VelocityEstimationConfigCard,
} from "./CameraPanels";
import {
  VisionConfigCard,
  VisionGroupEventsConfigCard,
  VisionSpatialRelationEventConfigCard,
} from "./VisionPanels";

type UpdateConfig = (updater: (config: Record<string, unknown>) => Record<string, unknown>) => void;

type Props = {
  step: InteractiveStep;
  index: number;
  steps: InteractiveStep[];
  operatorsById: Record<string, PipelineOperatorDefinition>;
  config: Record<string, unknown>;
  pipelineName: string | null;
  processingServerId: string;
  readOnly?: boolean;
  onOpenProcessingServers?: () => void;

  interactiveCameraId: string;
  camerasIndex: CamerasIndexResponse;
  cameraSelectOptions: SelectOption[];
  cameraSelectOptionById: Map<string, SelectOption>;
  activeCameraContexts: CameraContextsResponse | null;
  activeCameraContextsError: string | null;
  cameraAreaOptions: CameraAreaOption[];
  operatorPanels?: Record<string, PipelineOperatorPanel>;

  showAdvanced: boolean;
  onUpdateConfig: UpdateConfig;
  onInsertStepAfter: (afterUid: string, operatorId: string, defaultsOverride?: Record<string, unknown>) => void;
  onOpenTelemetryField?: (request: TelemetryFieldInspectorRequest) => void;
};

function BuiltinOperatorConfigPanel({
  step,
  index,
  steps,
  operatorsById,
  config,
  pipelineName,
  processingServerId,
  onOpenProcessingServers,
  interactiveCameraId,
  camerasIndex,
  cameraSelectOptions,
  cameraSelectOptionById,
  activeCameraContexts,
  activeCameraContextsError,
  cameraAreaOptions,
  operatorPanels = {},
  readOnly,
  showAdvanced,
  onUpdateConfig,
  onInsertStepAfter,
  onOpenTelemetryField,
}: Props): React.ReactElement | null {
  const operatorId = step.operatorId;
  const { t } = i18n.useI18n();

  if (operatorId === "core.schedule_gate") {
    return <ScheduleGateConfigCard config={config} showAdvanced={showAdvanced} onUpdateConfig={onUpdateConfig} />;
  }
  if (operatorId === "camera.source") {
    return (
      <CameraSourceConfigCard
        config={config}
        camerasIndex={camerasIndex}
        cameraSelectOptions={cameraSelectOptions}
        cameraSelectOptionById={cameraSelectOptionById}
        onUpdateConfig={onUpdateConfig}
      />
    );
  }
  if (operatorId === "camera.onvif_state_gate") {
    return (
      <OnvifStateGateConfigCard
        config={config}
        camerasIndex={camerasIndex}
        cameraSelectOptions={cameraSelectOptions}
        cameraSelectOptionById={cameraSelectOptionById}
        showAdvanced={showAdvanced}
        onUpdateConfig={onUpdateConfig}
      />
    );
  }
  if (operatorId === "camera.onvif_event_source") {
    return (
      <OnvifEventSourceConfigCard
        config={config}
        camerasIndex={camerasIndex}
        cameraSelectOptions={cameraSelectOptions}
        cameraSelectOptionById={cameraSelectOptionById}
        showAdvanced={showAdvanced}
        onUpdateConfig={onUpdateConfig}
      />
    );
  }
  if (
    operatorId === "vision.classify_image" ||
    operatorId === "vision.track" ||
    operatorId === "vision.detect" ||
    operatorId === "vision.pose_estimate" ||
    operatorId === "vision.segment_instances"
  ) {
    return (
      <VisionConfigCard
        operatorId={operatorId}
        stepUid={step.uid}
        nodeId={step.nodeId}
        config={config}
        processingServerId={processingServerId}
        showAdvanced={showAdvanced}
        onUpdateConfig={onUpdateConfig}
        steps={steps}
        index={index}
        operatorsById={operatorsById}
        onInsertStepAfter={onInsertStepAfter}
        onOpenTelemetryField={onOpenTelemetryField}
        onOpenProcessingServers={onOpenProcessingServers}
      />
    );
  }
  if (operatorId === "vision.group_events") {
    return (
      <VisionGroupEventsConfigCard
        config={config}
        showAdvanced={showAdvanced}
        onUpdateConfig={onUpdateConfig}
      />
    );
  }
  if (operatorId === "camera.person_ground_estimate") {
    return <PersonGroundConfigCard config={config} onUpdateConfig={onUpdateConfig} showAdvanced={showAdvanced} contexts={activeCameraContexts} />;
  }
  if (operatorId === "vision.gesture_recognize") {
    return <GestureConfigCard config={config} onUpdateConfig={onUpdateConfig} showAdvanced={showAdvanced} />;
  }
  if (operatorId === "camera.pointing_target") {
    return <PointingConfigCard config={config} onUpdateConfig={onUpdateConfig} showAdvanced={showAdvanced} />;
  }
  if (operatorId === "vision.spatial_relation_event") {
    return (
      <VisionSpatialRelationEventConfigCard
        config={config}
        showAdvanced={showAdvanced}
        onUpdateConfig={onUpdateConfig}
      />
    );
  }
  if (operatorId === "core.category_gate") {
    return <CategoryGateConfigCard config={config} onUpdateConfig={onUpdateConfig} />;
  }
  if (operatorId === "core.filter") {
    return <FilterConfigCard config={config} steps={steps} index={index} operatorsById={operatorsById} onUpdateConfig={onUpdateConfig} />;
  }
  if (operatorId === "core.stationary_event") {
    return <StationaryEventConfigCard config={config} showAdvanced={showAdvanced} onUpdateConfig={onUpdateConfig} />;
  }
  if (operatorId === "camera.camera_mapping") {
    return (
      <CameraMappingConfigCard
        interactiveCameraId={interactiveCameraId}
        activeCameraContexts={activeCameraContexts}
        activeCameraContextsError={activeCameraContextsError}
      />
    );
  }
  if (operatorId === "camera.area_restriction") {
    return (
      <AreaRestrictionConfigCard
        config={config}
        interactiveCameraId={interactiveCameraId}
        activeCameraContexts={activeCameraContexts}
        activeCameraContextsError={activeCameraContextsError}
        cameraAreaOptions={cameraAreaOptions}
        onUpdateConfig={onUpdateConfig}
      />
    );
  }
  if (operatorId === "camera.velocity_estimation") {
    return (
      <VelocityEstimationConfigCard
        config={config}
        steps={steps}
        index={index}
        showAdvanced={showAdvanced}
        onUpdateConfig={onUpdateConfig}
      />
    );
  }
  if (operatorId === "camera.motion_gate") {
    return (
      <MotionGateConfigCard
        config={config}
        stepUid={step.uid}
        nodeId={step.nodeId}
        pipelineName={pipelineName}
        steps={steps}
        operatorsById={operatorsById}
        index={index}
        showAdvanced={showAdvanced}
        onUpdateConfig={onUpdateConfig}
        onOpenTelemetryField={onOpenTelemetryField}
      />
    );
  }
  if (operatorId === "camera.motion_bgsub_adaptive") {
    return (
      <MotionBgSubAdaptiveConfigCard
        config={config}
        stepUid={step.uid}
        nodeId={step.nodeId}
        pipelineName={pipelineName}
        steps={steps}
        operatorsById={operatorsById}
        index={index}
        showAdvanced={showAdvanced}
        onUpdateConfig={onUpdateConfig}
        onOpenTelemetryField={onOpenTelemetryField}
      />
    );
  }
  if (operatorId === "camera.motion_sample_bg") {
    return (
      <MotionSampleBgConfigCard
        config={config}
        stepUid={step.uid}
        nodeId={step.nodeId}
        pipelineName={pipelineName}
        steps={steps}
        operatorsById={operatorsById}
        index={index}
        showAdvanced={showAdvanced}
        onUpdateConfig={onUpdateConfig}
        onOpenTelemetryField={onOpenTelemetryField}
      />
    );
  }
  if (operatorId === "camera.image_crop") {
    return (
      <ImageCropConfigCard
        config={config}
        pipelineName={pipelineName}
        steps={steps}
        operatorsById={operatorsById}
        index={index}
        showAdvanced={showAdvanced}
        onUpdateConfig={onUpdateConfig}
      />
    );
  }
  if (operatorId === "camera.image_perspective_crop") {
    return (
      <ImagePerspectiveCropConfigCard
        config={config}
        pipelineName={pipelineName}
        steps={steps}
        operatorsById={operatorsById}
        index={index}
        showAdvanced={showAdvanced}
        onUpdateConfig={onUpdateConfig}
      />
    );
  }
  if (operatorId === "camera.image_adjust") {
    return <ImageAdjustConfigCard config={config} showAdvanced={showAdvanced} onUpdateConfig={onUpdateConfig} />;
  }
  if (operatorId === "camera.image_privacy") {
    return (
      <ImagePrivacyConfigCard
        config={config}
        pipelineName={pipelineName}
        steps={steps}
        operatorsById={operatorsById}
        index={index}
        showAdvanced={showAdvanced}
        onUpdateConfig={onUpdateConfig}
      />
    );
  }
  if (operatorId === "camera.artifact_privacy") {
    return (
      <ArtifactPrivacyConfigCard
        config={config}
        steps={steps}
        index={index}
        operatorsById={operatorsById}
        onUpdateConfig={onUpdateConfig}
      />
    );
  }
  if (operatorId === "core.throttle") {
    return <ThrottleConfigCard config={config} showAdvanced={showAdvanced} onUpdateConfig={onUpdateConfig} />;
  }
  if (operatorId === "core.velocity_throttle") {
    return (
      <VelocityThrottleConfigCard config={config} showAdvanced={showAdvanced} onUpdateConfig={onUpdateConfig} />
    );
  }
  if (operatorId === "core.debounce") {
    return <DebounceConfigCard config={config} showAdvanced={showAdvanced} onUpdateConfig={onUpdateConfig} />;
  }
  if (operatorId === "camera.image_resize") {
    return <ImageResizeConfigCard config={config} onUpdateConfig={onUpdateConfig} />;
  }
  if (operatorId === "vision.crop_objects") {
    return <ObjectCropConfigCard config={config} showAdvanced={showAdvanced} onUpdateConfig={onUpdateConfig} />;
  }
  if (operatorId === "core.debug") {
    return (
      <DebugConfigCard
        config={config}
        pipelineName={pipelineName}
        steps={steps}
        index={index}
        showAdvanced={showAdvanced}
        onUpdateConfig={onUpdateConfig}
      />
    );
  }
  if (operatorId === "core.store_images") {
    return (
      <StoreImagesConfigCard
        config={config}
        pipelineName={pipelineName}
        nodeId={step.nodeId}
        steps={steps}
        index={index}
        operatorsById={operatorsById}
        showAdvanced={showAdvanced}
        onUpdateConfig={onUpdateConfig}
      />
    );
  }
  if (operatorId === "core.notification_preview") {
    return (
      <label className="pipelinesLabel">
        <span>{t("core.ui.pipelines.panels.store_images.input_artifact")}</span>
        <input className="pipelinesInput" type="text" readOnly={readOnly} placeholder="main"
          value={String(config.input_artifact_name ?? "main")}
          onChange={(event) => {
            const name = event.target.value;
            onUpdateConfig((previous) => ({ ...previous, input_artifact_name: name }));
          }} />
      </label>
    );
  }
  if (operatorId === "core.notify") {
    return <NotifyConfigCard config={config} showAdvanced={showAdvanced} onUpdateConfig={onUpdateConfig} />;
  }
  if (operatorId === "home_assistant.notify") {
    return <HomeAssistantNotifyConfigCard config={config} showAdvanced={showAdvanced} onUpdateConfig={onUpdateConfig} />;
  }
  if (operatorId === "home_assistant.boolean_state") {
    return <HomeAssistantBooleanStateConfigCard config={config} showAdvanced={showAdvanced} onUpdateConfig={onUpdateConfig} />;
  }
  if (operatorId === "stream.demand_gate") {
    return <DemandGateConfigCard config={config} showAdvanced={showAdvanced} onUpdateConfig={onUpdateConfig} />;
  }
  if (operatorId === "stream.publish_video") {
    return <PublishVideoConfigCard config={config} showAdvanced={showAdvanced} onUpdateConfig={onUpdateConfig} />;
  }
  if (operatorId === "cinematic.director_source") {
    return (
      <CinematicDirectorConfigCard
        config={config}
        camerasIndex={camerasIndex}
        cameraSelectOptions={cameraSelectOptions}
        cameraSelectOptionById={cameraSelectOptionById}
        showAdvanced={showAdvanced}
        onUpdateConfig={onUpdateConfig}
      />
    );
  }

  return null;
}

export function OperatorConfigPanel(props: Props): React.ReactElement | null {
  const panel = props.operatorPanels?.[props.step.operatorId];
  const resolution = React.useMemo(() => buildPipelineStepReferenceRequest(
    props.steps, props.index, props.pipelineName, props.step.nodeId, props.operatorsById,
    props.processingServerId,
  ), [props.steps, props.index, props.pipelineName, props.step.nodeId, props.operatorsById, props.processingServerId]);
  const requestText = !props.readOnly && resolution.enabled ? JSON.stringify(resolution.request) : "";
  const request = React.useMemo(() => requestText ? JSON.parse(requestText) : null, [requestText]);
  const revision = JSON.stringify([requestText, props.step.uid, props.step.nodeId, props.config]);
  const referenceCapture = usePipelineReferenceCapture(request, revision,
    props.readOnly ? "read_only" : resolution.enabled ? "invalid_graph" : resolution.reason.code);
  const extension = panel?.render({
    i18n, operatorId: props.step.operatorId, stepUid: props.step.uid, nodeId: props.step.nodeId,
    processingServerId: props.processingServerId || "local", cameraId: props.interactiveCameraId,
    config: props.config, showAdvanced: props.showAdvanced,
    referenceCapture,
    updateConfig: patch => props.onUpdateConfig(previous => ({ ...previous, ...patch })),
    replaceConfig: next => props.onUpdateConfig(() => next),
  });
  return <>{(!panel || panel.placement === "after") && <BuiltinOperatorConfigPanel {...props} />}{extension}</>;
}
