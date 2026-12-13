import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { resolveToposyncUrl, type HostI18n, type HostUi, type SettingsPanel } from "@toposync/plugin-api";

import {
  discoverOnvifDevices,
  fetchCameraContexts,
  fetchCameraPipelines,
  fetchCamerasIndex,
  fetchCameraSnapshotDetails,
  fetchCameraSourceHealth,
  fetchProcessingServers,
  fetchRtspSnapshot,
  fetchStreamPublications,
  inspectOnvif,
  probeCameraRtsp,
  probeRtsp,
  updateCameraSourcePublication,
} from "../api/camerasApi";
import { CAMERAS_EXTENSION_ID } from "../constants";
import {
  createDefaultCameraSource,
  createUniqueId,
  parseCameras,
  readCameraIngestConfig,
  sourceAddressForDisplay,
  serializeCameras,
} from "../parsing";
import type {
  CameraConfig,
  CameraContextsResponse,
  CameraControlType,
  CameraIngestConfig,
  CameraOnvifConfig,
  CameraPipelinePreset,
  CameraPipelinesResponse,
  CameraSourceConfig,
  CameraSourceHealthItem,
  CameraSourceHealthResponse,
  OnvifDiscoveredDeviceInfo,
  OnvifDiscoverResponse,
  OnvifInspectResponse,
  OnvifProfileInfo,
  ProcessingServer,
  RtspProbeResponse,
  StreamPublication,
} from "../types";
import { CameraPipelinePresetModal } from "./CameraPipelinePresetModal";
import { CameraObservationPresetModal } from "./CameraObservationPresetModal";
import { useDetectionModelStatus } from "./useDetectionModelStatus";
import { PrepareDetectionModelButton } from "./DetectionModelPreparation";
import { detectorFailureKey, detectorProgress, detectorReason } from "./detectorTranslations";
import {
  DEFAULT_DETECTION_MODEL_ID,
  DEFAULT_DETECTION_MODEL_NAME,
  canPrepareDetectionModel,
  findDetectionModel,
  isActiveDetectionModelInstall,
  isDetectionModelReady,
  readDetectionModelCatalog,
} from "./visionModelCatalog";
import { CameraOnvifResourcesModal } from "./CameraOnvifResourcesModal";
import { SubModal } from "../ui/SubModal";
import { CameraSourcePanoramaSection } from "./CameraSourcePanoramaSection";
import { CameraVideoCheck } from "./CameraVideoCheck";
import { probeOutcome, reconcileSavedVideos, safeVideoAddress, savedVideoMatches, videoAddressValid, videoFailure } from "./cameraVideoSetup";

type TranslateFn = ReturnType<HostI18n["useI18n"]>["t"];

export function createCamerasSettingsPanel(ui: HostUi): SettingsPanel {
  return {
    id: CAMERAS_EXTENSION_ID,
    emptyCompositionAction: "camera",
    icon: "video",
    name: { key: "ext.cameras.settings.name", fallback: "Cameras" },
    description: { key: "ext.cameras.settings.desc" },
    render: (props) => <CamerasSettingsPanelContent ui={ui} {...props} />,
  };
}

function normalizeServerId(value: string | null | undefined): string {
  return String(value || "local").trim().toLowerCase() || "local";
}

function normalizeIngestConfig(value: CameraIngestConfig | undefined): CameraIngestConfig {
  return readCameraIngestConfig(value);
}

function serverDisplayName(serverId: string | null | undefined, servers: ProcessingServer[], t: TranslateFn): string {
  const normalized = normalizeServerId(serverId);
  if (normalized === "local") return t("ext.cameras.settings.ingest.host.local", {}, "Ambiente principal");
  const server = servers.find((item) => normalizeServerId(item.id) === normalized);
  const name = String(server?.name || "").trim();
  return name ? `${name} (${normalized})` : normalized;
}

function useDelayedStatusText(active: boolean, initialText: string, delayedText: string, delayMs: number): string {
  const [delayed, setDelayed] = useState(false);
  const [elapsedSeconds, setElapsedSeconds] = useState(0);

  useEffect(() => {
    if (!active) {
      setDelayed(false);
      setElapsedSeconds(0);
      return undefined;
    }
    setDelayed(false);
    setElapsedSeconds(0);
    const timer = window.setTimeout(() => setDelayed(true), Math.max(0, delayMs));
    const interval = window.setInterval(() => {
      setElapsedSeconds((value) => value + 1);
    }, 1000);
    return () => {
      window.clearTimeout(timer);
      window.clearInterval(interval);
    };
  }, [active, delayMs]);

  const text = active && delayed ? delayedText : initialText;
  if (!active || elapsedSeconds <= 0) return text;
  return `${text} (${elapsedSeconds}s)`;
}

function ingestSelectValue(source: CameraSourceConfig): string {
  const ingest = normalizeIngestConfig(source.ingest);
  if (ingest.mode === "centralized") return `centralized:${normalizeServerId(ingest.host_server_id)}`;
  return ingest.mode;
}

function ingestModeLabel(mode: CameraIngestConfig["mode"], t: TranslateFn): string {
  if (mode === "direct") return t("ext.cameras.settings.ingest.mode.direct", {}, "Direto");
  if (mode === "runtime_local") return t("ext.cameras.settings.ingest.mode.runtime_local", {}, "Por servidor");
  return t("ext.cameras.settings.ingest.mode.centralized", {}, "Centralizado");
}

function ingestCentralizerLabel(source: CameraSourceConfig, servers: ProcessingServer[], t: TranslateFn): string {
  const ingest = normalizeIngestConfig(source.ingest);
  if (ingest.mode === "direct") return t("ext.cameras.settings.ingest.centralizer.none", {}, "Não centralizado");
  if (ingest.mode === "runtime_local") return t("ext.cameras.settings.ingest.centralizer.flow_host", {}, "Servidor do fluxo");
  return serverDisplayName(ingest.host_server_id, servers, t);
}

function ingestPathLabel(source: CameraSourceConfig, t: TranslateFn): string {
  const ingest = normalizeIngestConfig(source.ingest);
  if (ingest.mode === "direct") {
    return t("ext.cameras.settings.ingest.path.direct", {}, "Direta");
  }
  return t("ext.cameras.settings.ingest.path.ingest", {}, "RTSP do ingest");
}

function sourceRoleLabel(role: string, t: TranslateFn): string {
  if (role === "main") return t("ext.cameras.settings.sources.role.main", {}, "Principal");
  if (role === "sub") return t("ext.cameras.settings.sources.role.sub", {}, "Baixa resolução");
  if (role === "zoom") return t("ext.cameras.settings.sources.role.zoom", {}, "Zoom");
  return t("ext.cameras.settings.sources.role.custom", {}, "Personalizada");
}

function sourceOriginLabel(source: CameraSourceConfig, t: TranslateFn): string {
  if (source.origin.type === "onvif_profile") {
    return source.origin.profile_name?.trim()
      ? `ONVIF: ${source.origin.profile_name}`
      : t("ext.cameras.settings.sources.origin.onvif", {}, "Perfil ONVIF");
  }
  return t("ext.cameras.settings.sources.origin.rtsp", {}, "RTSP manual");
}

function sourceRtspRequest(source: CameraSourceConfig): { url: string; username: string; password: string } | null {
  const url = String(source.origin.rtsp_url || "").trim();
  if (!url) return null;
  return {
    url,
    username: String(source.origin.stream_username || ""),
    password: String(source.origin.stream_password || ""),
  };
}

function sourceResolutionLabel(source: CameraSourceConfig, locale: string): string {
  const width = source.video.width;
  const height = source.video.height;
  const fps = source.video.fps;
  const codec = source.video.codec?.trim();
  const parts: string[] = [];
  if (typeof width === "number" && typeof height === "number") parts.push(`${width}×${height}`);
  if (typeof fps === "number") parts.push(`${fps.toLocaleString(locale)} fps`);
  if (codec) parts.push(codec);
  return parts.join(" / ");
}

const CAMERA_PIPELINE_PRESET_CARDS: {
  id: CameraPipelinePreset;
  requiresMapping: boolean;
  titleKey: string;
  titleFallback: string;
  descriptionKey: string;
  descriptionFallback: string;
  stepsKey: string;
  stepsFallback: string;
}[] = [
  { id: "visual_state", requiresMapping: false, titleKey: "ext.cameras.visualState.title", titleFallback: "Sensor visual",
    descriptionKey: "ext.cameras.visualState.description", descriptionFallback: "Reconheça estados visíveis com exemplos da câmera.",
    stepsKey: "ext.cameras.visualState.steps", stepsFallback: "Configure região, estados e fotos no operador" },
  { id: "audio_anomaly", requiresMapping: false, titleKey: "ext.cameras.audioRecipe.title", titleFallback: "Som acima da referência",
    descriptionKey: "ext.cameras.audioRecipe.description", descriptionFallback: "Compare o som com uma referência normal da fonte.",
    stepsKey: "ext.cameras.audioRecipe.steps", stepsFallback: "Escolha uma referência e salve desativado" },
  { id: "doorbell_visitor", requiresMapping: true, titleKey: "ext.cameras.visitor.title", titleFallback: "Visitante e campainha",
    descriptionKey: "ext.cameras.visitor.description", descriptionFallback: "Pessoa em área próxima de um evento configurado da câmera.",
    stepsKey: "ext.cameras.cat.steps", stepsFallback: "Revise a imagem e o intervalo observado" },
  ...(["area_presence", "area_entry", "area_group_entry"] as const).map((id) => ({
    id, requiresMapping: true,
    titleKey: `ext.cameras.area.${id === "area_presence" ? "presence" : id === "area_group_entry" ? "group" : "entry"}.title`,
    titleFallback: id === "area_presence" ? "Pessoas e pets em uma área" : id === "area_group_entry" ? "Pessoas entrando juntas" : "Entrada em uma área",
    descriptionKey: `ext.cameras.area.${id === "area_presence" ? "presence" : id === "area_group_entry" ? "group" : "entry"}.description`,
    descriptionFallback: "Observações por sujeito e área, com imagem e duração.",
    stepsKey: "ext.cameras.cat.steps", stepsFallback: "Revise a imagem e o intervalo observado",
  })),
  ...(["cat_litter_use", "cat_drinking"] as const).map((id) => ({
    id, requiresMapping: false,
    titleKey: `ext.cameras.cat.${id === "cat_litter_use" ? "litter" : "water"}.title`,
    titleFallback: id === "cat_litter_use" ? "Atividade na caixa de areia" : "Gato bebendo água",
    descriptionKey: `ext.cameras.cat.${id === "cat_litter_use" ? "litter" : "water"}.description`,
    descriptionFallback: "Observe a ação visível; proximidade não confirma uso.",
    stepsKey: "ext.cameras.cat.steps", stepsFallback: "Revise a imagem e o intervalo observado",
  })),
  {
    id: "person_vehicle_interaction",
    requiresMapping: true,
    titleKey: "ext.cameras.pipeline_preset.person_vehicle_interaction.title",
    titleFallback: "Pessoa próxima de veículo",
    descriptionKey: "ext.cameras.pipeline_preset.person_vehicle_interaction.card_desc",
    descriptionFallback: "Observe quando uma pessoa permanece próxima de um veículo. Não confirma interação ou intenção.",
    stepsKey: "ext.cameras.pipeline_preset.person_vehicle_interaction.steps",
    stepsFallback: "Requer mapeamento · duração e imagem no histórico",
  },
  {
    id: "people_individual",
    requiresMapping: true,
    titleKey: "ext.cameras.pipeline_preset.people_individual.title",
    titleFallback: "Ocorrências individuais de pessoas",
    descriptionKey: "ext.cameras.pipeline_preset.people_individual.card_desc",
    descriptionFallback: "Mantenha uma ocorrência separada para cada pessoa acompanhada no mapa.",
    stepsKey: "ext.cameras.pipeline_preset.people_individual.steps",
    stepsFallback: "Requer mapeamento · imagem no histórico",
  },
  {
    id: "people_quiet",
    requiresMapping: true,
    titleKey: "ext.cameras.pipeline_preset.people_quiet.title",
    titleFallback: "Presença agrupada de pessoas e pets",
    descriptionKey: "ext.cameras.pipeline_preset.people_quiet.card_desc",
    descriptionFallback: "Reúna a atividade acompanhada de pessoas e pets em uma ocorrência.",
    stepsKey: "ext.cameras.pipeline_preset.people_quiet.steps",
    stepsFallback: "Requer mapeamento · imagem no histórico",
  },
  {
    id: "presence_area",
    requiresMapping: true,
    titleKey: "ext.cameras.pipeline_preset.presence_area.title",
    titleFallback: "Grupos por proximidade",
    descriptionKey: "ext.cameras.pipeline_preset.presence_area.card_desc",
    descriptionFallback: "Reúna pessoas e pets próximos no mapa. A proximidade não indica parentesco ou intenção.",
    stepsKey: "ext.cameras.pipeline_preset.presence_area.steps",
    stepsFallback: "Requer mapeamento · imagem no histórico",
  },
  {
    id: "vehicle_stopped",
    requiresMapping: true,
    titleKey: "ext.cameras.pipeline_preset.vehicle_stopped.title",
    titleFallback: "Veículo parou",
    descriptionKey: "ext.cameras.pipeline_preset.vehicle_stopped.card_desc",
    descriptionFallback: "Observe uma parada a partir da posição e velocidade estimadas do veículo.",
    stepsKey: "ext.cameras.pipeline_preset.vehicle_stopped.steps",
    stepsFallback: "Requer mapeamento · duração e imagem no histórico",
  },
  {
    id: "person_stopped",
    requiresMapping: true,
    titleKey: "ext.cameras.pipeline_preset.person_stopped.title",
    titleFallback: "Pessoa parou",
    descriptionKey: "ext.cameras.pipeline_preset.person_stopped.card_desc",
    descriptionFallback: "Observe uma parada a partir da posição e velocidade estimadas da pessoa.",
    stepsKey: "ext.cameras.pipeline_preset.person_stopped.steps",
    stepsFallback: "Requer mapeamento · duração e imagem no histórico",
  },
  {
    id: "people_simple",
    requiresMapping: false,
    titleKey: "ext.cameras.pipeline_preset.people_simple.title",
    titleFallback: "Detecção de pessoas",
    descriptionKey: "ext.cameras.pipeline_preset.people_simple.card_desc",
    descriptionFallback: "Observe pessoas sem precisar mapear a câmera.",
    stepsKey: "ext.cameras.pipeline_preset.people_simple.steps",
    stepsFallback: "Sem mapeamento · imagem no histórico",
  },
];

