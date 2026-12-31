import { StationaryObservationSummary, supportsStationaryObservation, stationaryObservationTranslations } from "./notifications/StationaryObservationSummary";
import React from "react";
import { registerCameraPanels } from "./pipelines/registerPanels";
import { lazyView } from "../../../../frontend/shared/lazyView";
import { ManualPanel } from "../../../../frontend/packages/pipeline-ui/ManualPanel";
import { AutomaticNativeObservationPanel, AutomaticObservationStatus } from "./pipelines/AutomaticNativeObservationPanel";
import { LineCrossingPanel } from "./pipelines/LineCrossingPanel";
import { AutomaticPassageProfile, UnusualPassagePanel } from "./pipelines/UnusualPassagePanel";
import { WallPassageReviews } from "./pipelines/PassageGeometryReview";
import { passageReviewTranslations } from "./pipelines/passageReviewTranslations";
import { passageTranslations } from "./pipelines/passageTranslations";
import { VisualRegionPanel, visualRegionTranslations } from "./pipelines/VisualRegionPanel";
import type { ToposyncHost } from "@toposync/plugin-api";

import { createCameraElementType } from "./elements/CameraElementType";
import { createCameraRecipeReview } from "./settings/CameraRecipeReview";
import { CAMERAS_SETTINGS_PANEL } from "./constants";
import { detectorTranslations } from "./settings/detectorTranslations";
import { AudioFileAnalysis } from "./settings/AudioFileAnalysis";
import { cameraPlacementTranslations, createAddCameraTool } from "./tools/addCameraTool";
import { camerasTranslations } from "./translations";
import { createHumanObservationRenderer } from "./notifications/HumanObservationRenderer";
import { humanObservationTranslations } from "./notifications/humanObservationTranslations";
import { AudioObservationDetails, audioHistoryTranslations, supportsAudioObservation } from "./notifications/AudioObservationDetails";

