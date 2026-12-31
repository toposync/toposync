import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { resolveToposyncUrl, type HostI18n, type HostUi, type SettingsPanel } from "@toposync/plugin-api";

import {
  discoverOnvifDevices,
  fetchCameraContexts,
  fetchCameraPipelines,
  fetchCamerasIndex,
  fetchCameraSnapshotDetails,
  fetchCameraSourceHealth,
  fetchCameraSourcePanorama,
  fetchProcessingServers,
  fetchRtspSnapshot,
  fetchStreamPublications,
  inspectOnvif,
  probeCameraRtsp,
  probeRtsp,
  updateCameraSourcePublication,
} from "../api/camerasApi";
import { ADD_CAMERA_TOOL_ID, CAMERAS_EXTENSION_ID } from "../constants";
import {
  createDefaultCameraSource,
  createUniqueId,
  parseCameras,
  normalizeCameraSourcesForSave,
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
  CameraSourcePanorama,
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
import { CameraFlowsSection } from "./CameraFlowsSection";
import { visibleCameraPipelines } from "./cameraFlowRecipes";
import { cameraChecklist, cameraPage, primaryVideo, usableReference, validSource, type CameraPage, type CameraText } from "./cameraChecklist";
import { CameraIcon, CameraOverview, CameraPrivacy, PositionCamera, sectionTitles } from "./CameraWorkspace";
import { cameraWorkspaceStyles } from "./cameraWorkspaceStyles";
import { isPanoramaJobRunning } from "./useCameraSourcePanorama";
import { CameraOnvifResourcesModal } from "./CameraOnvifResourcesModal";
import { SubModal } from "../ui/SubModal";
import { CameraSourcePanoramaSection } from "./CameraSourcePanoramaSection";
import { CameraVideoCheck } from "./CameraVideoCheck";
import { type VideoStage, probeOutcome, reconcileSavedVideos, safeVideoAddress, savedVideoMatches, videoAddressValid, videoFailure } from "./cameraVideoSetup";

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
  if (source.kind === "data") return t("ext.cameras.settings.sources.origin.data");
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
  if (window.location.pathname + window.location.search !== next) window.history.pushState(null, "", next);
  try {
    window.dispatchEvent(new PopStateEvent("popstate"));
  } catch {
    window.dispatchEvent(new Event("popstate"));
  }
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
  const priority = (profile: OnvifProfileInfo) => {
    const role = roleFromProfile(profile, 1);
    if (role === "zoom" || role === "sub") return -1;
    return /main|primary/i.test([profile.name, profile.token].join(" ")) ? Number.MAX_SAFE_INTEGER : (profile.width ?? 0) * (profile.height ?? 0);
  };
  const ordered = [...profiles].sort((a, b) => priority(b) - priority(a));
  const discovered = ordered.map((profile, index) => sourceFromOnvifProfile(profile, index, t, shared));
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
      role: source.role,
      view_id: source.view_id || next.view_id,
      origin: {
        ...source.origin,
        ...next.origin,
        rtsp_url: String(next.origin.rtsp_url || source.origin.rtsp_url || "").trim(),
      },
      video: { ...source.video, ...next.video },
    };
  });
  const identifiers = new Set(merged.map(item => item.id));
  for (const source of discovered) {
    const token = String(source.origin.profile_token || "").trim();
    if (token && usedTokens.has(token)) continue;
    if (token) usedTokens.add(token);
    let id = source.id;
    let suffix = 2;
    while (identifiers.has(id)) id = source.id.slice(0, 70) + "_" + suffix++;
    identifiers.add(id);
    merged.push({ ...source, id, is_default: merged.length === 0 });
  }
  return normalizeCameraSourcesForSave(merged);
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
  discardSettings,
  dirty,
  saving,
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
      recoveryJobId: parameters.get("mapping_recovery") || "",
      returnToolId: parameters.get("return_tool_id") || "",
      page: cameraPage(parameters),
    };
  };
  const text: CameraText = (pt, en) => locale === "pt-BR" ? pt : en;
  const [requestedLocation, setRequestedLocation] = useState(readLocation);
  const [activeCameraId, setActiveCameraId] = useState(() => requestedLocation.cameraId || cameras[0]?.id || "");
  const [activeSourceByCamera, setActiveSourceByCamera] = useState<Record<string, string>>(() =>
    requestedLocation.cameraId && requestedLocation.sourceId ? { [requestedLocation.cameraId]: requestedLocation.sourceId } : {});
  const [panoramaChoices, setPanoramaChoices] = useState<Record<string, string>>({});
  const [summaryImage, setSummaryImage] = useState<CameraSourcePanorama | null>(null);
  const [summaryFailed, setSummaryFailed] = useState(false);
  const pendingDraft = useRef<{ id: string; previous: string; dirty: boolean } | null>(null);
  const [lastTest, setLastTest] = useState<{ key: string; stage: VideoStage }>();
  const [testRevision, setTestRevision] = useState<number | null>(null);
  const lastSection = useRef<CameraPage | null>(null);
  const panel = useRef<HTMLDivElement>(null);
  const [query, setQuery] = useState("");
  const [contextRevision, setContextRevision] = useState(0);
  const [healthFailed, setHealthFailed] = useState(false);
  const [sourceHealth, setSourceHealth] = useState<CameraSourceHealthResponse | null>(null);
  const [savedCameraIds, setSavedCameraIds] = useState<Set<string> | null>(null);
  const [fetchedContexts, setCameraContexts] = useState<CameraContextsResponse | null>(null);
  const [cameraContextsLoading, setCameraContextsLoading] = useState(false);
  const [cameraContextsError, setCameraContextsError] = useState<string | null>(null);
  const [fetchedPipelines, setCameraPipelines] = useState<CameraPipelinesResponse | null>(null);
  const cameraContexts = fetchedContexts?.camera_id === activeCameraId ? fetchedContexts : null;
  const cameraPipelines = fetchedPipelines?.camera_id === activeCameraId ? fetchedPipelines : null;
  const [cameraPipelinesLoading, setCameraPipelinesLoading] = useState(false);
  const [cameraPipelinesError, setCameraPipelinesError] = useState<string | null>(null);
  const [mappingElementByComposition, setMappingElementByComposition] = useState<Record<string, string>>({});
  const [streamPublications, setStreamPublications] = useState<StreamPublication[]>([]);
  const [streamPublicationError, setStreamPublicationError] = useState<string | null>(null);
  const [publicationChanges, setPublicationChanges] = useState<Record<string, boolean | undefined>>({});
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
  const probeController = useRef<AbortController | null>(null);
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

  const invalidTarget = requestedLocation.cameraId && !cameras.some(item => item.id === requestedLocation.cameraId);
  const page = !cameras.length ? "add" : invalidTarget ? "list" : requestedLocation.page;

  function openPage(next: CameraPage, id = activeCameraId, sourceId?: string) {
    const params = new URLSearchParams({ panel: CAMERAS_EXTENSION_ID, section: next });
    if (id) params.set("camera_id", id);
    if (sourceId) params.set("source_id", sourceId);
    else if (requestedLocation.returnElementId && requestedLocation.cameraId === id && requestedLocation.sourceId) {
      params.set("source_id", requestedLocation.sourceId);
    }
    if (requestedLocation.returnCompositionId) {
      params.set("return_composition_id", requestedLocation.returnCompositionId);
      if (requestedLocation.returnToolId) params.set("return_tool_id", requestedLocation.returnToolId);
      if (requestedLocation.returnElementId && requestedLocation.cameraId === id) {
        params.set("return_element_id", requestedLocation.returnElementId);
      }
    }
    navigateInApp("/settings?" + params);
  }

  useEffect(() => {
    const currentUrl = window.location.href;
    const onLocation = (event: PopStateEvent) => {
      const next = readLocation();
      const draft = pendingDraft.current;
      if (event.isTrusted && draft && page === "general" && activeCameraId === draft.id &&
          dirty && discardSettings && next.page !== "general" && window.location.pathname === new URL(currentUrl).pathname) {
        if (saving || !window.confirm(text("Descartar o cadastro desta câmera?", "Discard this new camera?"))) {
          window.history.pushState(null, "", currentUrl);
          window.dispatchEvent(new PopStateEvent("popstate"));
          return;
        }
        pendingDraft.current = null;
        if (draft.dirty) commit(cameras.filter(camera => camera.id !== draft.id));
        else discardSettings();
      }
      setRequestedLocation(next);
      setTestRevision(null);
      if (!next.cameraId) return;
      setActiveCameraId(next.cameraId);
      if (next.sourceId) setActiveSourceByCamera(prev => ({ ...prev, [next.cameraId]: next.sourceId }));
    };
    window.addEventListener("popstate", onLocation);
    return () => window.removeEventListener("popstate", onLocation);
  }, [activeCameraId, page, dirty, saving, settings, locale, discardSettings]);

  useEffect(() => {
    const previous = lastSection.current;
    lastSection.current = page;
    if (previous === page || (!previous && (page === "overview" || !requestedLocation.cameraId))) return;
    const root = panel.current;
    const focus = page === "overview" && root?.querySelector<HTMLButtonElement>('[data-testid="camera-section-' + previous + '"]');
    (focus || root?.querySelector<HTMLElement>(".cameraDetailTitle h2, .cameraHome h2"))?.focus({ preventScroll: true });
    root?.closest(".settingsContent")?.scrollTo({ top: 0 });
  }, [page]);

  useEffect(() => {
    const controller = new AbortController();
    void fetchProcessingServers(controller.signal).then(setProcessingServers).catch(() => undefined);
    let pending = false;
    const loadHealth = () => {
      if (pending) return;
      pending = true;
      void fetchCameraSourceHealth(controller.signal).then(value => {
        if (!controller.signal.aborted) { setSourceHealth(value); setHealthFailed(false); }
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
  const canPublish = shared === true && sourceHealth?.can_publish_video === true;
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
    const pending = savedSettings && canPublish ? reconcileSavedVideos(savedSettings, saveRevision, previous, savedCameras) : Promise.resolve();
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
  }, [reloadStreamPublications, savedSettings, saveRevision, savedCameras, saving, canPublish, healthResolved]);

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
  }, [activeCameraId, settings, saving, page]);

  useEffect(() => {
    setInspectResult(null);
    setInspectError(null);
    setProbeResult(null);
    setProbeError(null);
  }, [activeCameraId]);

  useEffect(() => {
    return () => {
      if (snapshotUrl) URL.revokeObjectURL(snapshotUrl);
    };
  }, [snapshotUrl]);

  const activeCamera = cameras.find((camera) => camera.id === activeCameraId) ?? null;
  const guidedDiscovery = Boolean(activeCamera?.onvif?.device_id);
  const inspectionIssue = inspectResult?.warnings?.length
    ? videoFailure(new Error(inspectResult.warnings.join(" ")), "connection") : null;
  const selectedSource = activeCamera?.sources.find(source => source.id === activeSourceByCamera[activeCamera.id]);
  const mainSource = activeCamera?.sources.find(source => source.is_default);
  const activeSource = page === "general" && selectedSource?.kind === "data"
    ? mainSource ?? activeCamera?.sources.find(source => source.kind === "video") ?? selectedSource
    : selectedSource ?? mainSource ?? activeCamera?.sources[0] ?? null;
  const activeSourceId = activeSource?.id ?? "";
  const savedCamera = savedCameras.find(camera => camera.id === activeCameraId);
  useEffect(() => {
    if (savedCamera && pendingDraft.current?.id === savedCamera.id) pendingDraft.current = null;
  }, [savedCamera]);
  const videoSaved = Boolean(activeCamera && activeSource && savedVideoMatches(activeCamera, activeSource, savedCamera));
  const invalidAddress = activeSource?.origin.type === "rtsp" && !videoAddressValid(activeSource.origin.rtsp_url);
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
  const activeCameraPersisted = Boolean(activeCamera && (savedCamera || savedCameraIds?.has(activeCamera.id)));
  const panoramaSource = activeCamera ? primaryVideo(activeCamera, panoramaChoices[activeCamera.id] ||
    (requestedLocation.cameraId === activeCamera.id ? requestedLocation.sourceId : "")) : undefined;
  const panorama = summaryImage?.camera_id === activeCameraId && summaryImage?.source_id === panoramaSource?.id ? summaryImage : null;

  // The overview only reads the current reference. Opening a camera must never start a capture.
  useEffect(() => {
    setSummaryFailed(false);
    if (!activeCameraPersisted || !panoramaSource || page === "panorama" || page === "add" || page === "list") {
      setSummaryImage(null);
      return;
    }
    const request = new AbortController();
    let timer: number | undefined;
    const refresh = async () => {
      try {
        const value = await fetchCameraSourcePanorama(activeCameraId, panoramaSource.id, request.signal);
        if (request.signal.aborted) return;
        setSummaryImage(value);
        if (isPanoramaJobRunning(value.job)) timer = window.setTimeout(refresh, 4000);
      } catch {
        if (!request.signal.aborted) { setSummaryImage(null); setSummaryFailed(true); }
      }
    };
    void refresh();
    return () => { request.abort(); window.clearTimeout(timer); };
  }, [page, activeCameraId, activeCameraPersisted, panoramaSource?.id, saveRevision]);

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
    setCameraContexts(null);
    setCameraPipelines(null);
    setCameraContextsLoading(true);
    setCameraContextsError(null);
    void fetchCameraContexts(activeCamera.id, controller.signal)
      .then((contexts) => {
        if (!controller.signal.aborted) setCameraContexts(contexts);
      })
      .catch(error => {
        if (controller.signal.aborted) return;
        setCameraContexts(null);
        setCameraContextsError(videoFailure(error) === "permission" ? "ext.cameras.video.permission" : "ext.cameras.video.mappingUnavailable");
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
            ptz_attention_presets: undefined,
            pipelines: previous.pipelines.map(pipeline => ({ ...pipeline, activation_blocked: null, execution: null })),
          } : null);
          if (videoFailure(error) === "permission") setCameraPipelines(null);
          setCameraPipelinesError(videoFailure(error) === "permission" ? "ext.cameras.video.permission" : "ext.cameras.pipelines.read_unavailable");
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
  }, [activeCamera?.id, activeCameraPersisted, saveRevision, contextRevision]);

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
    if (!savedCamera?.sources.some(item => item.id === source.id)) return source.metadata?.transmit === true;
    if (source.ingest.mode === "direct" && savedCamera.sources.find(item => item.id === source.id)?.ingest.mode !== "direct") return false;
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
    if (!savedCamera?.sources.some(item => item.id === source.id)) {
      updateSource(cameraId, source.id, item => ({
        ...item, metadata: { ...item.metadata, transmit: patch.enabled === true },
      }));
      return;
    }
    const key = `${cameraId}:${source.id}`;
    setPublicationChanges(previous => ({ ...previous, [key]: patch.enabled }));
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
      setPublicationChanges(previous => ({ ...previous, [key]: undefined }));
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
    updateSettings(serializeCameras(next.map(camera => {
      const saved = savedCameras.find(item => item.id === camera.id);
      return { ...camera, sources: camera.sources.map(source => {
        if (saved?.sources.some(item => item.id === source.id) || source.metadata?.transmit !== undefined) return source;
        const transmit = canPublish && source.ingest.mode !== "direct" && source.kind === "video" && source.enabled;
        return { ...source, metadata: { ...source.metadata, transmit } };
      }) };
    })));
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
    pendingDraft.current = { id, previous: activeCameraId, dirty: Boolean(dirty) };
    commit([...cameras, camera]);
    openPage("general", id);
  }

  function addDiscoveredCamera(device: OnvifDiscoveredDeviceInfo): void {
    const xaddr = suggestedCameraXaddr(device);
    const matching = cameras.filter(camera =>
      (device.device_id && camera.onvif?.device_id === device.device_id) ||
      (xaddr && camera.onvif?.xaddr?.trim() === xaddr));
    if (matching.length) {
      openPage(matching.length === 1 ? "overview" : "list", matching[0].id);
      return;
    }
    const name = suggestedCameraName(device, t);
    const id = "camera_" + createUniqueId();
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
    pendingDraft.current = { id, previous: activeCameraId, dirty: Boolean(dirty) };
    commit([...cameras, camera]);
    openPage("general", id);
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
    let position = camera.sources.length + 1;
    while (camera.sources.some(item => item.id === "rtsp_" + position)) position += 1;
    const next = createDefaultCameraSource(camera.sources.length, {
      ingest: newSourceIngest(shared),
      id: "rtsp_" + position,
      name: "RTSP",
      role: "custom",
      is_default: !camera.sources.some(item => item.kind === "video" && item.enabled),
    });
    updateCamera(camera.id, (current) => ({ ...current, sources: [...current.sources, next] }));
    setActiveSourceByCamera((prev) => ({ ...prev, [camera.id]: next.id }));
  }

  function canReplacePrimary(id: string): boolean {
    if (!activeCamera?.sources.some(item => item.id === id && item.is_default)) return true;
    const others = activeCamera.sources.filter(item => item.id !== id && item.enabled && item.kind === "video");
    if (others.length > 1) {
      window.alert(text("Primeiro, escolha outra fonte como principal.", "Choose another main source first."));
      return false;
    }
    return !others.length || window.confirm(text("Usar “" + others[0].name + "” como principal?",
      "Use “" + others[0].name + "” as the main source?"));
  }

  function removeSource(cameraId: string, sourceId: string): void {
    if (!canReplacePrimary(sourceId)) return;
    if (savedCamera?.sources.some(item => item.id === sourceId) &&
        !window.confirm(text("Excluir a fonte “" + activeSource?.name + "”? Verifique os fluxos que usam esta fonte.",
          "Remove “" + activeSource?.name + "”? Check the flows that use this source."))) return;
    updateCamera(cameraId, (camera) => {
      const nextSources = camera.sources.filter((source) => source.id !== sourceId);
      return {
        ...camera,
        sources: normalizeCameraSourcesForSave(nextSources),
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
      if (value === "direct") return { ...source, metadata: { ...source.metadata, transmit: false }, ingest: { mode: "direct", host_server_id: "local" } };
      const hostServerId = value.startsWith("centralized:") ? value.slice("centralized:".length) : "local";
      return {
        ...source,
        ingest: { mode: "centralized", host_server_id: normalizeServerId(hostServerId) },
      };
    });
  }

  async function discoverSources(camera: CameraConfig): Promise<void> {
    const xaddr = camera.onvif?.xaddr?.trim() ?? "";
    if (!xaddr || /^(?!https?:)[a-z][a-z0-9+.-]*:\/\//i.test(xaddr) || /[@?#\s]/.test(xaddr)) {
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
    probeController.current?.abort();
    const controller = new AbortController();
    probeController.current = controller;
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
        const result = await probeRtsp({ ...request, timeout_ms: 5000 }, controller.signal);
        if (!controller.signal.aborted) setProbeResult(result);
        return;
      }
      const result = await probeCameraRtsp(camera.id, { source_id: source.id, timeout_ms: 5000 }, controller.signal);
      if (!controller.signal.aborted) setProbeResult(result);
    } catch (error) {
      if (!controller.signal.aborted) setProbeError("ext.cameras.video." + videoFailure(error, "connection"));
    } finally {
      if (!controller.signal.aborted) setProbeBusy(false);
    }
  }

  function closeSnapshot(): void {
    snapshotController.current?.abort();
    setSnapshotOpen(false);
    setSnapshotBusy(false);
    setSnapshotUrl(null);
    setSnapshotDetails(null);
  }

  useEffect(() => {
    setProbeBusy(false);
    setProbeResult(null);
    setProbeError(null);
    closeSnapshot();
    return () => {
      probeController.current?.abort();
      snapshotController.current?.abort();
    };
  }, [activeCameraId, activeSourceId, page, settings]);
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

  const currentCamera = useRef(activeCameraId);
  currentCamera.current = activeCameraId;

  async function reloadActiveCameraPipelines(): Promise<void> {
    if (!activeCamera) return;
    setCameraPipelinesLoading(true);
    setCameraPipelinesError(null);
    try {
      const result = await fetchCameraPipelines(activeCamera.id);
      if (currentCamera.current === activeCamera.id) setCameraPipelines(result);
    } catch {
      if (currentCamera.current === activeCamera.id) setCameraPipelinesError("ext.cameras.pipelines.read_unavailable");
    } finally {
      if (currentCamera.current === activeCamera.id) setCameraPipelinesLoading(false);
    }
  }


  function selectProtocol(camera: CameraConfig, type: CameraControlType, address = "") {
    if (type === "none" && (camera.onvif?.password || camera.onvif?.username || camera.sources.length) &&
        !window.confirm(text("Remover o acesso ONVIF? Perfis vinculados podem deixar de funcionar.",
          "Remove ONVIF access? Linked profiles may stop working."))) return;
    setInspectError(null);
    setInspectResult(null);
    updateCamera(camera.id, current => {
      const needsVideo = type === "none" && !current.sources.length;
      const source = createDefaultCameraSource(0, {
        ingest: newSourceIngest(shared), name: sourceRoleLabel("main", t),
        origin: { type: "rtsp", rtsp_url: address },
      });
      return {
        ...current, control: { ...current.control, type },
        onvif: type === "onvif" ? current.onvif ?? { xaddr: "", username: "", password: "" } : null,
        sources: needsVideo ? [source] : current.sources,
      };
    });
  }

  function removeCamera(camera: CameraConfig) {
    const prompt = activeCameraPersisted
      ? text("Excluir “" + camera.name + "” e suas fontes? Os espaços e fluxos que usam esta câmera serão afetados.",
          "Delete “" + camera.name + "” and its sources? Spaces and flows using this camera will be affected.")
      : text("Descartar o cadastro desta câmera?", "Discard this new camera?");
    if (!window.confirm(prompt)) return;
    const others = cameras.filter(item => item.id !== camera.id);
    const pending = pendingDraft.current;
    const cancel = !activeCameraPersisted && pending?.id === camera.id;
    if (cancel && !pending.dirty && discardSettings) discardSettings();
    else commit(others);
    pendingDraft.current = null;
    const previous = cancel && others.find(item => item.id === pending.previous);
    openPage(others.length ? "overview" : "add", previous ? previous.id : others[0]?.id || "");
  }

  function positionCamera(compositionId: string) {
    if (!activeCameraPersisted || dirty || saving) return;
    window.dispatchEvent(new CustomEvent("toposync:open-composition-editor", {
      detail: { compositionId, toolId: ADD_CAMERA_TOOL_ID, toolResourceId: activeCameraId },
    }));
  }

  const primary = activeCamera && primaryVideo(activeCamera);
  const videoFields = activeCamera && activeSource?.origin.type === "rtsp" ? (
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
    </div>
  ) : null;
  const testKey = JSON.stringify([activeCameraId, activeSourceId, saveRevision]);
  const recordTest = useCallback((stage: VideoStage) => {
    setLastTest({ key: testKey, stage });
  }, [testKey]);
  const savedSource = savedCamera?.sources.find(item => item.id === activeSource?.id);
  const changingPublication = activeSource && activeCamera ? publicationChanges[activeCamera.id + ":" + activeSource.id] : undefined;
  const test = activeCamera && activeSource?.kind === "video" && videoSaved && !saving && preparedRevision === saveRevision &&
    activeCamera.enabled && activeSource.enabled && !invalidAddress &&
    changingPublication === undefined ? (
      <CameraVideoCheck key={[activeCamera.id, activeSource.id, saveRevision].join(":")}
        ui={ui} t={t} cameraId={activeCamera.id} source={activeSource}
        startOnMount={testRevision === saveRevision} onStatus={recordTest} onConfirmed={() => openPage("overview")}
        publicationFailure={publicationFailure} onPublished={reloadStreamPublications} />
    ) : null;
  const title = page === "add" ? text("Adicionar câmera", "Add camera")
    : page === "list" ? text("Selecionar câmera", "Select camera")
    : page === "overview" ? "" : sectionTitles(text)[page];
  const needsSource = !activeCameraPersisted && (!activeSource || !validSource(activeSource));
  const newVideos = activeCamera?.sources.filter(source => source.kind === "video" && source.enabled &&
    source.ingest.mode !== "direct" && !savedCamera?.sources.some(item => item.id === source.id)) ?? [];

  return (
    <div className="settingsPanel cameraSettingsPanel" ref={panel}>
      <div className="cameraLayout">
      <style>{cameraWorkspaceStyles}</style>
      {page !== "overview" && <div className="cameraDetailTitle">
        {activeCamera && <button className="chipButton" type="button" data-testid="camera-back"
          data-settings-action={page === "general" && !activeCameraPersisted ? "cancel" : undefined}
          disabled={saving} onClick={() => {
            if (page === "general" && !activeCameraPersisted) removeCamera(activeCamera);
            else openPage("overview");
          }}>
          <CameraIcon name="chevron-left" />
          {page === "general" && !activeCameraPersisted ? text("Cancelar", "Cancel") : activeCamera.name || text("Voltar", "Back")}
        </button>}
        <h2 id="camera-settings-title" tabIndex={-1}>{title}</h2>
      </div>}
      {page === "add" && (
        <div className="card cameraAdd">
          <div className="settingsDescription">{text("Procure na rede local ou informe o endereço da câmera.", "Search your local network or enter the camera address.")}</div>
          <div className="rowWrap cameraActions">
            <button className="primaryButton cameraScan" data-testid="camera-discover" type="button"
              disabled={discoveryBusy || saving} onClick={() => void scanOnvifDevices()}>
              <CameraIcon name="magnifying-glass" />
              <span aria-hidden={discoveryBusy} style={{ visibility: discoveryBusy ? "hidden" : "visible" }}>{t("ext.cameras.video.scan")}</span>
              {discoveryBusy && <span>{t("ext.cameras.settings.suggestions.scanning")}</span>}
            </button>
            <button className="chipButton" type="button" data-testid="camera-manual"
              disabled={saving || !sourceHealth} onClick={() => addCamera("onvif")}>
              <CameraIcon name="plus" /> {text("Adicionar manualmente", "Add manually")}
            </button>
          </div>
          {!sourceHealth && <div role="status">{t(healthFailed ? "ext.cameras.video.retryHealth" : "ext.cameras.video.inspect")}</div>}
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
                {t("ext.cameras.settings.suggestions.targets")} · {discoveryResult.targets.map(item => safeVideoAddress(item) || (/^[a-z0-9.:_%-]+$/i.test(item) ? item : "…")).join(", ")}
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
                const key = [device.device_id, xaddr, device.source_ip, label].join(":");
                return (
                  <button
                    key={key}
                    className="settingsListItem"
                    type="button"
                    disabled={!xaddr || saving || !sourceHealth}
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
      )}
      {page === "list" && <div className="cameraPicker">
          <input
            className="input" type="search"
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
                  aria-pressed={selected} onClick={() => openPage("overview", camera.id)}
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
      </div>}
      {activeCamera && (page === "overview" || (activeCameraPersisted && (page === "general" || page === "sources" || page === "pipelines"))) && (
        <div className={page === "overview" ? "cameraHome" : "cameraRail"}>
        <CameraOverview selected={page} camera={activeCamera} text={text} multiple={cameras.length > 1}
          summary={cameraChecklist(text, {
            camera: activeCamera, persisted: activeCameraPersisted, changed: Boolean(dirty),
            contexts: cameraContexts, contextError: Boolean(cameraContextsError),
            contextDenied: cameraContextsError === "ext.cameras.video.permission",
            pipelineDenied: cameraPipelinesError === "ext.cameras.video.permission",
            pipelines: cameraPipelines ? visibleCameraPipelines(cameraPipelines) : null,
            pipelineError: Boolean(cameraPipelinesError), panorama, panoramaError: summaryFailed,
            testStage: lastTest?.key === JSON.stringify([activeCamera.id, primary?.id, saveRevision]) ? lastTest.stage : undefined,
            sourceStatus: primary ? sourceHealthFor(sourceHealth, activeCamera.id, primary.id)?.status : undefined,
            publicationError: Boolean(streamPublicationError && canPublish), healthError: healthFailed,
          })}
          onSelect={key => openPage(key)} onList={() => openPage("list")} onAdd={() => openPage("add")} />
        </div>
      )}
      {page === "general" && activeCamera && (
        <div className="card cameraForm" data-testid="camera-device-settings">
          <fieldset className="cardBody" style={{ border: 0, margin: 0 }} disabled={saving || inspectBusy}
            aria-labelledby="camera-settings-title" aria-busy={saving || inspectBusy}>
            <div className="rowWrap cameraAligned">
              <div className="field" style={{ flex: 2, minWidth: 180 }}>
                <label className="label" htmlFor="camera-name">{t("ext.cameras.settings.camera_name", {}, "Nome da câmera")}</label>
                <input
                  className="input"
                  id="camera-name"
                  value={activeCamera.name}
                  onChange={(event) => updateCamera(activeCamera.id, (camera) => ({ ...camera, name: event.target.value }))}
                />
              </div>
              <div className="field" style={{ flex: 1, minWidth: 180 }}>
                <label className="label" htmlFor="camera-control">{t("ext.cameras.settings.control_protocol", {}, "Controle / descoberta")}</label>
                <select
                  className="input"
                  id="camera-control"
                  value={activeCamera.control.type}
                  onChange={event => selectProtocol(activeCamera, event.target.value === "onvif" ? "onvif" : "none")}
                >
                  <option value="onvif">ONVIF</option>
                  <option value="none">{activeSource?.kind === "data" ? t("ext.cameras.settings.sources.origin.data")
                    : text("Endereço de vídeo (RTSP)", "Video address (RTSP)")}</option>
                </select>
              </div>
              {activeCameraPersisted && <button className="dangerButton cameraDanger" type="button" onClick={() => removeCamera(activeCamera)}>
                <CameraIcon name="trash-can" /> {text("Excluir câmera", "Delete camera")}
              </button>}
            </div>

            {activeCamera.control.type === "onvif" ? (
              <div className="sectionDivider">
                <div id="camera-account-help" className="settingsDescription">{t("ext.cameras.video.inspectHelp")}</div>
                <div className="rowWrap cameraAligned">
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
                      placeholder="http://…"
                      onChange={event => {
                        const address = event.target.value;
                        if (!activeCameraPersisted && !activeCamera.sources.length && videoAddressValid(address.trim())) {
                          selectProtocol(activeCamera, "none", address.trim());
                          requestAnimationFrame(() => document.getElementById("camera-video-address")?.focus());
                          return;
                        }
                        setInspectError(null);
                        setInspectResult(null);
                        updateCamera(activeCamera.id, camera => ({
                          ...camera, onvif: { ...camera.onvif, xaddr: address },
                        }));
                      }}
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
                {!activeCameraPersisted && !activeCamera.sources.length &&
                  <button type="button" className="chipButton" onClick={() => selectProtocol(activeCamera, "none")}>
                    {text("Usar endereço do vídeo", "Use video address")}
                  </button>}
              </div>
            ) : null}
            {activeCamera.sources.filter(item => item.kind === "video").length > 1 ? (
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
            {activeSource?.kind === "data" && <div className="settingsDescription">
              {text("Esta fonte recebe dados de uma integração. Para usar vídeo, adicione uma fonte em Fontes da câmera.",
                "This source receives integration data. To use video, add a source under Camera sources.")}
            </div>}
            {activeCamera.control.type === "none" && videoFields}
            {activeCamera.control.type === "none" && activeSource?.origin.type === "rtsp" && (
              <div className="cameraControls">
                {shared === false && activeSource.ingest.mode === "direct" ?
                  <p className="settingsDescription">{t("ext.cameras.video.directRead")}</p>
                : (activeSource.ingest.mode === "direct" ||
                  (activeSource.ingest.mode === "centralized" && activeSource.ingest.host_server_id === "local")) ? (
                  <label className="cameraAutomationLabel">
                    <input type="checkbox" checked={activeSource.ingest.mode === "direct"}
                      onChange={event => applyIngestSelection(activeCamera.id, activeSource.id,
                        event.target.checked ? "direct" : "centralized:local")} />
                    {t(shared === false ? "ext.cameras.video.connectDirect" : "ext.cameras.video.useDirect")}
                  </label>
                ) : null}
              </div>
            )}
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
              {shared === false && activeSource.ingest.mode !== "direct" ? (
                <p role="status">{t("ext.cameras.video.sharedUnavailable")}</p>
              ) : null}
            </> : null}
            {canPublish && newVideos.length > 0 && <div className="cameraControls">
              {newVideos.map(source => <label key={source.id}>
                <input type="checkbox" checked={source.metadata?.transmit === true}
                  onChange={event => void updateSourcePublication(activeCamera.id, source, { enabled: event.target.checked })} />
                {t("ext.cameras.settings.sources.transmit")}{newVideos.length > 1 && " · " + source.name}
              </label>)}
            </div>}
            {saveSettings && (dirty || saving) && (activeCameraPersisted || activeSource) && (
              <button type="button" className="primaryButton" data-testid="camera-save-test"
                disabled={saving || inspectBusy || needsSource || invalidAddress || !activeCamera.name.trim() ||
                  (!activeCameraPersisted && !activeSource?.is_default) ||
                  (activeCamera.control.type === "onvif" && !activeCamera.onvif?.xaddr?.trim())}
                onClick={() => { setTestRevision(saveRevision + 1); void saveSettings(); }}>
                <CameraIcon name="floppy-disk" /> {saving ? t("ext.cameras.video.saving") :
                  activeCamera.enabled && activeSource?.kind === "video" && activeSource.enabled ? text("Salvar e testar", "Save and test") : text("Salvar câmera", "Save camera")}
              </button>
            )}
            {test}
            {activeCamera.control.type === "onvif" && (activeCamera.sources.some(source => source.origin.has_ptz) || activeCamera.onvif?.ptz_xaddr || activeCamera.control.automation_exclusive_control_confirmed) && <details className="cameraTechnicalDetails">
              <summary>{text("Controle de movimento", "Motion control")}</summary>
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
            </details>}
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
                  className="input" defaultValue={activeCamera.clock_domain}
                  aria-describedby={`camera-clock-help-${activeCamera.id}`}
                  onBlur={(event) => updateCamera(activeCamera.id, (camera) => ({ ...camera, clock_domain: event.target.value.trim() || `device:${camera.id}` }))}
                />
              </label>
              <div className="settingsDescription" id={`camera-clock-help-${activeCamera.id}`}>
                {t("ext.cameras.settings.technical.clock_domain_help")}
              </div>
              {activeSource?.kind !== "data" && <button className="chipButton" type="button" onClick={() => setOnvifResourcesCameraId(activeCamera.id)}>{t("ext.cameras.onvif.title")}</button>}
            </details>
          </fieldset>
          {activeCameraPersisted && <CameraPrivacy key={activeCamera.id} id={activeCamera.id} text={text} />}
        </div>
      )}
      {page === "sources" && activeCamera && (
        <section className="cameraSettingsSection" aria-labelledby="camera-settings-title">
          <div className="settingsSectionHeader">
            <div>
              <div className="settingsDescription">
                {activeSource?.kind === "data"
                  ? text("Escolha uma fonte para os fluxos da câmera.", "Choose a source for camera flows.")
                  : t("ext.cameras.settings.sources.help", {}, "Fluxos, snapshots e diagnósticos escolhem uma destas fontes.")}
              </div>
            </div>
            <div className="rowWrap">
              {activeCamera.control.type === "onvif" && <button className="chipButton" type="button" onClick={() => openPage("general")}>
                {text("Perfis ONVIF", "ONVIF profiles")}
              </button>}
              <button className="chipButton" type="button" disabled={!sourceHealth || saving} onClick={() => addRtspSource(activeCamera)}>
                <CameraIcon name="plus" /> {text("Adicionar fonte de vídeo", "Add video source")}
              </button>
            </div>
          </div>

          {healthFailed && <div role="status" className="errorText">{t("ext.cameras.video.retryHealth")}</div>}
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
                  const health = source.kind === "video" ? sourceHealthFor(sourceHealth, activeCamera.id, source.id) : null;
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
                        <span className="settingsListMeta">{sourceOriginLabel(source, t)}
                          {!source.enabled ? " · " + text("Desativada", "Disabled")
                            : sourcePublicationEnabled(activeCamera.id, source) && " · " + text("Transmissão ligada", "Streaming enabled")}
                        </span>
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
                      {activeSource.kind !== "data" && <div className="field" style={{ width: 180 }}>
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
                      </div>}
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
                            if (!enabled && !canReplacePrimary(activeSource.id)) return;
                            updateSource(activeCamera.id, activeSource.id, (source) => ({ ...source, enabled }));
                          }}
                        />
                        {t("ext.cameras.settings.sources.enabled", {}, "Ativa")}
                      </label>
                      {activeSource.kind === "video" && shared === true ? (
                        <label className="chipButton">
                          <input
                            type="checkbox"
                            checked={changingPublication ?? sourcePublicationEnabled(activeCamera.id, activeSource)}
                            aria-busy={changingPublication !== undefined}
                            disabled={changingPublication !== undefined || !canPublish || !activeSource.enabled ||
                              Boolean(savedSource && !videoSaved) || saving || preparedRevision !== saveRevision}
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
                      {activeSource.kind === "video" && <button className="chipButton" type="button" disabled={activeSource.is_default || !activeSource.enabled}
                        onClick={() => makeDefaultSource(activeCamera.id, activeSource.id)}>
                        {activeSource.is_default ? t("ext.cameras.settings.sources.default", {}, "Fonte padrão") : t("ext.cameras.settings.sources.make_default", {}, "Tornar padrão")}
                      </button>}
                      <button className="dangerButton cameraDanger" type="button" onClick={() => removeSource(activeCamera.id, activeSource.id)}>
                        {t("core.actions.delete", {}, "Excluir")}
                      </button>
                    </div>
                    {activeSource.kind === "data" ? <p className="settingsDescription">
                      {text("Esta fonte recebe observações da integração sem capturar vídeo. Abra o fluxo para consultar o histórico de ocorrências.",
                        "This source receives observations from the integration without capturing video. Open the flow to view its occurrence history.")}
                    </p> : <>
                    {shared !== false && streamPublicationError ? <div className="errorText" role="alert">{t(streamPublicationError)}</div> : null}
                  {videoFields}
                  {test}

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
                      <details className="cameraTechnicalDetails">
                        <summary>{text("Detalhes da entrada", "Input details")}</summary>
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
                      </details>
                    </div>

                    <div className="sectionDivider">
                      <div className="modalSectionTitle">{text("Diagnóstico da fonte", "Source diagnostics")}</div>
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
                    </>}
                  </div>
                </div>
                </div>
              ) : null}
            </div>
          )}
        </section>
      )}
      {page === "panorama" && activeCamera && (
        <section className="cameraSettingsSection" aria-labelledby="camera-settings-title">
          {panoramaSource ? <>
            <label className="field">
              <span className="label">{text("Fonte da câmera", "Camera source")}</span>
              <select data-testid="camera-panorama-source" className="input" value={panoramaSource.id}
                onChange={event => {
                  const id = event.target.value;
                  setPanoramaChoices(prev => ({ ...prev, [activeCamera.id]: id }));
                  const params = new URLSearchParams(window.location.search);
                  params.delete("mapping_recovery");
                  params.set("section", "panorama");
                  params.set("source_id", id);
                  params.set("camera_id", activeCamera.id);
                  window.history.replaceState(window.history.state, "", resolveToposyncUrl("/settings?" + params));
                  setRequestedLocation(readLocation());
                }}>
                {activeCamera.sources.filter(source => source.enabled && source.kind === "video").map(source =>
                  <option key={source.id} value={source.id}>{source.name || source.id}{source.is_default ? " · " + t("ext.cameras.video.main") : ""}</option>)}
              </select>
            </label>
            <CameraSourcePanoramaSection
              ui={ui}
              key={`${activeCamera.id}:${panoramaSource.id}`}
              cameraId={activeCamera.id}
              sourceId={panoramaSource.id}
              cameraName={activeCamera.name || activeCamera.id}
              sourceName={panoramaSource.name || panoramaSource.id}
              enabled={activeCameraPersisted && activeCamera.enabled && !dirty && !saving && validSource(panoramaSource)}
              mappingRecovery={requestedLocation.recoveryJobId && requestedLocation.returnElementId && requestedLocation.returnCompositionId
                && requestedLocation.cameraId === activeCamera.id && requestedLocation.sourceId === panoramaSource.id
                ? { jobId: requestedLocation.recoveryJobId, elementId: requestedLocation.returnElementId, compositionId: requestedLocation.returnCompositionId }
                : undefined}
              onContinueMapping={requestedLocation.returnCompositionId && requestedLocation.returnElementId
                ? () => {
                  const { returnElementId, returnCompositionId } = requestedLocation;
                  try {
                    sessionStorage.setItem("toposync.panorama-source." + activeCamera.id + "." + returnElementId, panoramaSource.id);
                  } catch { /* The mapping editor still verifies the saved source. */ }
                  openCompositionEditor(returnCompositionId, returnElementId, "panorama-mapping");
                }
                : () => openPage("mapping")}
              persisted={activeCameraPersisted}
              i18n={i18n}
              onOpenLive={artifact => {
                localStorage.setItem("toposync.livePanorama.reference", artifact.id);
                localStorage.setItem("toposync.render_mode.v1", "com.toposync.cameras.live-panorama");
                navigateInApp("/");
              }}
            />
          </> : <button type="button" className="chipButton" onClick={() => openPage("sources")}>
            {text("Configurar fonte de vídeo", "Configure video source")}
          </button>}
        </section>
      )}
      {page === "mapping" && activeCamera && (
        <section className="cameraSettingsSection" aria-labelledby="camera-settings-title">
          {activeCameraPersisted && !dirty && !saving && !cameraContextsError && !cameraContextsLoading && !usableReference(panorama) && (summaryFailed || panorama || !panoramaSource) &&
            <div className="cameraNotice">
              <p>{text("Para calibrar os pontos, prepare a imagem de referência.", "Prepare a reference image to calibrate the points.")}</p>
              <button type="button" className="chipButton" onClick={() => openPage("panorama")}>
                {text("Abrir panorâmica", "Open panorama")}
              </button>
            </div>}
          {savedCameraIds === null ? (
            <div className="card">
              <div className="cardBody">{t("core.ui.loading", {}, "Carregando...")}</div>
            </div>
          ) : !activeCameraPersisted || dirty || saving ? (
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
              <div className="cardBody">
                <div className="errorText" role="alert">
                  {cameraContextsError === "ext.cameras.video.permission"
                    ? text("Você não tem acesso aos espaços desta câmera.", "You do not have access to this camera’s spaces.")
                    : t(cameraContextsError)}
                </div>
                <button className="chipButton" type="button" onClick={() => setContextRevision(value => value + 1)}>
                  <CameraIcon name="rotate-right" /> {text("Tentar novamente", "Try again")}
                </button>
              </div>
            </div>
          ) : (cameraContexts?.compositions ?? []).length === 0 ? (
            <div className="card">
              <div className="cardBody">
                <div>{t("ext.cameras.mapping.empty", {}, "Esta câmera não aparece em nenhum espaço.")}</div>
                  <PositionCamera text={text} defaultId={requestedLocation.returnCompositionId} onPosition={positionCamera} />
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
                      {selectedElement?.mapping?.live_mapping === false && selectedElement.has_mapping &&
                        <span className="settingsListMeta">{text("Revise a calibração para localizar detecções.", "Check calibration to locate detections.")}</span>}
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
                        <CameraIcon name="map-location-dot" /> {selectedElement?.has_mapping ? text("Revisar mapa", "Review map") : text("Calibrar", "Calibrate")}
                      </button>
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </section>
      )}
      {page === "pipelines" && activeCamera && (
        <CameraFlowsSection key={activeCamera.id} ui={ui} i18n={i18n} camera={activeCamera} cameras={cameras}
          persisted={activeCameraPersisted} dirty={!!(dirty || saving)} activeSourceId={activeSourceId}
          cameraContexts={cameraContexts} cameraContextsLoading={cameraContextsLoading} cameraContextsError={cameraContextsError}
          cameraPipelines={cameraPipelines} cameraPipelinesLoading={cameraPipelinesLoading} cameraPipelinesError={cameraPipelinesError}
          sourceHealth={sourceHealth} processingServers={processingServers} onReload={reloadActiveCameraPipelines} onOpenSection={openPage} />
      )}
      {requestedLocation.returnCompositionId && <div className="rowWrap">
        <button className="chipButton" type="button" disabled={saving || dirty}
          onClick={() => openCompositionEditor(requestedLocation.returnCompositionId, requestedLocation.returnElementId)}>
          <CameraIcon name="arrow-left" /> {t("ext.cameras.panorama.return_composition")}
        </button>
      </div>}
      </div>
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
    </div>
  );
}