function sourceHealthFor(
  health: CameraSourceHealthResponse | null,
  cameraId: string,
  sourceId: string,
): CameraSourceHealthItem | null {
  return (
    health?.sources?.find(
      (item) => String(item.camera_id || "").trim() === cameraId && String(item.camera_source_id || "").trim() === sourceId,
    ) ?? null
  );
}

function navigateInApp(pathname: string): void {
  if (typeof window === "undefined") return;
  const next = resolveToposyncUrl(String(pathname || "/"));
  if (window.location.pathname !== next) window.history.pushState(null, "", next);
  try {
    window.dispatchEvent(new PopStateEvent("popstate"));
  } catch {
    window.dispatchEvent(new Event("popstate"));
  }
}

function openSettingsPanel(panelId: string): void {
  if (typeof window === "undefined") return;
  window.dispatchEvent(new CustomEvent("toposync:open-settings-panel", { detail: { panelId } }));
}

function openCompositionEditor(compositionId: string, elementId?: string, initialAction?: string): void {
  if (typeof window === "undefined") return;
  const normalized = String(compositionId || "").trim();
  if (!normalized) return;
  window.dispatchEvent(new CustomEvent("toposync:open-composition-editor", { detail: { compositionId: normalized, elementId, initialAction } }));
}

function slugSourceId(value: string, fallback: string): string {
  const slug = value
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9_-]+/g, "_")
    .replace(/^_+|_+$/g, "")
    .slice(0, 80);
  return slug || fallback;
}

function suggestedCameraName(device: OnvifDiscoveredDeviceInfo, t: TranslateFn): string {
  const name = String(device.name || "").trim();
  if (name) return name;
  const hardware = String(device.hardware || "").trim();
  if (hardware) return hardware;
  const sourceIp = String(device.source_ip || "").trim();
  if (sourceIp) return `ONVIF ${sourceIp}`;
  return t("ext.cameras.settings.camera_type_onvif", {}, "ONVIF");
}

function discoverySummary(result: OnvifDiscoverResponse, t: TranslateFn): string {
  if (result.devices.length === 1) return t("ext.cameras.settings.suggestions.found_one");
  if (result.devices.length) return t("ext.cameras.settings.suggestions.found", { count: result.devices.length });
  if (result.only_known) return t("ext.cameras.settings.suggestions.known");
  const none = t("ext.cameras.settings.suggestions.none", {}, t("ext.cameras.video.none"));
  return result.only_known === false ? `${none} ${t("ext.cameras.settings.suggestions.retry")}` : none;
}

function suggestedCameraXaddr(device: OnvifDiscoveredDeviceInfo): string {
  return (
    String(device.xaddr || "").trim() ||
    String(device.xaddrs?.[0] || "").trim() ||
    (String(device.source_ip || "").trim() ? `http://${String(device.source_ip || "").trim()}/onvif/device_service` : "")
  );
}

function roleFromProfile(profile: OnvifProfileInfo, index: number): CameraSourceConfig["role"] {
  const text = `${profile.name || ""} ${profile.token || ""}`.toLowerCase();
  if (text.includes("zoom")) return "zoom";
  if (text.includes("sub") || text.includes("low") || text.includes("minor")) return "sub";
  return index === 0 ? "main" : "custom";
}

function newSourceIngest(shared: boolean | undefined): CameraSourceConfig["ingest"] | undefined {
  return shared === false ? { mode: "direct", host_server_id: "local" } : undefined;
}

function sourceFromOnvifProfile(profile: OnvifProfileInfo, index: number, t: TranslateFn, shared?: boolean): CameraSourceConfig {
  const role = roleFromProfile(profile, index);
  const id = slugSourceId(profile.token || profile.name || `source_${index + 1}`, `source_${index + 1}`);
  return createDefaultCameraSource(index, {
    ingest: newSourceIngest(shared),
    id,
    name: profile.name?.trim() || sourceRoleLabel(role, t),
    is_default: index === 0,
    role,
    view_id: role === "zoom" ? "zoom" : "main",
    origin: {
      type: "onvif_profile",
      rtsp_url: String(profile.stream_uri || "").trim(),
      profile_token: profile.token,
      profile_name: profile.name,
      has_ptz: Boolean(profile.has_ptz),
    },
    video: {
      width: profile.width ?? null,
      height: profile.height ?? null,
      fps: profile.fps ?? null,
      codec: profile.encoding || null,
    },
  });
}

function mergeOnvifSources(existing: CameraSourceConfig[], profiles: OnvifProfileInfo[], t: TranslateFn, shared?: boolean): CameraSourceConfig[] {
  const discovered = profiles.map((profile, index) => sourceFromOnvifProfile(profile, index, t, shared));
  const byToken = new Map(
    discovered.map((source) => [String(source.origin.profile_token || "").trim(), source] as const).filter(([token]) => token),
  );
  const usedTokens = new Set<string>();
  const merged = existing.map((source) => {
    const token = String(source.origin.profile_token || "").trim();
    const next = token ? byToken.get(token) : null;
    if (!next) return source;
    usedTokens.add(token);
    if (source.origin.type === "rtsp") {
      return { ...source, origin: { ...source.origin, profile_name: next.origin.profile_name, has_ptz: next.origin.has_ptz } };
    }
    return {
      ...source,
      name: source.name || next.name,
      role: next.role,
      view_id: source.view_id || next.view_id,
      origin: {
        ...source.origin,
        ...next.origin,
        rtsp_url: String(next.origin.rtsp_url || source.origin.rtsp_url || "").trim(),
      },
      video: { ...source.video, ...next.video },
    };
  });
  for (const source of discovered) {
    const token = String(source.origin.profile_token || "").trim();
    if (!token || !usedTokens.has(token)) merged.push({ ...source, is_default: merged.length === 0 });
  }
  const hasDefault = merged.some((source) => source.enabled && source.kind === "video" && source.is_default);
  return merged.map((source, index) => ({ ...source, is_default: hasDefault ? source.is_default : index === 0 }));
}

function RelayProfileSelector({ camera, source, t, onChange }: {
  camera: CameraConfig;
  source: CameraSourceConfig;
  t: TranslateFn;
  onChange: (profile: OnvifProfileInfo | null) => void;
}): React.ReactElement {
  const [profiles, setProfiles] = useState<OnvifProfileInfo[]>([]);
  const [loading, setLoading] = useState(false);
  const [failed, setFailed] = useState(false);
  const selected = source.origin.profile_token || "";

  async function loadProfiles() {
    if (!camera.onvif?.xaddr) return;
    setLoading(true);
    setFailed(false);
    try {
      const result = await inspectOnvif({
        xaddr: camera.onvif.xaddr, username: camera.onvif.username || "",
        password: camera.onvif.password || "", timeout_ms: 5000,
      });
      setProfiles(result.profiles);
    } catch {
      setFailed(true);
    } finally {
      setLoading(false);
    }
  }

  return <div className="field">
    <label className="label">
      {t("ext.cameras.settings.sources.relay_profile")}
      <select className="input" value={selected} onChange={(event) => {
        onChange(profiles.find((profile) => profile.token === event.target.value) || null);
      }}>
        <option value="">{t("ext.cameras.settings.sources.onvif_profile_unset")}</option>
        {selected && !profiles.some((profile) => profile.token === selected) && <option value={selected}>{selected}</option>}
        {profiles.map((profile) => <option key={profile.token} value={profile.token}>
          {profile.name || profile.token}{profile.name && profile.name !== profile.token ? ` (${profile.token})` : ""}
          {profile.width && profile.height ? ` · ${profile.width}×${profile.height}` : ""}
        </option>)}
      </select>
    </label>
    <button className="chipButton" type="button" disabled={loading} onClick={() => void loadProfiles()}>
      {t(loading ? "ext.cameras.settings.onvif_discovering" : "ext.cameras.settings.sources.list_profiles")}
    </button>
    {failed && <div role="alert" className="errorText">{t("ext.cameras.settings.sources.profile_lookup_failed")}</div>}
  </div>;
}

