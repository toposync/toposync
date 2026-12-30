import React from "react";
import type { PanelEditors } from "./panelEditors";
import { PipelinePanelBoundary } from "../PipelinePanelBoundary";
import type { PipelineOperatorPanel } from "@toposync/plugin-api";
import "./HumanMotionPanels.css";
import { panelControls, PanelPreview } from "./panelEditors";
import { buildFilterExpressionUpstreamContext } from "./filterExpressionContext";
import { panelInputPath } from "./panelInputPath";
import type { TopologyEdge } from "../../topology/topologyTypes";
import { buildPipelineStepPreviewRequest, resolveBoundCropCameraSource, referenceFromPreview } from "./pipelineStepSnapshots";
import { usePipelineReferenceCapture } from "./pipelineReferenceCapture";

import type { CameraContextsResponse, CamerasIndexResponse, PipelineOperatorDefinition } from "../../../../../util/api";
import { i18n } from "../../../../../util/i18n";

import type { CameraAreaOption, InteractiveStep, TelemetryFieldInspectorRequest } from "../../types";

import {
  CategoryGateConfigCard,
  DebounceConfigCard,
  DebugConfigCard,
  FilterConfigCard,
  NotifyConfigCard,
  VelocityThrottleConfigCard,
  ScheduleGateConfigCard,
  StationaryEventConfigCard,
  StoreImagesConfigCard,
  ThrottleConfigCard,
} from "./CorePanels";
type UpdateConfig = (updater: (config: Record<string, unknown>) => Record<string, unknown>) => void;

type Props = {
  step: InteractiveStep;
  index: number;
  steps: InteractiveStep[];
  topologyEdges?: readonly TopologyEdge[];
  operatorsById: Record<string, PipelineOperatorDefinition>;
  config: Record<string, unknown>;
  pipelineName: string | null;
  processingServerId: string;
  readOnly?: boolean;
  onOpenProcessingServers?: () => void;

  interactiveCameraId: string;
  camerasIndex: CamerasIndexResponse;
  activeCameraContexts: CameraContextsResponse | null;
  activeCameraContextsError: string | null;
  cameraAreaOptions: CameraAreaOption[];
  operatorPanels?: Record<string, PipelineOperatorPanel>;

  showAdvanced: boolean;
  onUpdateConfig: UpdateConfig;
  onInsertStepAfter?: (afterUid: string, operatorId: string, defaultsOverride?: Record<string, unknown>) => void;
  onOpenTelemetryField?: (request: TelemetryFieldInspectorRequest) => void;
};

function BuiltinOperatorConfigPanel({
  step,
  index,
  steps,
  operatorsById,
  config,
  pipelineName,
  readOnly,
  showAdvanced,
  onUpdateConfig,
}: Props): React.ReactElement | null {
  const operatorId = step.operatorId;
  const { t } = i18n.useI18n();

  if (operatorId === "core.schedule_gate") {
    return <ScheduleGateConfigCard config={config} showAdvanced={showAdvanced} onUpdateConfig={onUpdateConfig} />;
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
  return null;
}

export function OperatorConfigPanel(props: Props): React.ReactElement | null {
  const panel = props.operatorPanels?.[props.step.operatorId];
  return <>
    {(!panel || panel.placement === "after") && <BuiltinOperatorConfigPanel {...props} />}
    {panel && <ExtensionPanel key={JSON.stringify([panel.id, props.step.uid])} {...props} panel={panel} />}
  </>;
}

function ExtensionPanel(props: Props & { panel: PipelineOperatorPanel }) {
  const { panel } = props;
  const preview = React.useMemo(() => buildPipelineStepPreviewRequest(
    props.steps, props.index, props.pipelineName, props.step.nodeId, props.operatorsById,
  ), [props.steps, props.index, props.pipelineName, props.step.nodeId, props.operatorsById]);
  const resolution = referenceFromPreview(preview, props.processingServerId);
  const requestText = !props.readOnly && resolution.enabled ? JSON.stringify(resolution.request) : "";
  const request = React.useMemo(() => requestText ? JSON.parse(requestText) : null, [requestText]);
  const revision = JSON.stringify([requestText, props.step.uid, props.step.nodeId, props.config]);
  const referenceCapture = usePipelineReferenceCapture(request, revision,
    props.readOnly ? "read_only" : resolution.enabled ? "invalid_graph" : resolution.reason.code);
  const cameras = React.useMemo(() => (props.camerasIndex.cameras ?? []).map(camera => ({
    id: camera.id, name: camera.name, enabled: camera.enabled, control: { type: camera.control?.type },
    sources: camera.sources?.map(source => ({
      id: source.id, name: source.name, enabled: source.enabled, is_default: source.is_default,
      kind: source.kind, role: source.role, video: { width: source.video?.width, height: source.video?.height },
    })),
  })), [props.camerasIndex]);
  const bound = React.useMemo(() => resolveBoundCropCameraSource(props.steps, props.index), [props.steps, props.index]);
  const upstream = React.useCallback(() => buildFilterExpressionUpstreamContext(
    props.steps, props.index, props.operatorsById,
  ), [props.steps, props.index, props.operatorsById]);
  const inputPath = React.useCallback(() => panelInputPath(
    props.steps, props.index, props.operatorsById, props.topologyEdges,
  ), [props.steps, props.index, props.operatorsById, props.topologyEdges]);
  const editable = !props.readOnly;
  const active = React.useRef(false);
  React.useLayoutEffect(() => {
    active.current = editable;
    return () => { active.current = false; };
  }, [editable]);
  const edit: UpdateConfig = updater => {
    if (active.current) props.onUpdateConfig(updater);
  };
  const { uid, operatorId, nodeId } = props.step;
  return <PanelPreview preview={preview} bound={bound}>
    <PipelinePanelBoundary render={() => panel.render({
      i18n, operatorId, stepUid: uid, nodeId, purpose: "manual", cameras,
      processingServerId: props.processingServerId || "local", cameraId: props.interactiveCameraId,
      config: props.config, showAdvanced: props.showAdvanced, referenceCapture,
      upstreamOperators: props.steps.slice(0, props.index).map(item => item.operatorId),
      downstreamOperators: props.steps.slice(props.index + 1).map(item => item.operatorId),
      availableOperators: Object.keys(props.operatorsById),
      openProcessingServers: props.onOpenProcessingServers,
      editors: {
        ...panelControls, upstream, inputPath, bound,
        preview: preview.enabled ? { enabled: true } : preview,
        contexts: props.activeCameraContexts, contextError: props.activeCameraContextsError,
        areas: props.cameraAreaOptions,
      } satisfies PanelEditors,
      ...(editable ? {
        editConfig: edit,
      } : {}),
      ...(editable && props.onInsertStepAfter ? {
        insertStepAfter: (id: string, initial?: Record<string, unknown>) => {
          if (active.current) props.onInsertStepAfter?.(uid, id, initial);
        },
      } : {}),
      openTelemetry: props.onOpenTelemetryField ? metric => props.onOpenTelemetryField?.({
        ...metric, stepUid: uid, nodeId, operatorId,
      }) : undefined,
      updateConfig: patch => edit(previous => ({ ...previous, ...patch })),
      replaceConfig: next => edit(() => next),
    })} />
  </PanelPreview>;
}