export function activate(host: ToposyncHost): void {
  const text = (key: string, fallback: string) => host.i18n.t(key, {}, fallback);
  const loadPanorama = () => import("./live/LivePanoramaView");
  const LivePanoramaView = lazyView(() => loadPanorama().then(module => module.LivePanoramaView), text);
  const LivePanoramaSelectorContent = lazyView(() => loadPanorama().then(module => module.LivePanoramaSelectorContent), text);
  const LivePanoramaSelectorTrigger = lazyView(() => loadPanorama().then(module => module.LivePanoramaSelectorTrigger), text);
  const CamerasSettingsPanelContent = lazyView(
    () => import("./settings/CamerasSettingsPanel").then(module => module.CamerasSettingsPanelContent), text,
  );
  const { OnvifStateGateConfigCard, CameraMappingConfigCard, AreaRestrictionConfigCard } = registerCameraPanels(host);
  host.registerPipelineOperatorPanel({ id: "com.toposync.cameras.automatic-native", operatorId: "camera.onvif_state_gate",
    renderStatus: status => <AutomaticObservationStatus status={status} i18n={host.i18n} />,
    renderSummary: config => <p>{host.i18n.t(config.enabled === true ? "ext.cameras.automatic.native.qualified" : "ext.cameras.automatic.native.continuous")}{config.enabled === true && <><br />{host.i18n.t(config.fallback_to_video === true ? "ext.cameras.automatic.native.fallback" : "ext.cameras.automatic.native.no_fallback")}</>}</p>,
    render: props => props.purpose === "automatic" ? <AutomaticNativeObservationPanel {...props} /> : <ManualPanel panel={props}><OnvifStateGateConfigCard /></ManualPanel> });
  host.i18n.registerTranslations(passageTranslations);
  host.i18n.registerTranslations(passageReviewTranslations);
  host.registerElementEditorPanel?.({
    id: "com.toposync.cameras.passage-review", elementType: "com.toposync.structural.wall",
    render: props => <WallPassageReviews {...props} i18n={host.i18n} />,
  });
  host.registerPipelineOperatorPanel({
    id: "com.toposync.cameras.line-crossing", operatorId: "camera.line_crossing",
    render: props => <LineCrossingPanel key={props.stepUid} {...props} />,
  });
  host.registerPipelineOperatorPanel({
    id: "com.toposync.cameras.passage-exposure", operatorId: "camera.passage_exposure",
    render: props => <LineCrossingPanel key={props.stepUid} {...props} />,
  });
  host.registerPipelineOperatorPanel({
    id: "com.toposync.cameras.passage-mapping", operatorId: "camera.camera_mapping",
    render: props => <><ManualPanel panel={props}><CameraMappingConfigCard /></ManualPanel>
      {props.showAdvanced && <label className="formChoice"><input type="checkbox"
      checked={props.config.qualify_passage_exposure === true}
      onChange={event => props.updateConfig({ qualify_passage_exposure: event.target.checked })} />
      {props.i18n.t("ext.cameras.passage.qualify")}</label>}</>,
  });
  host.registerPipelineOperatorPanel({
    id: "com.toposync.cameras.unusual-passage", operatorId: "camera.unusual_passage",
    renderStatus: status => <AutomaticPassageProfile status={status} i18n={host.i18n} />,
    render: props => <UnusualPassagePanel key={props.stepUid} {...props} />,
  });
  host.i18n.registerTranslations(visualRegionTranslations);
  host.registerPipelineOperatorPanel({ id: "com.toposync.cameras.panorama-region", operatorId: "camera.panorama_region",
    render: props => <VisualRegionPanel host={host} {...props} /> });
  host.registerPipelineOperatorPanel({ id: "com.toposync.cameras.area-preview", operatorId: "camera.area_restriction",
    render: props => <><ManualPanel panel={props}><AreaRestrictionConfigCard /></ManualPanel>
      <VisualRegionPanel host={host} {...props} area /></> });
  host.registerPipelineOperatorPanel({ id: "com.toposync.cameras.region-occurrence", operatorId: "camera.region_occurrence",
    render: ({ i18n, config, updateConfig }) => <div className="pipelinesOperatorConfigCard">
      <p>{i18n.t("ext.cameras.visual_region.observation_connection")}</p>
      <label className="pipelinesLabel"><span>{i18n.t("ext.cameras.visual_region.name")}</span><input className="pipelinesInput" value={String(config.region_name || "")} onChange={event => updateConfig({ region_name: event.target.value })} /></label>
      <label className="pipelinesLabel"><span>{i18n.t("ext.cameras.visual_region.occurrence")}</span><select className="pipelinesSelect" value={String(config.mode || "presence")} onChange={event => updateConfig({ mode: event.target.value })}>
        <option value="presence">{i18n.t("ext.cameras.visual_region.presence")}</option><option value="entry">{i18n.t("ext.cameras.visual_region.entry")}</option>
      </select></label>
      <label className="pipelinesLabel"><span>{i18n.t("ext.cameras.visual_region.duration")}</span><input className="pipelinesInput" type="number" min={0} max={3600} step={.1} value={Number(config.minimum_duration_seconds ?? 1)} onChange={event => updateConfig({ minimum_duration_seconds: Number(event.target.value) })} /></label>
    </div> });
  host.i18n.registerTranslations(camerasTranslations);
  host.i18n.registerTranslations(cameraPlacementTranslations);
  host.i18n.registerTranslations(detectorTranslations);
  host.i18n.registerTranslations(stationaryObservationTranslations);
  host.registerNotificationDetailPanel?.({ id: "com.toposync.cameras.stationary-summary", supports: supportsStationaryObservation,
    replacesRendererSummary: true, renderSummary: notification => <StationaryObservationSummary notification={notification} i18n={host.i18n} />, render: () => null });
  host.i18n.registerTranslations(humanObservationTranslations);
  host.i18n.registerTranslations(audioHistoryTranslations);
  host.registerNotificationDetailPanel?.({ id: "com.toposync.cameras.audio", supports: supportsAudioObservation,
    render: notification => <AudioObservationDetails notification={notification} i18n={host.i18n} /> });
  host.registerNotificationRenderer(createHumanObservationRenderer(host));
  host.registerRenderView({
    id: "com.toposync.cameras.live-panorama",
    group: "cameras",
    name: { key: "ext.cameras.live_panorama.title", fallback: "Panorâmica ao vivo" },
    description: { key: "ext.cameras.live_panorama.description", fallback: "Vídeo atual sobre o panorama capturado, com apontamento visual." },
    icon: "video", order: 35,
    toolbarSelector: {
      title: { key: "ext.cameras.live_panorama.select_camera", fallback: "Selecionar câmera panorâmica" },
      supportsNotificationFocus: true,
      renderTrigger: ({ open, notificationCameraSources }) => (
        <LivePanoramaSelectorTrigger i18n={host.i18n} open={open} notificationCameraSources={notificationCameraSources} />
      ),
      renderContent: ({ close }) => <LivePanoramaSelectorContent i18n={host.i18n} close={close} />,
    },
    render: ({ notificationCameraSources }) => <LivePanoramaView host={host} notificationCameraSources={notificationCameraSources} />,
  });
  host.registerSettingsPanel({
    ...CAMERAS_SETTINGS_PANEL,
    render: props => <CamerasSettingsPanelContent ui={host.ui} {...props} />,
    hasDevices: settings => Array.isArray(settings.devices) && settings.devices.length > 0,
  });
  host.registerSettingsPanel({
    id: "com.toposync.cameras.audio-tools",
    icon: "wave-square",
    managesOwnPersistence: true,
    name: { key: "ext.cameras.audio.toolsTitle", fallback: "Audio tools" },
    description: { key: "ext.cameras.audio.toolsDescription" },
    render: ({ i18n }) => <div className="settingsPanel"><AudioFileAnalysis i18n={i18n} /></div>,
  });
  host.registerPipelineReviewPanel?.(createCameraRecipeReview(host.i18n));
  host.registerElementType(createCameraElementType(host));
  host.registerEditorTool(createAddCameraTool(host.i18n));
}