function CamerasSettingsPanelContent({
  ui,
  i18n,
  settings,
  updateSettings,
  savedSettings,
  saveRevision = 0,
  saveSettings,
  dirty,
  saving,
  firstSteps,
}: Parameters<SettingsPanel["render"]>[0] & { ui: HostUi }): React.ReactElement {
  const { t, locale } = i18n.useI18n();
  const cameras = useMemo(() => parseCameras(settings), [settings]);
  const savedCameras = useMemo(() => parseCameras(savedSettings ?? {}), [savedSettings]);
  const previousSaved = useRef<CameraConfig[] | null>(null);
  const [preparedRevision, setPreparedRevision] = useState(0);
  const [publicationFailure, setPublicationFailure] = useState<ReturnType<typeof videoFailure>>();
  const readLocation = () => {
    const parameters = new URLSearchParams(typeof window === "undefined" ? "" : window.location.search);
    return {
      cameraId: parameters.get("camera_id") || "", sourceId: parameters.get("source_id") || "",
      returnCompositionId: parameters.get("return_composition_id") || "",
      returnElementId: parameters.get("return_element_id") || "",
      guided: parameters.get("guided") === "1",
      mapping: parameters.get("section") === "mapping",
    };
  };
  const [requestedLocation, setRequestedLocation] = useState(readLocation);
  const appliedLocation = useRef<typeof requestedLocation | null>(null);
  const panoramaSection = useRef<HTMLDivElement>(null);
  const [scrollToPanorama, setScrollToPanorama] = useState(false);
  const [activeCameraId, setActiveCameraId] = useState<string>(() => firstSteps?.cameraId || requestedLocation.cameraId);
  const [activeSourceByCamera, setActiveSourceByCamera] = useState<Record<string, string>>(() =>
    firstSteps?.cameraId && firstSteps.sourceId ? { [firstSteps.cameraId]: firstSteps.sourceId }
    : requestedLocation.cameraId && requestedLocation.sourceId ? { [requestedLocation.cameraId]: requestedLocation.sourceId }
    : {});
  const [query, setQuery] = useState("");
  const [healthFailed, setHealthFailed] = useState(false);
  const [sourceHealth, setSourceHealth] = useState<CameraSourceHealthResponse | null>(null);
  const [savedCameraIds, setSavedCameraIds] = useState<Set<string> | null>(null);
  const [cameraContexts, setCameraContexts] = useState<CameraContextsResponse | null>(null);
  const [cameraContextsLoading, setCameraContextsLoading] = useState(false);
  const [cameraContextsError, setCameraContextsError] = useState<string | null>(null);
  const [cameraPipelines, setCameraPipelines] = useState<CameraPipelinesResponse | null>(null);
  const [cameraPipelinesLoading, setCameraPipelinesLoading] = useState(false);
  const [cameraPipelinesError, setCameraPipelinesError] = useState<string | null>(null);
  const [pipelinePresetOpen, setPipelinePresetOpen] = useState<CameraPipelinePreset | null>(null);
  const [mappingElementByComposition, setMappingElementByComposition] = useState<Record<string, string>>({});
  const [createdPipeline, setCreatedPipeline] = useState<string | null>(null);
  const reviewButton = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    if (!createdPipeline) return;
    reviewButton.current?.focus();
    reviewButton.current?.scrollIntoView({ block: "center" });
  }, [createdPipeline]);
  const [pipelineNotice, setPipelineNotice] = useState<string | null>(null);
  const [streamPublications, setStreamPublications] = useState<StreamPublication[]>([]);
  const [streamPublicationError, setStreamPublicationError] = useState<string | null>(null);
  const [streamPublicationBusyByKey, setStreamPublicationBusyByKey] = useState<Record<string, boolean>>({});
  const [processingServers, setProcessingServers] = useState<ProcessingServer[]>([]);
  const [discoveryBusy, setDiscoveryBusy] = useState(false);
  const discoveryRequest = useRef<AbortController | null>(null);
  const [discoveryResult, setDiscoveryResult] = useState<OnvifDiscoverResponse | null>(null);
  const [discoveryError, setDiscoveryError] = useState<string | null>(null);
  const discoveryIssue = discoveryResult?.discovery_issue;
  const discoveryBlocked = discoveryIssue && discoveryIssue !== "partial";
  const [inspectBusy, setInspectBusy] = useState(false);
  const inspectionRequest = useRef<AbortController | null>(null);
  const [inspectResult, setInspectResult] = useState<OnvifInspectResponse | null>(null);
  const [inspectError, setInspectError] = useState<string | null>(null);
  const [probeBusy, setProbeBusy] = useState(false);
  const [probeResult, setProbeResult] = useState<RtspProbeResponse | null>(null);
  const [probeError, setProbeError] = useState<string | null>(null);
  const [onvifResourcesCameraId, setOnvifResourcesCameraId] = useState<string | null>(null);
  const snapshotController = useRef<AbortController | null>(null);
  const [snapshotDetails, setSnapshotDetails] = useState<{ source: string; receivedAt: number; age: number | null; freshness: string } | null>(null);
  const [snapshotNow, setSnapshotNow] = useState(Date.now());
  const [snapshotOpen, setSnapshotOpen] = useState(false);
  const [snapshotUrl, setSnapshotUrl] = useState<string | null>(null);
  const [snapshotError, setSnapshotError] = useState<string | null>(null);
  const [snapshotBusy, setSnapshotBusy] = useState(false);
  const probeBusyMessage = useDelayedStatusText(
    probeBusy,
    t("ext.cameras.settings.probe_progress", {}, "Testando RTSP... pode levar alguns segundos."),
    t("ext.cameras.settings.probe_progress_waiting", {}, "Ainda testando RTSP... tentando transporte/fallback da câmera."),
    4500,
  );
  const snapshotBusyMessage = useDelayedStatusText(
    snapshotBusy,
    t(
      "ext.cameras.settings.snapshot_progress",
      {},
      "Capturando snapshot... câmeras RTSP podem levar até 10s.",
    ),
    t(
      "ext.cameras.settings.snapshot_progress_waiting",
      {},
      "Ainda aguardando frame da câmera; se falhar, teste RTSP e revise a URL.",
    ),
    8000,
  );

  useEffect(() => {
    if (!cameras.length) return;
    if (activeCameraId && cameras.some((camera) => camera.id === activeCameraId)) return;
    setActiveCameraId(cameras[0]?.id ?? "");
  }, [activeCameraId, cameras]);

  useEffect(() => {
    const onLocation = () => setRequestedLocation(readLocation());
    window.addEventListener("popstate", onLocation);
    return () => window.removeEventListener("popstate", onLocation);
  }, []);

  useEffect(() => {
    if (firstSteps || !requestedLocation.cameraId || !cameras.length || appliedLocation.current === requestedLocation) return;
    const camera = cameras.find((item) => item.id === requestedLocation.cameraId);
    if (!camera) return;
    appliedLocation.current = requestedLocation;
    setActiveCameraId(camera.id);
    if (camera.sources.some((source) => source.id === requestedLocation.sourceId)) {
      setActiveSourceByCamera((previous) => ({ ...previous, [camera.id]: requestedLocation.sourceId }));
    }
    setScrollToPanorama(true);
  }, [cameras, requestedLocation, firstSteps]);

  useEffect(() => {
    if (!scrollToPanorama || activeCameraId !== requestedLocation.cameraId) return;
    const frame = window.requestAnimationFrame(() => {
      const section = requestedLocation.mapping ? document.getElementById("camera-mapping-heading") : panoramaSection.current;
      section?.scrollIntoView({ block: "start", behavior: "auto" });
      setScrollToPanorama(false);
    });
    return () => window.cancelAnimationFrame(frame);
  }, [scrollToPanorama, activeCameraId, requestedLocation]);

  useEffect(() => {
    const controller = new AbortController();
    void fetchProcessingServers(controller.signal).then(setProcessingServers).catch(() => undefined);
    let pending = false;
    const loadHealth = () => {
      if (pending) return;
      pending = true;
      void fetchCameraSourceHealth(controller.signal).then(value => {
        if (!controller.signal.aborted) setSourceHealth(value);
      }).catch(() => {
        if (!controller.signal.aborted) setHealthFailed(true);
      }).finally(() => { pending = false; });
    };
    loadHealth();
    const timer = window.setInterval(loadHealth, 5000);
    return () => {
      controller.abort();
      window.clearInterval(timer);
    };
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    void fetchCamerasIndex(controller.signal)
      .then((index) => {
        if (controller.signal.aborted) return;
        setSavedCameraIds(new Set((index.cameras ?? []).map((camera) => String(camera.id || "").trim()).filter(Boolean)));
      })
      .catch(() => {
        if (!controller.signal.aborted) setSavedCameraIds(new Set());
      });
    return () => controller.abort();
  }, [savedSettings, saveRevision]);

  const shared = sourceHealth?.shared_ingest_available;
  const healthResolved = Boolean(sourceHealth);
  const reloadStreamPublications = useCallback((signal?: AbortSignal) => {
    if (shared === false) return;
    void fetchStreamPublications(undefined, signal)
      .then((items) => {
        setStreamPublications(items);
        setStreamPublicationError(null);
      })
      .catch((error) => {
        if (signal?.aborted) return;
        setStreamPublicationError("ext.cameras.video." + videoFailure(error));
      });
  }, [shared]);

  useEffect(() => {
    if (saving || !healthResolved) return;
    const controller = new AbortController();
    const previous = previousSaved.current;
    previousSaved.current = savedCameras;
    setPublicationFailure(undefined);
    const pending = savedSettings && shared !== false ? reconcileSavedVideos(savedSettings, saveRevision, previous, savedCameras) : Promise.resolve();
    void pending.then(() => {
      if (!controller.signal.aborted) reloadStreamPublications(controller.signal);
    }).catch(error => {
      if (controller.signal.aborted) return;
      const failure = videoFailure(error);
      setPublicationFailure(failure);
      setStreamPublicationError("ext.cameras.video." + failure);
    }).finally(() => {
      if (!controller.signal.aborted) setPreparedRevision(saveRevision);
    });
    return () => controller.abort();
  }, [reloadStreamPublications, savedSettings, saveRevision, savedCameras, saving, shared, healthResolved]);

  React.useLayoutEffect(() => () => {
    discoveryRequest.current?.abort();
    inspectionRequest.current?.abort();
  }, []);

  // Inspection merges profiles into the entire captured draft. Invalidate it
  // before a changed selection or replacement draft can accept that response.
  React.useLayoutEffect(() => {
    if (!inspectionRequest.current) return;
    inspectionRequest.current.abort();
    inspectionRequest.current = null;
    setInspectBusy(false);
  }, [activeCameraId, settings, saving]);

  useEffect(() => {
    setInspectResult(null);
    setInspectError(null);
    setProbeResult(null);
    setProbeError(null);
    setPipelineNotice(null);
    setCreatedPipeline(null);
  }, [activeCameraId]);

  useEffect(() => {
    return () => {
      if (snapshotUrl) URL.revokeObjectURL(snapshotUrl);
    };
  }, [snapshotUrl]);

  const activeCamera = cameras.find((camera) => camera.id === activeCameraId) ?? null;
  const guidedDiscovery = Boolean(firstSteps && activeCamera?.onvif?.device_id);
  const inspectionIssue = inspectResult?.warnings?.length
    ? videoFailure(new Error(inspectResult.warnings.join(" ")), "connection") : null;
  const activeSourceId =
    (activeCamera ? activeSourceByCamera[activeCamera.id] : "") ||
    activeCamera?.sources.find((source) => source.is_default)?.id ||
    activeCamera?.sources[0]?.id ||
    "";
  const activeSource = activeCamera?.sources.find((source) => source.id === activeSourceId) ?? activeCamera?.sources[0] ?? null;
  const savedCamera = savedCameras.find(camera => camera.id === activeCameraId);
  const videoSaved = Boolean(activeCamera && activeSource && savedVideoMatches(activeCamera, activeSource, savedCamera));
  const invalidAddress = activeSource?.origin.type === "rtsp" && !videoAddressValid(activeSource.origin.rtsp_url);
  const singleGuidedCamera = firstSteps && cameras.length === 1;
  useEffect(() => {
    if (!activeCamera || !activeSource) return;
    // A draft toggle can change the default source. Keep the operator's selected
    // source and its running job in view until they deliberately select another.
    setActiveSourceByCamera((previous) => {
      if (activeCamera.sources.some((source) => source.id === previous[activeCamera.id])) return previous;
      return { ...previous, [activeCamera.id]: activeSource.id };
    });
  }, [activeCamera?.id, activeSource?.id]);
  const activeHealth = activeCamera && activeSource ? sourceHealthFor(sourceHealth, activeCamera.id, activeSource.id) : null;
  const activeCameraPersisted = Boolean(activeCamera && savedCameraIds?.has(activeCamera.id));
  const mappedCompositions = useMemo(
    () =>
      (cameraContexts?.compositions ?? []).filter((composition) =>
        (composition.camera_elements ?? []).some((element) => Boolean(element.has_mapping)),
      ),
    [cameraContexts],
  );
  const hasMappedComposition = mappedCompositions.length > 0;
  const { payload: presetModelStatusPayload, error: presetModelStatusError, loading: presetModelStatusLoading, refresh: refreshPresetModels } =
    useDetectionModelStatus(activeCameraPersisted ? "local" : null);
  const presetDetectionModels = useMemo(() => readDetectionModelCatalog(presetModelStatusPayload), [presetModelStatusPayload]);
  const presetDefaultDetectionModel =
    findDetectionModel(presetDetectionModels, DEFAULT_DETECTION_MODEL_ID) ?? presetDetectionModels[0] ?? null;
  const presetDefaultModelReady = isDetectionModelReady(presetDefaultDetectionModel);
  const presetDefaultModelPreparing = isActiveDetectionModelInstall(presetDefaultDetectionModel);
  const presetDefaultModelStatusHasPayload = Boolean(presetModelStatusPayload);
  const presetDefaultModelChecking =
    activeCameraPersisted && !presetDefaultModelStatusHasPayload && !presetModelStatusError;
  const presetDefaultModelStatusUnavailable = Boolean(
    presetModelStatusError && !presetDefaultModelStatusHasPayload && !presetDefaultModelReady,
  );
  const showPresetDefaultModelNotice =
    presetDefaultModelChecking ||
    presetDefaultModelStatusUnavailable ||
    presetDefaultModelPreparing ||
    (!presetDefaultModelReady && Boolean(presetDefaultDetectionModel));

  useEffect(() => {
    if (!activeCamera || !activeCameraPersisted) {
      setCameraContexts(null);
      setCameraContextsLoading(false);
      setCameraContextsError(null);
      setCameraPipelines(null);
      setCameraPipelinesLoading(false);
      setCameraPipelinesError(null);
      return undefined;
    }

    const controller = new AbortController();
    setCameraContextsLoading(true);
    setCameraContextsError(null);
    void fetchCameraContexts(activeCamera.id, controller.signal)
      .then((contexts) => {
        if (!controller.signal.aborted) setCameraContexts(contexts);
      })
      .catch(() => {
        if (controller.signal.aborted) return;
        setCameraContexts(null);
        setCameraContextsError("ext.cameras.video.mappingUnavailable");
      })
      .finally(() => {
        if (!controller.signal.aborted) setCameraContextsLoading(false);
      });

    setCameraPipelinesLoading(true);
    setCameraPipelines(null);
    setCameraPipelinesError(null);
    let timer: number | undefined;
    let loading = false;
    const loadPipelines = async () => {
      if (loading || controller.signal.aborted) return;
      window.clearTimeout(timer);
      if (document.visibilityState === "hidden") {
        timer = window.setTimeout(loadPipelines, 5000);
        return;
      }
      loading = true;
      try {
        const pipelines = await fetchCameraPipelines(activeCamera.id, controller.signal);
        if (!controller.signal.aborted) {
          setCameraPipelines(pipelines);
          setCameraPipelinesError(null);
        }
      } catch (error) {
        if (!controller.signal.aborted) {
          // Keep the navigation target and focus, but discard old runtime claims.
          setCameraPipelines(previous => previous ? {
            ...previous,
            pipelines: previous.pipelines.map(pipeline => ({ ...pipeline, activation_blocked: null, execution: null })),
          } : null);
          setCameraPipelinesError("ext.cameras.pipelines.read_unavailable");
        }
      } finally {
        loading = false;
        if (!controller.signal.aborted) {
          setCameraPipelinesLoading(false);
          timer = window.setTimeout(loadPipelines, 5000);
        }
      }
    };
    const onVisibility = () => { if (document.visibilityState === "visible") void loadPipelines(); };
    document.addEventListener("visibilitychange", onVisibility);
    void loadPipelines();

    return () => {
      controller.abort();
      window.clearTimeout(timer);
      document.removeEventListener("visibilitychange", onVisibility);
    };
  }, [activeCamera?.id, activeCameraPersisted]);

  const publicationBySourceKey = useMemo(() => {
    const byKey = new Map<string, StreamPublication>();
    for (const publication of streamPublications) {
      if (publication.owner_kind !== "camera_source") continue;
      const cameraId = String(publication.camera_id || "").trim();
      const sourceId = String(publication.camera_source_id || "").trim();
      if (!cameraId || !sourceId) continue;
      byKey.set(`${cameraId}:${sourceId}`, publication);
    }
    return byKey;
  }, [streamPublications]);

  function sourcePublication(cameraId: string, sourceId: string): StreamPublication | null {
    return publicationBySourceKey.get(`${cameraId}:${sourceId}`) ?? null;
  }

  function sourcePublicationEnabled(cameraId: string, source: CameraSourceConfig): boolean {
    if (!source.enabled || source.kind !== "video") return false;
    const publication = sourcePublication(cameraId, source.id);
    return Boolean(publication && publication.enabled !== false);
  }

  function patchPublicationState(publication: StreamPublication): void {
    setStreamPublications((previous) => {
      const key = `${publication.camera_id || ""}:${publication.camera_source_id || ""}`;
      const next = previous.filter((item) => `${item.camera_id || ""}:${item.camera_source_id || ""}` !== key);
      next.push(publication);
      return next;
    });
  }

  async function updateSourcePublication(
    cameraId: string,
    source: CameraSourceConfig,
    patch: Partial<Pick<StreamPublication, "enabled" | "label" | "role" | "host_server_id" | "quality_policy" | "transport_policy">>,
  ): Promise<void> {
    const key = `${cameraId}:${source.id}`;
    setStreamPublicationBusyByKey((previous) => ({ ...previous, [key]: true }));
    setStreamPublicationError(null);
    try {
      const publication = await updateCameraSourcePublication(cameraId, source.id, {
        label: source.name || source.id,
        role: source.role,
        ...patch,
      });
      patchPublicationState(publication);
      reloadStreamPublications();
    } catch (error) {
      const current = await fetchStreamPublications(cameraId).catch(() => []);
      const actual = current.find(item => item.camera_id === cameraId && item.camera_source_id === source.id);
      if (actual) patchPublicationState(actual);
      if (!actual || actual.enabled !== patch.enabled) setStreamPublicationError("ext.cameras.video." + videoFailure(error));
    } finally {
      setStreamPublicationBusyByKey((previous) => ({ ...previous, [key]: false }));
    }
  }

  const filteredCameras = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return cameras;
    return cameras.filter((camera) => {
      const haystack = [
        camera.id,
        camera.name,
        safeVideoAddress(camera.onvif?.xaddr ?? ""),
        ...camera.sources.map((source) => `${source.name} ${source.id} ${safeVideoAddress(source.origin.rtsp_url)}`),
      ]
        .join(" ")
        .toLowerCase();
      return haystack.includes(q);
    });
  }, [cameras, query]);

  function commit(next: CameraConfig[]): void {
    updateSettings(serializeCameras(next));
  }

  function updateCamera(cameraId: string, updater: (camera: CameraConfig) => CameraConfig): void {
    commit(cameras.map((camera) => (camera.id === cameraId ? updater(camera) : camera)));
  }

  function updateSource(cameraId: string, sourceId: string, updater: (source: CameraSourceConfig) => CameraSourceConfig): void {
    updateCamera(cameraId, (camera) => ({
      ...camera,
      sources: camera.sources.map((source) => (source.id === sourceId ? updater(source) : source)),
    }));
  }

  function addCamera(controlType: CameraControlType): void {
    discoveryRequest.current?.abort();
    discoveryRequest.current = null;
    setDiscoveryBusy(false);
    setDiscoveryError(null);
    setDiscoveryResult(null);
    const id = slugSourceId(`camera_${cameras.length + 1}_${createUniqueId().slice(0, 6)}`, `camera_${cameras.length + 1}`);
    const camera: CameraConfig = {
      id,
      name: t("ext.cameras.video.new"),
      enabled: true,
      clock_domain: `device:${id}`,
      control: {
        type: controlType,
      },
      onvif: controlType === "onvif" ? { xaddr: "", username: "", password: "" } : null,
      sources: controlType === "none" ? [createDefaultCameraSource(0, { ingest: newSourceIngest(shared), name: sourceRoleLabel("main", t) })] : [],
      metadata: {},
    };
    commit([...cameras, camera]);
    setActiveCameraId(id);
  }

  function addDiscoveredCamera(device: OnvifDiscoveredDeviceInfo): void {
    const xaddr = suggestedCameraXaddr(device);
    const name = suggestedCameraName(device, t);
    const baseId = slugSourceId(
      `${name}_${device.device_id || device.source_ip || createUniqueId()}`,
      `camera_${cameras.length + 1}`,
    );
    let id = baseId;
    if (cameras.some((camera) => camera.id === id)) {
      id = slugSourceId(`${baseId}_${createUniqueId().slice(0, 6)}`, `${baseId}_${cameras.length + 1}`);
    }
    const camera: CameraConfig = {
      id,
      name,
      enabled: true,
      clock_domain: `device:${id}`,
      control: {
        type: "onvif",
      },
      onvif: {
        device_id: String(device.device_id || "").trim(),
        xaddr,
        username: "",
        password: "",
        hardware: String(device.hardware || "").trim(),
      },
      sources: [],
      metadata: {
        discovery_source_ip: String(device.source_ip || "").trim(),
      },
    };
    commit([...cameras, camera]);
    setActiveCameraId(id);
    setDiscoveryResult((previous) => {
      if (!previous) return previous;
      return {
        ...previous,
        only_known: previous.devices.length === 1,
        devices: previous.devices.filter((item) => item !== device),
      };
    });
  }

  async function scanOnvifDevices(): Promise<void> {
    discoveryRequest.current?.abort();
    const request = new AbortController();
    discoveryRequest.current = request;
    setDiscoveryBusy(true);
    setDiscoveryError(null);
    setDiscoveryResult(null);
    try {
      const result = await discoverOnvifDevices(
        { timeout_ms: 6400, max_rounds: 4, force: true, exclude_known: true }, request.signal,
      );
      if (!request.signal.aborted) setDiscoveryResult(result);
    } catch (error) {
      if (request.signal.aborted) return;
      const status = error instanceof Error && "status" in error ? error.status : undefined;
      setDiscoveryError(status === 401 || status === 403
        ? "ext.cameras.settings.suggestions.account_denied"
        : "ext.cameras.settings.suggestions.request_failed");
    } finally {
      if (!request.signal.aborted) {
        discoveryRequest.current = null;
        setDiscoveryBusy(false);
      }
    }
  }

  function addRtspSource(camera: CameraConfig): void {
    const next = createDefaultCameraSource(camera.sources.length, {
      ingest: newSourceIngest(shared),
      id: `rtsp_${camera.sources.length + 1}`,
      name: "RTSP",
      role: "custom",
      is_default: camera.sources.length === 0,
    });
    updateCamera(camera.id, (current) => ({ ...current, sources: [...current.sources, next] }));
    setActiveSourceByCamera((prev) => ({ ...prev, [camera.id]: next.id }));
  }

  function removeSource(cameraId: string, sourceId: string): void {
    updateCamera(cameraId, (camera) => {
      const nextSources = camera.sources.filter((source) => source.id !== sourceId);
      return {
        ...camera,
        sources: nextSources.map((source, index) => ({
          ...source,
          is_default: nextSources.some((item) => item.is_default) ? source.is_default : index === 0,
        })),
      };
    });
  }

  function makeDefaultSource(cameraId: string, sourceId: string): void {
    updateCamera(cameraId, (camera) => ({
      ...camera,
      sources: camera.sources.map((source) => ({ ...source, is_default: source.id === sourceId })),
    }));
  }

  function applyIngestSelection(cameraId: string, sourceId: string, value: string): void {
    updateSource(cameraId, sourceId, (source) => {
      if (value === "runtime_local") return { ...source, ingest: { mode: "runtime_local", host_server_id: "local" } };
      if (value === "direct") return { ...source, ingest: { mode: "direct", host_server_id: "local" } };
      const hostServerId = value.startsWith("centralized:") ? value.slice("centralized:".length) : "local";
      return {
        ...source,
        ingest: { mode: "centralized", host_server_id: normalizeServerId(hostServerId) },
      };
    });
  }

  async function discoverSources(camera: CameraConfig): Promise<void> {
    const xaddr = camera.onvif?.xaddr?.trim() ?? "";
    if (!xaddr) {
      setInspectError("ext.cameras.video.accessPoint");
      return;
    }
    inspectionRequest.current?.abort();
    const request = new AbortController();
    inspectionRequest.current = request;
    setInspectBusy(true);
    setInspectResult(null);
    setInspectError(null);
    try {
      const result = await inspectOnvif({
        xaddr,
        username: camera.onvif?.username ?? "",
        password: camera.onvif?.password ?? "",
        timeout_ms: 5000,
      }, request.signal);
      if (request.signal.aborted) return;
      setInspectResult(result);
      updateCamera(camera.id, (current) => ({
        ...current,
        onvif: {
          ...(current.onvif ?? { xaddr }),
          xaddr: result.xaddr || xaddr,
          username: current.onvif?.username ?? "",
          password: current.onvif?.password ?? "",
          media_xaddr: result.media_xaddr ?? current.onvif?.media_xaddr,
          ptz_xaddr: result.ptz_xaddr ?? current.onvif?.ptz_xaddr,
        },
        sources: mergeOnvifSources(current.sources, result.profiles ?? [], t, shared),
      }));
    } catch (error) {
      if (!request.signal.aborted) setInspectError("ext.cameras.video." + videoFailure(error, "connection"));
    } finally {
      if (!request.signal.aborted) {
        inspectionRequest.current = null;
        setInspectBusy(false);
      }
    }
  }

  async function runProbe(camera: CameraConfig, source: CameraSourceConfig): Promise<void> {
    setProbeBusy(true);
    setProbeError(null);
    setProbeResult(null);
    try {
      const cameraPersisted = videoSaved || (!savedSettings && savedCameraIds?.has(camera.id) === true);
      if (!cameraPersisted) {
        const request = sourceRtspRequest(source);
        if (!request) {
          setProbeError("ext.cameras.video.invalid");
          return;
        }
        const result = await probeRtsp({ ...request, timeout_ms: 5000 });
        setProbeResult(result);
        return;
      }
      const result = await probeCameraRtsp(camera.id, { source_id: source.id, timeout_ms: 5000 });
      setProbeResult(result);
    } catch (error) {
      setProbeError("ext.cameras.video." + videoFailure(error, "connection"));
    } finally {
      setProbeBusy(false);
    }
  }

  function closeSnapshot(): void {
    snapshotController.current?.abort();
    setSnapshotOpen(false);
    setSnapshotBusy(false);
    setSnapshotUrl(null);
    setSnapshotDetails(null);
  }

  useEffect(() => () => snapshotController.current?.abort(), []);
  useEffect(() => {
    if (!snapshotOpen) return;
    const timer = window.setInterval(() => setSnapshotNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [snapshotOpen]);

  async function openSnapshot(camera: CameraConfig, source: CameraSourceConfig): Promise<void> {
    snapshotController.current?.abort();
    const controller = new AbortController();
    snapshotController.current = controller;
    setSnapshotOpen(true);
    setSnapshotBusy(true);
    setSnapshotError(null);
    setSnapshotDetails(null);
    setSnapshotUrl(null);
    try {
      const cameraPersisted = videoSaved || (!savedSettings && savedCameraIds?.has(camera.id) === true);
      let blob: Blob;
      let headers = new Headers();
      if (cameraPersisted) {
        const result = await fetchCameraSnapshotDetails(camera.id, source.id, controller.signal, true, "decoder");
        blob = result.blob;
        headers = result.headers;
      } else {
        const request = sourceRtspRequest(source);
        if (!request) {
          setSnapshotError("ext.cameras.video.invalid");
          return;
        }
        blob = await fetchRtspSnapshot(request, controller.signal);
      }
      if (controller.signal.aborted) return;
      const rawAge = headers.get("X-Toposync-Snapshot-Frame-Age-Seconds");
      const age = rawAge === null ? null : Number(rawAge);
      const receivedAt = Date.now();
      setSnapshotNow(receivedAt);
      setSnapshotDetails({
        source: `${camera.name || camera.id} / ${source.name || source.id}`,
        receivedAt,
        age: age !== null && Number.isFinite(age) && age >= 0 ? age : null,
        freshness: headers.get("X-Toposync-Snapshot-Freshness") || "unverified",
      });
      setSnapshotUrl(URL.createObjectURL(blob));
    } catch (error) {
      if (!controller.signal.aborted) setSnapshotError("ext.cameras.video." + videoFailure(error, "connection"));
    } finally {
      if (!controller.signal.aborted) setSnapshotBusy(false);
    }
  }

  async function reloadActiveCameraPipelines(): Promise<void> {
    if (!activeCamera) return;
    setCameraPipelinesLoading(true);
    setCameraPipelinesError(null);
    try {
      setCameraPipelines(await fetchCameraPipelines(activeCamera.id));
    } catch {
      setCameraPipelinesError("ext.cameras.pipelines.read_unavailable");
    } finally {
      setCameraPipelinesLoading(false);
    }
  }

  function openPipelineEditor(pipelineName: string): void {
    const name = String(pipelineName || "").trim();
    if (!name) return;
    navigateInApp(`/settings/pipelines/${encodeURIComponent(name)}`);
  }

  function handlePipelineCreated(pipelineName: string): void {
    setCreatedPipeline(pipelineName);
    setPipelineNotice("ext.cameras.pipelines.created");
    void reloadActiveCameraPipelines();
  }

  if (requestedLocation.guided && requestedLocation.returnCompositionId && requestedLocation.returnElementId
    && activeCamera && activeSource && requestedLocation.cameraId === activeCamera.id && requestedLocation.sourceId === activeSource.id) {
    return <div className="settingsPanel cameraSettingsPanel">
      <div ref={panoramaSection}>
        <CameraSourcePanoramaSection ui={ui} i18n={i18n} cameraId={activeCamera.id} sourceId={activeSource.id}
          cameraName={activeCamera.name || activeCamera.id} sourceName={activeSource.name || activeSource.id}
          enabled={activeCameraPersisted && activeSource.enabled && activeSource.kind === "video" && !dirty && !saving}
          persisted={activeCameraPersisted}
          onContinueMapping={() => openCompositionEditor(requestedLocation.returnCompositionId,
            requestedLocation.returnElementId, "panorama-mapping")} />
      </div>
    </div>;
  }

  return (
    <div className="settingsPanel cameraSettingsPanel">
      {requestedLocation.returnCompositionId && !requestedLocation.guided ? <div className="rowWrap" style={{ marginBottom: "var(--space-4)" }}>
        <button className="chipButton" type="button" onClick={() => openCompositionEditor(requestedLocation.returnCompositionId, requestedLocation.returnElementId)}>
          {t("ext.cameras.panorama.return_composition")}
        </button>
      </div> : null}
      <details className="card" open={!firstSteps || !activeCamera}>
        <summary hidden={!firstSteps || !activeCamera} style={{ cursor: "pointer", padding: "var(--space-3)" }}>
          {t("ext.cameras.video.anotherCamera")}
        </summary>
        <div className="cardBody">
          <div className="settingsDescription">{t("ext.cameras.video.intro")}</div>
          {!sourceHealth && <p role="status">{t(healthFailed ? "ext.cameras.video.retryHealth" : "ext.cameras.video.inspect")}</p>}
          <div className="rowWrap">
            <button className={activeCamera ? "chipButton" : "primaryButton"} type="button" style={{ display: "inline-grid" }}
              disabled={discoveryBusy || saving} onClick={() => void scanOnvifDevices()}>
              <span style={{ gridArea: "1 / 1", visibility: discoveryBusy ? "hidden" : "visible" }}>{t("ext.cameras.video.scan")}</span>
              {discoveryBusy && <span style={{ gridArea: "1 / 1" }}>{t("ext.cameras.settings.suggestions.scanning", {}, "Procurando...")}</span>}
            </button>
            <button className="chipButton" type="button" disabled={saving || !sourceHealth} onClick={() => addCamera("none")}>
              {t("ext.cameras.video.manual")}
            </button>
            <button className="chipButton" type="button" disabled={saving || !sourceHealth} onClick={() => addCamera("onvif")}>
              {t("ext.cameras.video.addOnvif")}
            </button>
          </div>
          <div role="status" aria-atomic="true" className={discoveryError || discoveryBlocked ? "errorText" : "settingsStatusMuted"}>
            {discoveryBusy && t("ext.cameras.settings.suggestions.waiting")}
            {discoveryError && t(discoveryError)}
            {discoveryIssue && <div>{t(`ext.cameras.settings.suggestions.${discoveryIssue}`)}</div>}
            {discoveryResult && !discoveryBlocked && discoverySummary(discoveryResult, t)}
          </div>
          {(discoveryIssue !== "no_targets" && discoveryResult?.warnings?.length) || discoveryResult?.targets?.length ? (
            <details>
              <summary>{t("ext.cameras.video.searchDetails")}</summary>
              {discoveryResult.warnings?.map((warning, index) => (
                <div className="settingsStatusMuted" key={index}>
                  {t(warning.includes("Home Assistant") ? "ext.cameras.video.noNetworkAddress"
                    : discoveryIssue === "no_targets" ? "ext.cameras.settings.suggestions.no_targets" : "ext.cameras.settings.suggestions.partial")}
                </div>
              ))}
              {discoveryResult.targets?.length ? <div className="settingsStatusMuted">
                {t("ext.cameras.settings.suggestions.targets")} · {discoveryResult.targets.join(", ")}
              </div> : null}
            </details>
          ) : null}
          {discoveryResult?.devices.length ? (
            <div className="settingsList">
              {discoveryResult.devices.length > 1 && <div className="settingsDescription">{t("ext.cameras.video.identify")}</div>}
              {discoveryResult.devices.map((device) => {
                const xaddr = suggestedCameraXaddr(device);
                const label = suggestedCameraName(device, t);
                const model = device.hardware?.trim();
                const key = String(device.device_id || xaddr || device.source_ip || label);
                return (
                  <button
                    key={key}
                    className="settingsListItem"
                    type="button"
                    disabled={!xaddr || saving}
                    onClick={() => addDiscoveredCamera(device)}
                  >
                    <span className="settingsListTitle">
                      {label}{model && model !== label ? ` · ${model}` : ""} · {t("ext.cameras.settings.suggestions.add", {}, "Adicionar")}
                    </span>
                    <span className="settingsListMeta">
                      {safeVideoAddress(xaddr) || device.source_ip || (xaddr ? device.device_id : t("ext.cameras.video.noAddress"))}
                    </span>
                  </button>
                );
              })}
            </div>
          ) : null}
        </div>
      </details>

      {cameras.length > 0 ? <div className="settingsTwoColumn" style={singleGuidedCamera ? { gridTemplateColumns: "minmax(0, 1fr)" } : undefined}>
        {!singleGuidedCamera ? <aside className="settingsSidebar">
          <input
            className="input"
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            aria-label={t("ext.cameras.video.filter")}
            placeholder={t("ext.cameras.video.filter")}
          />
          <div className="settingsList">
            {!filteredCameras.length ? <div role="status">{t("ext.cameras.video.noMatches")}</div> : null}
            {filteredCameras.map((camera) => {
              const selected = camera.id === activeCameraId;
              const defaultSource = camera.sources.find((source) => source.is_default) ?? camera.sources[0];
              return (
                <button
                  key={camera.id}
                  className={`settingsListItem${selected ? " isActive" : ""}`}
                  type="button"
                  aria-pressed={selected} onClick={() => setActiveCameraId(camera.id)}
                >
                  <span className="settingsListTitle">{camera.name || camera.id}</span>
                  <span className="settingsListMeta">
                    {camera.control.type === "onvif" ? "ONVIF" : t("ext.cameras.settings.control.none", {}, "Manual")} ·{" "}
                    {camera.sources.length} {t(camera.sources.length === 1 ? "ext.cameras.settings.sources.single" : "ext.cameras.settings.sources.short")}
                    {defaultSource ? ` · ${defaultSource.name}` : ""}
                  </span>
                </button>
              );
            })}
          </div>
        </aside> : null}

        <main className="settingsMain">
          {!activeCamera ? (
            <div className="emptyState">{t("ext.cameras.settings.empty", {}, "Adicione uma câmera para começar.")}</div>
          ) : (
            <>
              <div className="card" data-testid="camera-device-settings">
                <fieldset className="cardBody" style={{ border: 0, margin: 0 }} disabled={saving || inspectBusy}
                  aria-labelledby="camera-settings-title" aria-busy={saving || inspectBusy}>
                  <h2 className="modalSectionTitle" id="camera-settings-title">{t("ext.cameras.settings.device", {}, "Câmera")}</h2>
                  <label className="formChoice">
                    <input type="checkbox" checked={activeCamera.metadata?.exclude_automatic !== true}
                      onChange={event => updateCamera(activeCamera.id, camera => ({
                        ...camera, metadata: { ...camera.metadata, exclude_automatic: !event.target.checked },
                      }))} />
                    {t("ext.cameras.automatic.include")}
                  </label>
                  <p className="settingsDescription">{t("ext.cameras.automatic.include_hint")}</p>
                  {!firstSteps ? <><button className="chipButton" type="button" disabled={!activeCameraPersisted}
                    title={!activeCameraPersisted ? t("ext.cameras.automatic.save_first") : undefined}
                    onClick={() => navigateInApp(`/settings?${new URLSearchParams({ panel: "__automatic__", automatic_target: `camera:${activeCamera.id}` })}`)}>
                    {t("ext.cameras.automatic.add")}
                  </button>
                  <p className="settingsDescription">{t("ext.cameras.automatic.scope")}</p></> : null}
                  <div className="rowWrap">
                    <div className="field" style={{ flex: 2, minWidth: 180 }}>
                      <label className="label" htmlFor="camera-name">{t("ext.cameras.settings.camera_name", {}, "Nome da câmera")}</label>
                      <input
                        className="input"
                        id="camera-name"
                        value={activeCamera.name}
                        onChange={(event) => updateCamera(activeCamera.id, (camera) => ({ ...camera, name: event.target.value }))}
                      />
                    </div>
                    {!guidedDiscovery && <div className="field" style={{ flex: 1, minWidth: 180 }}>
                      <label className="label" htmlFor="camera-control">{t("ext.cameras.settings.control_protocol", {}, "Controle / descoberta")}</label>
                      <select
                        className="input"
                        id="camera-control"
                        value={activeCamera.control.type}
                        onChange={(event) => {
                          const type = event.target.value === "onvif" ? "onvif" : "none";
                          updateCamera(activeCamera.id, (camera) => ({
                            ...camera,
                            control: {
                              ...camera.control,
                              type,
                            },
                            onvif: type === "onvif" ? camera.onvif ?? { xaddr: "", username: "", password: "" } : null,
                          }));
                        }}
                      >
                        <option value="onvif">ONVIF</option>
                        <option value="none">{t("ext.cameras.settings.control.none", {}, "Manual / sem ONVIF")}</option>
                      </select>
                    </div>}
                    {!firstSteps && <button
                      className="dangerButton"
                      type="button"
                      onClick={() => commit(cameras.filter((camera) => camera.id !== activeCamera.id))}
                    >
                      {t("core.actions.delete", {}, "Excluir")}
                    </button>}
                  </div>

                  {activeCamera.control.type === "onvif" ? (
                    <div className="sectionDivider">
                      <div id="camera-account-help" className="settingsDescription">{t("ext.cameras.video.inspectHelp")}</div>
                      <div className="rowWrap">
                        <div className="field" style={{ flex: 2, minWidth: 240 }}>
                          <label className="label" htmlFor="camera-onvif-address">{guidedDiscovery ? t("ext.cameras.video.cameraAddress") : t("ext.cameras.settings.onvif_xaddr", {}, "Endereço ONVIF")}</label>
                          <input
                            className="input"
                            id="camera-onvif-address"
                            aria-invalid={inspectError === "ext.cameras.video.accessPoint"}
                            aria-describedby={inspectError ? "camera-inspection-error" : undefined}
                            type={/[@?#]/.test(activeCamera.onvif?.xaddr || "") ? "password" : "text"}
                            autoComplete="off"
                            value={activeCamera.onvif?.xaddr ?? ""}
                            onChange={(event) =>
                              updateCamera(activeCamera.id, (camera) => ({
                                ...camera,
                                onvif: { ...(camera.onvif ?? { xaddr: "" }), xaddr: event.target.value },
                                control: {
                                  ...camera.control,
                                },
                              }))
                            }
                          />
                        </div>
                        <div className="field" style={{ flex: 1, minWidth: 180 }}>
                          <label className="label" htmlFor="camera-onvif-username">{guidedDiscovery ? t("ext.cameras.video.cameraUser") : t("ext.cameras.settings.onvif_username", {}, "Usuário ONVIF")}</label>
                          <input
                            className="input"
                            id="camera-onvif-username"
                            aria-describedby="camera-account-help"
                            value={activeCamera.onvif?.username ?? ""}
                            onChange={(event) =>
                              updateCamera(activeCamera.id, (camera) => ({
                                ...camera,
                                onvif: { ...(camera.onvif ?? { xaddr: "" }), username: event.target.value },
                              }))
                            }
                          />
                        </div>
                        <div className="field" style={{ flex: 1, minWidth: 180 }}>
                          <label className="label" htmlFor="camera-onvif-password">{guidedDiscovery ? t("ext.cameras.video.cameraPassword") : t("ext.cameras.settings.onvif_password", {}, "Senha ONVIF")}</label>
                          <input
                            className="input"
                            id="camera-onvif-password"
                            aria-describedby="camera-account-help"
                            type="password"
                            autoComplete="new-password"
                            value={activeCamera.onvif?.password ?? ""}
                            onChange={(event) =>
                              updateCamera(activeCamera.id, (camera) => ({
                                ...camera,
                                onvif: { ...(camera.onvif ?? { xaddr: "" }), password: event.target.value },
                              }))
                            }
                          />
                        </div>
                        <button className={activeSource ? "chipButton" : "primaryButton"} type="button" disabled={inspectBusy || saving || !sourceHealth} onClick={() => void discoverSources(activeCamera)}>
                          {inspectBusy
                            ? t("ext.cameras.settings.onvif_discovering", {}, "Descobrindo...")
                            : t("ext.cameras.settings.onvif_discover", {}, "Buscar vídeos da câmera")}
                        </button>
                      </div>
                      {inspectError ? <div id="camera-inspection-error" className="errorText" role="alert">{t(inspectError)}</div> : null}
                      {inspectResult && (!inspectResult.profiles?.length || inspectionIssue) ? <div role="status">
                        {t(inspectionIssue && inspectionIssue !== "connection" ? "ext.cameras.video." + inspectionIssue
                          : inspectResult.profiles?.length ? "ext.cameras.video.profileWarning" : "ext.cameras.video.noProfiles")}
                      </div> : null}
                      <div className="field cameraAutomationConfirmation">
                        <label className="cameraAutomationLabel">
                          <input
                            type="checkbox"
                            aria-describedby={`camera-automation-help-${activeCamera.id}`}
                            checked={activeCamera.control.automation_exclusive_control_confirmed === true}
                            onChange={(event) => updateCamera(activeCamera.id, (camera) => ({
                              ...camera,
                              control: {
                                ...camera.control,
                                automation_exclusive_control_confirmed: event.target.checked,
                              },
                            }))}
                          />
                          {t("ext.cameras.settings.automation_exclusive_control", {}, "Rastreamento e movimentos automáticos da câmera estão desativados")}
                        </label>
                        <div className="settingsDescription" id={`camera-automation-help-${activeCamera.id}`}>
                          {t(
                            "ext.cameras.settings.automation_exclusive_control_help",
                            {},
                            "Confirme que o rastreamento nativo, o movimento para o ponto de monitoramento e o retorno automático estão desativados na câmera antes de permitir que o Toposync a movimente.",
                          )}
                        </div>
                        {activeCamera.control.automation_exclusive_control_confirmed === true ? null : (
                          <div className="settingsStatusMuted">
                            {t(
                              "ext.cameras.settings.automation_exclusive_control_warning",
                              {},
                              "Mantenha desmarcado enquanto a câmera puder se mover sozinha.",
                            )}
                          </div>
                        )}
                      </div>
                    </div>
                  ) : null}
                  {firstSteps && activeCamera.sources.filter(item => item.kind === "video").length > 1 ? (
                    <div className="field">
                      <label className="label" htmlFor="camera-video-selection">{t("ext.cameras.video.selection")}</label>
                      <span className="settingsDescription" id="camera-selection-help">{t("ext.cameras.video.selectionHelp")}</span>
                      <select className="input" id="camera-video-selection" aria-describedby="camera-selection-help" value={activeSource?.id || ""}
                        onChange={event => {
                          const id = event.target.value;
                          setActiveSourceByCamera(previous => ({ ...previous, [activeCamera.id]: id }));
                        }}>
                        {activeCamera.sources.filter(item => item.kind === "video").map(item => (
                          <option key={item.id} value={item.id}>
                            {item.name || item.id}{item.is_default ? " · " + t("ext.cameras.video.main") : ""}
                          </option>
                        ))}
                      </select>
                    </div>
                  ) : null}
                  {activeSource?.origin.type === "rtsp" ? (
                    <div className="sectionDivider">
                      <div className="field" style={{ flex: 1, minWidth: 200 }}>
                        <label htmlFor="camera-video-address" className="label">{t("ext.cameras.video.address")}</label>
                        <input
                          className="input"
                          id="camera-video-address"
                          aria-describedby="camera-video-address-help"
                          type={/[@?#]/.test(activeSource.origin.rtsp_url) ? "password" : "text"}
                          autoComplete="off"
                          placeholder="rtsp://…"
                          aria-invalid={invalidAddress && !!activeSource.origin.rtsp_url}
                          value={activeSource.origin.rtsp_url}
                          onChange={(event) =>
                            updateSource(activeCamera.id, activeSource.id, (source) => ({
                              ...source,
                              origin: { ...source.origin, rtsp_url: event.target.value },
                            }))
                          }
                        />
                      </div>
                      <div id="camera-video-address-help" role="status" className={invalidAddress && activeSource.origin.rtsp_url ? "errorText" : "settingsDescription"}>
                        {t(invalidAddress && activeSource.origin.rtsp_url ? "ext.cameras.video.invalid" : "ext.cameras.video.hint")}
                      </div>
                      <div className="rowWrap">
                        <div className="field" style={{ flex: 1, minWidth: 180 }}>
                          <label className="label" htmlFor="camera-video-username">{t("ext.cameras.settings.stream_username", {}, "Usuário do stream")}</label>
                          <input
                            className="input"
                            id="camera-video-username"
                            value={activeSource.origin.stream_username ?? ""}
                            onChange={(event) =>
                              updateSource(activeCamera.id, activeSource.id, (source) => ({
                                ...source,
                                origin: { ...source.origin, stream_username: event.target.value },
                              }))
                            }
                          />
                        </div>
                        <div className="field" style={{ flex: 1, minWidth: 180 }}>
                          <label className="label" htmlFor="camera-video-password">{t("ext.cameras.settings.stream_password", {}, "Senha do stream")}</label>
                          <input
                            className="input"
                            type="password"
                            id="camera-video-password"
                            autoComplete="new-password"
                            value={activeSource.origin.stream_password ?? ""}
                            onChange={(event) =>
                              updateSource(activeCamera.id, activeSource.id, (source) => ({
                                ...source,
                                origin: { ...source.origin, stream_password: event.target.value },
                              }))
                            }
                          />
                        </div>
                      </div>
                      {firstSteps && shared === false && activeSource.ingest.mode === "direct" ?
                        <p className="settingsDescription">{t("ext.cameras.video.directRead")}</p>
                      : firstSteps && (activeSource.ingest.mode === "direct" ||
                        (activeSource.ingest.mode === "centralized" && activeSource.ingest.host_server_id === "local")) ? (
                        <label className="cameraAutomationLabel">
                          <input type="checkbox" checked={activeSource.ingest.mode === "direct"}
                            onChange={event => applyIngestSelection(activeCamera.id, activeSource.id,
                              event.target.checked ? "direct" : "centralized:local")} />
                          {t(shared === false ? "ext.cameras.video.connectDirect" : "ext.cameras.video.useDirect")}
                        </label>
                      ) : null}
                    </div>
                  ) : null}
                  {activeSource && activeSource.kind === "video" ? <>
                    {!activeCamera.enabled || !activeSource.enabled ? (
                      <div>
                        <p className="settingsDescription">{t("ext.cameras.video.sourceOff")}</p>
                        <button type="button" className="chipButton" onClick={() => {
                          if (!activeCamera.enabled) updateCamera(activeCamera.id, camera => ({ ...camera, enabled: true }));
                          else updateSource(activeCamera.id, activeSource.id, source => ({ ...source, enabled: true }));
                        }}>{t(activeCamera.enabled ? "ext.cameras.video.enableSource" : "ext.cameras.video.enableCamera")}</button>
                      </div>
                    ) : !activeSource.is_default ? (
                      <div>
                        <p className="settingsDescription">{t("ext.cameras.video.defaultHelp")}</p>
                        <button type="button" className="chipButton" onClick={() => makeDefaultSource(activeCamera.id, activeSource.id)}>
                          {t("ext.cameras.video.makeDefault", { source: activeSource.name })}
                        </button>
                      </div>
                    ) : null}
                    {shared === false && activeSource.ingest.mode !== "direct" && firstSteps ? (
                      <p role="status">{t("ext.cameras.video.sharedUnavailable")}</p>
                    ) : firstSteps && saveSettings && (dirty || !videoSaved || saving) ? (
                      <button type="button" className="primaryButton" disabled={saving || inspectBusy || invalidAddress ||
                        !activeCamera.enabled || !activeSource.enabled || !activeSource.is_default}
                        onClick={() => void saveSettings()}>
                        {t(saving ? "ext.cameras.video.saving" : "ext.cameras.video.save")}
                      </button>
                    ) : preparedRevision !== saveRevision ? (
                      <div role="status" className="settingsDescription">{t("ext.cameras.video.inspect")}</div>
                    ) : videoSaved && activeCamera.enabled && activeSource.enabled && activeSource.is_default && !invalidAddress &&
                      !streamPublicationBusyByKey[`${activeCamera.id}:${activeSource.id}`] ? (
                      <CameraVideoCheck key={`${activeCamera.id}:${activeSource.id}:${saveRevision}`}
                        ui={ui} t={t} cameraId={activeCamera.id} source={activeSource}
                        firstSteps={firstSteps} publicationFailure={publicationFailure} onPublished={reloadStreamPublications} />
                    ) : null}
                  </> : null}
                  <details className="cameraTechnicalDetails">
                    <summary>{t("ext.cameras.settings.technical.title")}</summary>
                    <dl className="settingsMetricGrid">
                      <div><dt>{t("ext.cameras.settings.technical.connection")}</dt><dd>{activeCamera.control.type === "onvif" ? "ONVIF" : t("ext.cameras.settings.control.none")}</dd></div>
                      <div><dt>{t("ext.cameras.settings.technical.identifier")}</dt><dd>{activeCamera.onvif?.device_id || t("ext.cameras.settings.technical.unknown")}</dd></div>
                      <div><dt>{t("ext.cameras.settings.technical.hardware")}</dt><dd>{activeCamera.onvif?.hardware || t("ext.cameras.settings.technical.unknown")}</dd></div>
                    </dl>
                    <label className="field">
                      {t("ext.cameras.settings.technical.clock_domain")}
                      <input
                        key={`${activeCamera.id}:${activeCamera.clock_domain}`}
                        defaultValue={activeCamera.clock_domain}
                        aria-describedby={`camera-clock-help-${activeCamera.id}`}
                        onBlur={(event) => updateCamera(activeCamera.id, (camera) => ({ ...camera, clock_domain: event.target.value.trim() || `device:${camera.id}` }))}
                      />
                    </label>
                    <div className="settingsDescription" id={`camera-clock-help-${activeCamera.id}`}>
                      {t("ext.cameras.settings.technical.clock_domain_help")}
                    </div>
                    <button className="chipButton" type="button" onClick={() => setOnvifResourcesCameraId(activeCamera.id)}>{t("ext.cameras.onvif.title")}</button>
                  </details>
                </fieldset>
              </div>

              <details style={{ minWidth: 0 }} open={!firstSteps}>
              <summary style={{ cursor: "pointer", minHeight: 44 }}>{t("ext.cameras.video.advanced")}</summary>
              <section className="cameraSettingsSection" aria-labelledby="camera-sources-heading">
              <div className="settingsSectionHeader">
                <div>
                  <h2 id="camera-sources-heading" className="modalSectionTitle">{t("ext.cameras.settings.sources.title", {}, "Fontes da câmera")}</h2>
                  <div className="settingsDescription">
                    {t("ext.cameras.settings.sources.help", {}, "Fluxos, snapshots e diagnósticos escolhem uma destas fontes.")}
                  </div>
                </div>
                <button className="chipButton" type="button" disabled={!sourceHealth} onClick={() => addRtspSource(activeCamera)}>
                  {t("ext.cameras.video.addAnother")}
                </button>
              </div>

              {activeCamera.sources.length === 0 ? (
                <div className="card">
                  <div className="cardBody">
                    {t("ext.cameras.settings.sources.empty", {}, "Nenhuma fonte configurada. Descubra via ONVIF ou adicione uma fonte RTSP.")}
                  </div>
                </div>
              ) : (
                <div className="settingsSourceGrid">
                  <div className="settingsSourceList">
                    {activeCamera.sources.map((source) => {
                      const selected = source.id === activeSource?.id;
                      const health = sourceHealthFor(sourceHealth, activeCamera.id, source.id);
                      return (
                        <button
                          key={source.id}
                          type="button"
                          className={`card settingsSourceItem${selected ? " isActive" : ""}`}
                          aria-pressed={selected}
                          onClick={() => setActiveSourceByCamera((prev) => ({ ...prev, [activeCamera.id]: source.id }))}
                        >
                          <span className="cardBody">
                            <span className="settingsListTitle">
                              {source.name || source.id} {source.is_default ? "· " + t("ext.cameras.video.main") : ""}
                            </span>
                            <span className="settingsListMeta">{[sourceRoleLabel(source.role, t), sourceResolutionLabel(source, locale)].filter(Boolean).join(" · ")}</span>
                            <span className="settingsListMeta">{sourceOriginLabel(source, t)}</span>
                            {health?.status ? <span className="settingsListMeta">{t("ext.cameras.video.status")} · {t(`ext.cameras.settings.source_health.status.${health.status}`)}</span> : null}
                          </span>
                        </button>
                      );
                    })}
                  </div>

                  {activeSource ? (
                    <div className="cameraSourceDetails">
                    <div className="card">
                      <div className="cardBody">
                        <div className="rowWrap">
                          <div className="field" style={{ flex: 1, minWidth: 180 }}>
                            <label className="label" htmlFor="camera-source-name">{t("ext.cameras.settings.sources.name", {}, "Nome da fonte")}</label>
                            <input
                              className="input"
                              id="camera-source-name" value={activeSource.name}
                              onChange={(event) =>
                                updateSource(activeCamera.id, activeSource.id, (source) => ({ ...source, name: event.target.value }))
                              }
                            />
                          </div>
                          <div className="field" style={{ width: 180 }}>
                            <label className="label" htmlFor="camera-source-role">{t("ext.cameras.settings.sources.role", {}, "Papel")}</label>
                            <select
                              className="input"
                              id="camera-source-role" value={activeSource.role}
                              onChange={(event) => {
                                const role = event.target.value as CameraSourceConfig["role"];
                                updateSource(activeCamera.id, activeSource.id, (source) => ({
                                  ...source,
                                  role,
                                }));
                              }}
                            >
                              <option value="main">{sourceRoleLabel("main", t)}</option>
                              <option value="sub">{sourceRoleLabel("sub", t)}</option>
                              <option value="zoom">{sourceRoleLabel("zoom", t)}</option>
                              <option value="custom">{sourceRoleLabel("custom", t)}</option>
                            </select>
                          </div>
                          <details className="field" style={{ width: 160 }}>
                            <summary>{t("ext.cameras.settings.sources.optical_identity")}</summary>
                            <label className="label" htmlFor="camera-source-view">{t("ext.cameras.settings.sources.view", {}, "Visão")}</label>
                            <input
                              className="input"
                              id="camera-source-view" value={activeSource.view_id}
                              onChange={(event) =>
                                updateSource(activeCamera.id, activeSource.id, (source) => ({ ...source, view_id: event.target.value }))
                              }
                            />
                          </details>
                        </div>

                        <div className="rowWrap">
                          <label className="chipButton">
                            <input
                              type="checkbox"
                              checked={activeSource.enabled}
                              onChange={(event) => {
                                const enabled = event.target.checked;
                                updateSource(activeCamera.id, activeSource.id, (source) => ({ ...source, enabled }));
                              }}
                            />
                            {t("ext.cameras.settings.sources.enabled", {}, "Ativa")}
                          </label>
                          {activeSource.kind === "video" && shared !== false ? (
                            <label className="chipButton">
                              <input
                                type="checkbox"
                                checked={sourcePublicationEnabled(activeCamera.id, activeSource)}
                                disabled={Boolean(streamPublicationBusyByKey[`${activeCamera.id}:${activeSource.id}`]) ||
                                  !activeSource.enabled || !videoSaved || saving || preparedRevision !== saveRevision}
                                onChange={(event) => {
                                  void updateSourcePublication(activeCamera.id, activeSource, {
                                    enabled: event.target.checked,
                                    role: activeSource.role,
                                    label: activeSource.name || activeSource.id,
                                  });
                                }}
                              />
                              {t("ext.cameras.settings.sources.transmit", {}, "Transmitir esta fonte")}
                            </label>
                          ) : null}
                          <button className="chipButton" type="button" onClick={() => makeDefaultSource(activeCamera.id, activeSource.id)}>
                            {activeSource.is_default ? t("ext.cameras.settings.sources.default", {}, "Fonte padrão") : t("ext.cameras.settings.sources.make_default", {}, "Tornar padrão")}
                          </button>
                          <button className="dangerButton" type="button" onClick={() => removeSource(activeCamera.id, activeSource.id)}>
                            {t("core.actions.delete", {}, "Excluir")}
                          </button>
                        </div>
                        {shared !== false && streamPublicationError ? <div className="errorText" role="alert">{t(streamPublicationError)}</div> : null}

                        <div className="sectionDivider">
                          <div className="rowWrap">
                            <div className="field" style={{ width: 190 }}>
                              <label className="label" htmlFor="camera-source-origin">{t("ext.cameras.settings.sources.origin", {}, "Origem")}</label>
                              <select
                                className="input"
                                id="camera-source-origin" value={activeSource.origin.type}
                                onChange={(event) =>
                                  updateSource(activeCamera.id, activeSource.id, (source) => ({
                                    ...source,
                                    origin: { ...source.origin, type: event.target.value === "onvif_profile" ? "onvif_profile" : "rtsp" },
                                  }))
                                }
                              >
                                <option value="rtsp">RTSP</option>
                                <option value="onvif_profile">ONVIF</option>
                              </select>
                            </div>
                            {activeSource.origin.type !== "rtsp" && (
                              <div className="field" style={{ flex: 1, minWidth: 240 }}>
                                <label className="label">{t("ext.cameras.settings.onvif_profile", {}, "Perfil de stream")}</label>
                                <div className="settingsStatusMuted">
                                  {activeSource.origin.profile_name ||
                                    activeSource.origin.profile_token ||
                                    t("ext.cameras.settings.sources.onvif_profile_unset", {}, "Perfil ONVIF não definido.")}
                                </div>
                              </div>
                            )}
                          </div>
                          {activeSource.origin.type === "rtsp" && activeCamera.onvif?.xaddr && (
                            <RelayProfileSelector key={JSON.stringify([activeCamera.id, activeCamera.onvif.xaddr, activeSource.id])}
                              camera={activeCamera} source={activeSource} t={t}
                              onChange={(profile) => updateSource(activeCamera.id, activeSource.id, (source) => ({
                                ...source, origin: { ...source.origin, profile_token: profile?.token || null,
                                  profile_name: profile?.name || null, has_ptz: Boolean(profile?.has_ptz) },
                              }))}
                            />
                          )}
                          {activeSource.origin.type !== "rtsp" && (
                            <div className="settingsStatusMuted">
                              {activeSource.origin.rtsp_url ? (
                                <>
                                  {t("ext.cameras.settings.sources.onvif_resolved_stream_uri", {}, "Endereço de stream resolvido")}:{" "}
                                  <code>{safeVideoAddress(activeSource.origin.rtsp_url)}</code>
                                </>
                              ) : (
                                t(
                                  "ext.cameras.settings.sources.onvif_profile_hint",
                                  {},
                                  "A URL RTSP é resolvida a partir do perfil ONVIF selecionado quando o playback começa.",
                                )
                              )}
                            </div>
                          )}
                        </div>

                        <div className="sectionDivider">
                          <label className="label" htmlFor="camera-source-input">{t("ext.cameras.settings.ingest.title", {}, "Entrada da câmera")}</label>
                          <div className="settingsDescription">
                            {t("ext.cameras.settings.ingest.help", {}, "Centralizar reduz conexões simultâneas com a câmera.")}
                          </div>
                          <select id="camera-source-input" className="input" value={ingestSelectValue(activeSource)} onChange={(event) => applyIngestSelection(activeCamera.id, activeSource.id, event.target.value)}>
                            <option disabled={shared === false} value="centralized:local">{t("ext.cameras.settings.ingest.option.main", {}, "Centralizar no ambiente principal")}</option>
                            {processingServers.map((server) => {
                              const serverId = normalizeServerId(server.id);
                              if (serverId === "local") return null;
                              return (
                                <option key={serverId} value={`centralized:${serverId}`}>
                                  {t("ext.cameras.settings.ingest.option.processing", { server: serverDisplayName(serverId, processingServers, t) })}
                                </option>
                              );
                            })}
                            <option disabled={shared === false} value="runtime_local">{t("ext.cameras.settings.ingest.option.runtime_local", {}, "Centralizar onde o fluxo estiver rodando")}</option>
                            <option value="direct">{t("ext.cameras.settings.ingest.option.direct", {}, "Não centralizar pelo Toposync")}</option>
                          </select>
                          <div className="settingsMetricGrid">
                            <div><span className="label">{t("ext.cameras.settings.ingest.summary.mode", {}, "Modo")}</span><div>{ingestModeLabel(activeSource.ingest.mode, t)}</div></div>
                            <div><span className="label">{t("ext.cameras.settings.ingest.summary.centralizer", {}, "Centralizador efetivo")}</span><div>{ingestCentralizerLabel(activeSource, processingServers, t)}</div></div>
                            <div><span className="label">{t("ext.cameras.settings.ingest.summary.path", {}, "Caminho")}</span><div>{ingestPathLabel(activeSource, t)}</div></div>
                          </div>
                          {sourceAddressForDisplay(activeSource.origin.rtsp_url || "") ? <div className="settingsStatusMuted" style={{ overflowWrap: "anywhere" }}>
                            {t("ext.cameras.settings.ingest.configured_origin")}: {sourceAddressForDisplay(activeSource.origin.rtsp_url || "")}
                          </div> : null}
                          {normalizeIngestConfig(activeSource.ingest).mode === "direct" ? (
                            <div className="settingsStatusMuted">
                              {t("ext.cameras.settings.ingest.direct_hint", {}, "Esta câmera pode receber uma conexão por fluxo consumidor.")}
                            </div>
                          ) : null}
                        </div>

                        <div className="sectionDivider">
                          <div className="rowWrap">
                            <button className="chipButton" type="button" disabled={probeBusy} onClick={() => void runProbe(activeCamera, activeSource)}>
                              {probeBusy ? t("ext.cameras.settings.probe_testing", {}, "Testando RTSP") : t("ext.cameras.settings.rtsp_probe.action")}
                            </button>
                            <button className="chipButton" type="button" disabled={snapshotBusy} onClick={() => void openSnapshot(activeCamera, activeSource)}>
                              {t("ext.cameras.settings.snapshot", {}, "Snapshot")}
                            </button>
                          </div>
                          {probeBusy ? <div className="settingsStatusMuted" role="status">{probeBusyMessage}</div> : null}
                          {probeResult ? <div role="status" className="settingsStatusMuted">
                            {probeResult.status === "ok" ? t("ext.cameras.video.testSuccess", { latency: probeResult.latency_ms.toLocaleString(locale) })
                              : t("ext.cameras.video." + probeOutcome(probeResult.status))}
                          </div> : null}
                          {probeError ? <div className="errorText" role="alert">{t(probeError)}</div> : null}
                          {activeHealth ? (
                            <div className="settingsMetricGrid">
                              <div><span className="label">{t("ext.cameras.settings.source_health.ingest_mode")}</span><div>{activeHealth.ingest_mode ? ingestModeLabel(activeHealth.ingest_mode, t) : t("ext.cameras.settings.technical.unknown")}</div></div>
                              <div><span className="label">{t("ext.cameras.settings.source_health.centralizer", {}, "Centralizador")}</span><div>{serverDisplayName(activeHealth.centralizer_server_id, processingServers, t)}</div></div>
                              <div><span className="label">{t("ext.cameras.settings.source_health.current_read", {}, "Leitura atual")}</span><div>{t(activeHealth.used_ingest ? "ext.cameras.video.relay" : "ext.cameras.video.directRead")}</div></div>
                              <div><span className="label">{t("ext.cameras.video.status")}</span><div>{t(`ext.cameras.settings.source_health.status.${activeHealth.status}`)}</div></div>
                            </div>
                          ) : null}
                          {activeHealth?.ingest_blocking_errors?.length ? <div role="alert" className="errorText">{t("ext.cameras.video.inputBlocked")}</div> : null}
                        </div>
                      </div>
                    </div>
                    <div ref={panoramaSection}>
                      <CameraSourcePanoramaSection
                        ui={ui}
                        key={`${activeCamera.id}:${activeSource.id}`}
                        cameraId={activeCamera.id}
                        sourceId={activeSource.id}
                        cameraName={activeCamera.name || activeCamera.id}
                        sourceName={activeSource.name || activeSource.id}
                        enabled={activeCameraPersisted && activeSource.enabled && activeSource.kind === "video"}
                        persisted={activeCameraPersisted}
                        i18n={i18n}
                        onOpenLive={artifact => {
                          localStorage.setItem("toposync.livePanorama.reference", artifact.id);
                          localStorage.setItem("toposync.render_mode.v1", "com.toposync.cameras.live-panorama");
                          navigateInApp("/");
                        }}
                      />
                    </div>
                    </div>
                  ) : null}
                </div>
              )}
              </section>

              <section className="cameraSettingsSection" aria-labelledby="camera-mapping-heading">
              <div className="settingsSectionHeader">
                <div>
                  <h2 id="camera-mapping-heading" className="modalSectionTitle">{t("ext.cameras.mapping.title", {}, "Mapeamento")}</h2>
                  <div className="settingsDescription">
                    {t("ext.cameras.mapping.help", {}, "Composições onde esta câmera aparece e se os pontos de controle estão mapeados.")}
                  </div>
                </div>
              </div>

              {savedCameraIds === null ? (
                <div className="card">
                  <div className="cardBody">{t("core.ui.loading", {}, "Carregando...")}</div>
                </div>
              ) : !activeCameraPersisted ? (
                <div className="card">
                  <div className="cardBody">
                    {t(
                      "ext.cameras.workflow.save_first",
                      {},
                      "Salve as alterações da câmera antes de continuar com mapeamento e fluxos.",
                    )}
                  </div>
                </div>
              ) : cameraContextsLoading ? (
                <div className="card">
                  <div className="cardBody">{t("core.ui.loading", {}, "Carregando...")}</div>
                </div>
              ) : cameraContextsError ? (
                <div className="card">
                  <div className="cardBody errorText" role="alert">{t(cameraContextsError)}</div>
                </div>
              ) : (cameraContexts?.compositions ?? []).length === 0 ? (
                <div className="card">
                  <div className="cardBody">
                    <div>{t("ext.cameras.mapping.empty", {}, "Esta câmera não aparece em nenhuma composição.")}</div>
                    <div className="rowWrap">
                      <button className="chipButton" type="button" onClick={() => openSettingsPanel("__compositions__")}>
                        {t("ext.cameras.mapping.open_compositions", {}, "Abrir composições")}
                      </button>
                    </div>
                  </div>
                </div>
              ) : (
                <div className="settingsList" role="list">
                  {(cameraContexts?.compositions ?? []).map((composition) => {
                    const compositionName = composition.name || composition.id;
                    const elements = composition.camera_elements ?? [];
                    const selectedElement = elements.length === 1 ? elements[0]
                      : elements.find(element => element.id === mappingElementByComposition[composition.id]);
                    return (
                      <div className="settingsListItem cameraMappingCompositionItem" role="listitem" key={composition.id}>
                        <div className="cameraMappingCompositionText">
                          <span className="settingsListTitle">{compositionName}</span>
                          <span className="settingsListMeta">
                            {!selectedElement ? t("ext.cameras.mapping.choose_element") : t(`ext.cameras.mapping.${selectedElement.mapping?.mapping ?? "absent"}`)}
                            {selectedElement?.mapping?.source_id ? ` · ${activeCamera.sources.find(source => source.id === selectedElement.mapping?.source_id)?.name || t("ext.cameras.settings.sources.title")}` : ""}
                            {selectedElement?.mapping?.revision != null ? ` · ${t("ext.cameras.mapping.revision", { count: selectedElement.mapping.revision })}` : ""}
                            {selectedElement?.mapping?.mapping === "active" ? ` · ${t(`ext.cameras.mapping.positioning_${selectedElement.mapping.positioning}`)}` : ""}
                          </span>
                          {selectedElement?.mapping ? <span className="settingsListMeta">
                            {t(`ext.cameras.mapping.reference_${selectedElement.mapping.reference}`)}
                            {selectedElement.mapping.reason ? ` · ${t(`ext.cameras.panorama.error_${selectedElement.mapping.reason}`, {}, t("ext.cameras.panorama.review_calibration"))}` : ""}
                          </span> : null}
                        </div>
                        {elements.length > 1 ? <select
                          className="input cameraMappingElementSelect"
                          aria-label={t("ext.cameras.mapping.choose_element_aria", { name: compositionName })}
                          value={selectedElement?.id ?? ""}
                          onChange={event => setMappingElementByComposition(previous => ({ ...previous, [composition.id]: event.target.value }))}
                        >
                          <option value="">{t("ext.cameras.mapping.choose_element")}</option>
                          {elements.map(element => <option key={element.id} value={element.id}>{element.name || element.id}</option>)}
                        </select> : null}
                        <div className="cameraMappingCompositionActions">
                          <button className="chipButton" type="button"
                            aria-label={t("ext.cameras.mapping.open_composition_aria", { name: compositionName })}
                            title={t("ext.cameras.mapping.open_composition")}
                            onClick={() => openCompositionEditor(composition.id)}>
                            <i className="fa-solid fa-arrow-up-right-from-square" aria-hidden="true" />
                          </button>
                          <button className="chipButton" type="button" disabled={!selectedElement}
                            aria-label={t("ext.cameras.mapping.open_mapping_aria", { name: compositionName })}
                            title={t("ext.cameras.mapping.open_mapping")}
                            onClick={() => selectedElement && openCompositionEditor(composition.id, selectedElement.id, "panorama-mapping")}>
                            <i className="fa-solid fa-map-location-dot" aria-hidden="true" />
                          </button>
                        </div>
                      </div>
                    );
                  })}
                </div>
              )}

              </section>
              <section className="cameraSettingsSection" aria-labelledby="camera-pipelines-heading">
              <div className="settingsSectionHeader">
                <div>
                  <h2 id="camera-pipelines-heading" className="modalSectionTitle">{t("ext.cameras.pipelines.title", {}, "Fluxos")}</h2>
                  <div className="settingsDescription">
                    {t("ext.cameras.pipelines.help", {}, "Gerencie os fluxos desta câmera. Escolha uma receita para criar um novo fluxo.")}
                  </div>
                </div>
              </div>

              {savedCameraIds === null ? (
                <div className="card">
                  <div className="cardBody">{t("core.ui.loading", {}, "Carregando...")}</div>
                </div>
              ) : !activeCameraPersisted ? (
                <div className="card">
                  <div className="cardBody">
                    {t(
                      "ext.cameras.workflow.save_first",
                      {},
                      "Salve as alterações da câmera antes de continuar com mapeamento e fluxos.",
                    )}
                  </div>
                </div>
              ) : (
                <div className="card">
                  <div className="cardBody">
                    {pipelineNotice ? <div role="status" className="settingsDescription">{t(pipelineNotice)}</div> : null}
                    {createdPipeline ? <button ref={reviewButton} className="primaryButton" style={{ marginBottom: 16 }} type="button" onClick={() => openPipelineEditor(createdPipeline)}>{t("ext.cameras.recipe.review")}</button> : null}
                    {cameraPipelinesError ? <div className="errorText" role="status">{t(cameraPipelinesError)}</div> : null}
                    {cameraPipelinesLoading ? <div>{t("core.ui.loading", {}, "Carregando...")}</div> : null}

                    {!cameraPipelinesLoading && !cameraPipelinesError && (cameraPipelines?.pipelines ?? []).length === 0 ? (
                      <div className="settingsStatusMuted">{t("ext.cameras.pipelines.empty", {}, "Nenhum fluxo usa esta câmera ainda.")}</div>
                    ) : null}

                    {(cameraPipelines?.pipelines ?? []).length ? (
                      <div className="settingsList" role="list">
                        {(cameraPipelines?.pipelines ?? []).map((pipeline) => (
                          <button
                            className="settingsListItem"
                            style={{ display: "grid", gap: 6, padding: 12 }}
                            key={pipeline.name}
                            type="button"
                            onClick={() => openPipelineEditor(pipeline.name)}
                          >
                            <span className="settingsListTitle">{pipeline.display_name || pipeline.name}</span>
                            <span className="settingsListMeta">
                              {pipeline.enabled === false
                                ? t("ext.cameras.pipelines.disabled", {}, "Desativado")
                                : t("ext.cameras.pipelines.enabled", {}, "Enabled")}
                              {pipeline.enabled !== false ? ` · ${t(pipeline.activation_blocked
                                ? "ext.cameras.recipe.execution_blocked"
                                : pipeline.execution ? `ext.cameras.pipelines.execution.${pipeline.execution.state}`
                                  : "ext.cameras.recipe.execution_unknown")}` : ""}
                            </span>
                            {pipeline.enabled !== false && pipeline.execution?.last_completed_at ? (
                              <span className="settingsListMeta">
                                {t("ext.cameras.pipelines.last_processed")}{" "}
                                <time dateTime={new Date(pipeline.execution.last_completed_at * 1000).toISOString()}>{new Date(pipeline.execution.last_completed_at * 1000).toLocaleString(locale)}</time>
                              </span>
                            ) : pipeline.enabled !== false && pipeline.execution?.last_received_at ? (
                              <span className="settingsListMeta">
                                {t("ext.cameras.pipelines.last_received")}{" "}
                                <time dateTime={new Date(pipeline.execution.last_received_at * 1000).toISOString()}>{new Date(pipeline.execution.last_received_at * 1000).toLocaleString(locale)}</time>
                              </span>
                            ) : null}
                            {pipeline.enabled !== false && !pipeline.activation_blocked ? (sourceHealth?.sources ?? []).filter(source => source.pipeline_name === pipeline.name && source.camera_id === activeCamera.id).map(source => (
                              <span className="settingsDescription" key={source.source_id}>
                                {source.camera_source_name || source.camera_source_id}: {t(`ext.cameras.settings.source_health.status.${source.status}`)}
                                {source.last_frame_at_unix ? ` · ${t("ext.cameras.settings.source_health.last_frame")}: ${new Date(source.last_frame_at_unix * 1000).toLocaleString(locale)}` : ""}
                              </span>
                            )) : null}
                          </button>
                        ))}
                      </div>
                    ) : null}

                    <div className="sectionDivider">
                      <div className="modalSectionTitle">
                        {t("ext.cameras.pipelines.add_title", {}, "Criar a partir de uma receita")}
                      </div>
                      <button type="button" className="chipButton" style={{ margin: "12px 0" }} onClick={() => navigateInApp(`/settings?${new URLSearchParams({ panel: "toposync.ai.assistant", camera_id: activeCamera.id, camera_name: activeCamera.name || activeCamera.id, ...(activeSource ? { source_id: activeSource.id, source_name: activeSource.name || activeSource.id } : {}) })}`)}>{t("ext.cameras.recipe.assistant")}</button>
                      {showPresetDefaultModelNotice ? (
                        <div
                          className={`cameraPipelineModelNotice${presetDefaultModelChecking ? "" : " isAttention"}`}
                          role="status"
                        >
                          <div className="cameraPipelineModelNoticeMain">
                            <span className="cameraPipelineModelNoticeIcon" aria-hidden="true">
                              <i
                                className={`fa-solid ${
                                  presetDefaultModelChecking || presetDefaultModelPreparing
                                    ? "fa-circle-notch"
                                    : "fa-triangle-exclamation"
                                }`}
                              />
                            </span>
                            <div>
                              <div className="settingsListTitle">
                                {presetDefaultModelChecking
                                  ? t("ext.cameras.pipeline_preset.model.notice_checking", {}, "Checking model")
                                  : presetDefaultModelPreparing
                                    ? t("ext.cameras.pipeline_preset.model.notice_preparing", {}, "Preparing model")
                                    : presetDefaultModelStatusUnavailable
                                      ? t(
                                          "ext.cameras.pipeline_preset.model.notice_unavailable",
                                          {},
                                          "Model status unavailable",
                                        )
                                      : t(
                                          "ext.cameras.pipeline_preset.model.notice_required",
                                          {},
                                          "Detection model required",
                                        )}
                              </div>
                              <div className="settingsStatusMuted">
                                {presetDefaultModelChecking
                                  ? t(
                                      "ext.cameras.pipeline_preset.model.default_checking",
                                      {},
                                      "Checking the detection model used by these recipes.",
                                    )
                                  : presetDefaultModelStatusUnavailable
                                    ? t(
                                        "ext.cameras.pipeline_preset.model.status_unavailable",
                                        { server: serverDisplayName("local", processingServers, t) },
                                        "Could not load model status from {{server}}.",
                                      )
                                    : presetDefaultModelPreparing && presetDefaultDetectionModel
                                      ? t(
                                          "ext.cameras.pipeline_preset.model.preparing_status",
                                          {
                                            model: presetDefaultDetectionModel.displayName,
                                            progress: detectorProgress(presetDefaultDetectionModel.installJob, t, locale),
                                          },
                                          "{{model}} is being prepared. {{progress}}",
                                        )
                                      : canPrepareDetectionModel(presetDefaultDetectionModel)
                                        ? t(
                                            "ext.cameras.pipeline_preset.model.default_missing_actionable",
                                            { model: presetDefaultDetectionModel?.displayName || DEFAULT_DETECTION_MODEL_NAME },
                                            "{{model}} is recommended for these recipes and needs to be prepared before pipeline creation.",
                                          )
                                        : t(
                                            "ext.cameras.pipeline_preset.model.default_missing_manual",
                                            {
                                              model: presetDefaultDetectionModel?.displayName || DEFAULT_DETECTION_MODEL_NAME,
                                              reason: detectorReason(presetDefaultDetectionModel?.localBuildReason ?? "", t),
                                            },
                                            "{{model}} is not ready on the main server. Automatic preparation is unavailable: {{reason}}.",
                                          )}
                              </div>
                            </div>
                          </div>
                          {presetModelStatusError ? <div className="errorText">{t(`ext.cameras.detector.${presetModelStatusError}`)}</div> : null}
                          {presetDefaultDetectionModel?.installJob?.error ? (
                            <div className="errorText">{t(`ext.cameras.detector.${detectorFailureKey(presetDefaultDetectionModel.installJob.error)}`)}</div>
                          ) : null}
                          {presetDefaultModelStatusHasPayload && !presetDefaultModelReady && !canPrepareDetectionModel(presetDefaultDetectionModel) && !presetDefaultModelPreparing ? (
                            <div className="settingsStatusMuted">
                              {t(
                                "ext.cameras.pipeline_preset.model.manual_next_step",
                                {},
                                "Choose another ready model, use another processing server, or prepare the model manually in the detection operator.",
                              )}
                            </div>
                          ) : null}
                          <div className="rowWrap">
                            {presetDefaultDetectionModel && canPrepareDetectionModel(presetDefaultDetectionModel) ? (
                              <PrepareDetectionModelButton
                                model={presetDefaultDetectionModel}
                                serverId="local"
                                refresh={refreshPresetModels}
                                locale={locale}
                                t={t}
                                label={t("ext.cameras.pipeline_preset.model.prepare_auto", {}, "Baixar e preparar automaticamente")}
                              />
                            ) : null}
                            {!presetDefaultModelChecking ? (
                              <button
                                className="chipButton"
                                type="button"
                                disabled={presetModelStatusLoading}
                                onClick={refreshPresetModels}
                              >
                                {t("ext.cameras.pipeline_preset.model.refresh", {}, "Atualizar modelos")}
                              </button>
                            ) : null}
                          </div>
                        </div>
                      ) : null}
                      <div className="cameraPipelinePresetGrid">
                        {CAMERA_PIPELINE_PRESET_CARDS.map((presetCard) => {
                          const hasVideoSource = activeCamera.sources.some((source) => source.kind === "video" && source.enabled);
                          const disabledReason = !hasVideoSource
                            ? t("ext.cameras.pipelines.no_video_source", {}, "Adicione uma fonte de vídeo ativa antes de criar um fluxo.")
                            : presetCard.requiresMapping && !hasMappedComposition
                              ? t(
                                  "ext.cameras.pipelines.mapping_required_for_preset",
                                  {},
                                  "Mapeie esta câmera em uma composição para usar esta receita.",
                                )
                              : "";
                          const disabled = Boolean(disabledReason);
                          return (
                            <button
                              className="cameraPipelinePresetCard"
                              key={presetCard.id}
                              type="button"
                              disabled={disabled}
                              onClick={() => setPipelinePresetOpen(presetCard.id)}
                            >
                              <span className="cameraPipelinePresetTop">
                                <span className="cameraPipelinePresetTitle">
                                  {t(presetCard.titleKey, {}, presetCard.titleFallback)}
                                </span>
                              </span>
                              <span className="cameraPipelinePresetDescription">
                                {t(presetCard.descriptionKey, {}, presetCard.descriptionFallback)}
                              </span>
                              <span className="cameraPipelinePresetSteps">
                                {t(presetCard.stepsKey, {}, presetCard.stepsFallback)}
                              </span>
                              {disabledReason ? <span className="cameraPipelinePresetDisabledReason">{disabledReason}</span> : null}
                            </button>
                          );
                        })}
                      </div>
                    </div>
                  </div>
                </div>
              )}
              </section>
              </details>
            </>
          )}
        </main>
      </div> : null}

      {activeCamera && onvifResourcesCameraId === activeCamera.id ? <CameraOnvifResourcesModal camera={activeCamera} open={true} t={t} onClose={() => setOnvifResourcesCameraId(null)} /> : null}
      <SubModal open={snapshotOpen} closeLabel={t("core.actions.close")} title={t("ext.cameras.settings.snapshot", {}, "Snapshot")} onClose={closeSnapshot}>
        {snapshotError ? <div className="errorText" role="alert">{t(snapshotError)}</div> : null}
        {snapshotDetails ? <div className="settingsStatusMuted" role="status" style={{ whiteSpace: "normal", overflowWrap: "anywhere" }}>
          <p>{snapshotDetails.source}</p>
          <p>{t("ext.cameras.settings.snapshot_age", { age: snapshotDetails.age === null ? t("ext.cameras.settings.snapshot_age_unknown") : `${(snapshotDetails.age + Math.max(0, snapshotNow - snapshotDetails.receivedAt) / 1000).toLocaleString(locale, { minimumFractionDigits: 1, maximumFractionDigits: 1 })} s` })}</p>
          <p>{t(snapshotDetails.freshness === "verified" ? "ext.cameras.settings.snapshot_physical" : snapshotDetails.freshness === "decoder" ? "ext.cameras.settings.snapshot_decoder" : "ext.cameras.settings.snapshot_unverified")}</p>
          <p>{t("ext.cameras.settings.snapshot_result_hint")}</p>
        </div> : null}
        {snapshotUrl ? <img src={snapshotUrl} alt={t("ext.cameras.settings.snapshot", {}, "Snapshot")} style={{ width: "100%" }} /> : null}
        {!snapshotError && !snapshotUrl ? (
          <div className="cardBody" role="status">
            {snapshotBusy ? snapshotBusyMessage : t("ext.cameras.settings.snapshot", {}, "Snapshot")}
          </div>
        ) : null}
      </SubModal>

      {activeCamera && (pipelinePresetOpen === "visual_state" || pipelinePresetOpen === "audio_anomaly" || pipelinePresetOpen === "cat_litter_use" || pipelinePresetOpen === "cat_drinking" || pipelinePresetOpen === "area_presence" || pipelinePresetOpen === "area_entry" || pipelinePresetOpen === "area_group_entry" || pipelinePresetOpen === "doorbell_visitor") ? (
        <CameraObservationPresetModal ui={ui} cameras={cameras} open preset={pipelinePresetOpen} camera={activeCamera}
          activeSourceId={activeSourceId} mappedCompositions={mappedCompositions}
          processingServers={processingServers} i18n={i18n} onClose={() => setPipelinePresetOpen(null)}
          onCreated={handlePipelineCreated} />
      ) : null}
      {activeCamera && pipelinePresetOpen !== "visual_state" && pipelinePresetOpen !== "audio_anomaly" && pipelinePresetOpen !== "cat_litter_use" && pipelinePresetOpen !== "cat_drinking" && pipelinePresetOpen !== "area_presence" && pipelinePresetOpen !== "area_entry" && pipelinePresetOpen !== "area_group_entry" && pipelinePresetOpen !== "doorbell_visitor" ? (
        <CameraPipelinePresetModal
          open={Boolean(pipelinePresetOpen)}
          preset={pipelinePresetOpen}
          camera={activeCamera}
          activeSourceId={activeSourceId}
          mappedCompositions={mappedCompositions}
          processingServers={processingServers}
          i18n={i18n}
          onClose={() => setPipelinePresetOpen(null)}
          onCreated={handlePipelineCreated}
        />
      ) : null}

    </div>
  );
}
