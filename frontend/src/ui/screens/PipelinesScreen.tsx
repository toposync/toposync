import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { PipelineActivityHistory } from "../notifications/PipelineActivityHistory";
import type { NotificationDetailPanel, PipelineOperatorPanel, PipelineReviewPanel, SettingsPanel } from "@toposync/plugin-api";

import { i18n, resolveLocalizedString } from "../../util/i18n";
import { getPreviousPathname, navigate, replace, usePathname, useSearch } from "../router";
import type {
  CamerasIndexResponse,
  Pipeline,
  PipelineAlert,
  GraphRuntimeInfo,
  PipelineOperatorDefinition,
  PipelineRuntimeGraphInfoResponse,
  PipelineStats,
  ProcessingServer,
  ProcessingServerStatus,
} from "../../util/api";
import {
  compilePipeline,
  compilePipelinePython,
  createPipeline,
  deletePipeline,
  duplicatePipeline,
  getPipeline,
  getPipelineRuntimeGraphInfo,
  getProcessingServerStatus,
  getPipelineStats,
  listCamerasIndex,
  listPipelineOperators,
  listPipelines,
  listProcessingServers,
  isAbortError,
  putPipeline,
  resetPipelineStats,
  visionModelArtifactUpdatedEvent,
} from "../../util/api";
import { extractProcessingRuntimeNodeIssues, filterProcessingRuntimeIssuesForPipeline } from "../processingRuntimeHealth";
import { PipelineStorageCard } from "./pipelines/InteractivePipelineEditor";
import { PipelineInspectionPanel } from "../streams/PipelineInspectionPanel";
import { PipelineCatalog, type PipelineRow } from "./pipelines/PipelineCatalog";
import { PipelineDuplicateModal } from "./pipelines/PipelineDuplicateModal";
import { PipelineTelemetryFieldModal } from "./pipelines/PipelineTelemetryFieldModal";
import { PipelineTelemetryOverviewCard } from "./pipelines/PipelineTelemetryOverviewCard";
import { projectRuntimeGraphInfoForPipeline } from "./pipelines/topology/runtimeGraphProjection";
import { TopologyView } from "./pipelines/topology/TopologyView";
import { updateTopologyGraphNodeConfig } from "./pipelines/topology/topologyGraph";
import type { EditorMode, InteractiveStep, TelemetryFieldInspectorRequest } from "./pipelines/types";
import {
  buildGraphFromInteractiveSteps,
  buildInteractiveStepsFromGraph,
  createInteractiveStep,
  defaultPipeline,
  newPipelineIdentifier,
  emptyGraph,
  isRecord,
  jsonPretty,
  localizePipelineAlert,
  pipelineAlertSeverityLabel,
  safeJsonParse,
} from "./pipelines/utils";

type Props = {
  onClose: () => void;
  onOpenMetrics?: (pipelineName?: string) => void;
  onOpenProcessingServers?: (serverId?: string) => void;
  operatorPanels?: Record<string, PipelineOperatorPanel>;
  reviewPanels?: PipelineReviewPanel[];
  notificationDetailPanels?: NotificationDetailPanel[];
  assistants?: SettingsPanel[];
};

type PollingEffectOptions = {
  active: boolean;
  intervalMs?: number;
  reset: () => void;
  setLoading: (loading: boolean) => void;
  load: (signal: AbortSignal) => Promise<void>;
  onError: (error: unknown) => void;
};

const PIPELINES_BASE_PATH = "/settings/pipelines";
const PIPELINE_NAME_COLLATOR = new Intl.Collator(undefined, { numeric: true, sensitivity: "base" });

function pipelineNameFromPipelinesPath(pathname: string): string | null {
  const raw = String(pathname || "").trim();
  if (!raw || raw === "/" || raw === PIPELINES_BASE_PATH) return null;
  if (raw === PIPELINES_BASE_PATH + "/") return null;
  if (!raw.startsWith(PIPELINES_BASE_PATH + "/")) return null;
  const rest = raw.slice(PIPELINES_BASE_PATH.length + 1);
  const segment = rest.split("/")[0] ?? "";
  if (!segment) return null;
  try {
    return decodeURIComponent(segment).trim() || null;
  } catch {
    return segment.trim() || null;
  }
}

function buildPipelinesPath(pipelineName: string | null): string {
  if (!pipelineName) return PIPELINES_BASE_PATH;
  return `${PIPELINES_BASE_PATH}/${encodeURIComponent(String(pipelineName))}`;
}

const remoteIssueMessages = {
  activation_failed: "core.ui.pipelines.remote_activation_failed",
  upgrade_required: "core.ui.pipelines.remote_upgrade",
  unconfirmed: "core.ui.pipelines.remote_unconfirmed",
} as const;

function normalizeServerId(value: unknown): string {
  const normalized = String(value ?? "").trim().toLowerCase();
  return normalized || "local";
}

function processingServerLabel(serverId: string, servers: ProcessingServer[]): string {
  const normalized = normalizeServerId(serverId);
  if (normalized === "local") return "local";
  const server = servers.find((item) => normalizeServerId(item.id) === normalized);
  const name = String(server?.name ?? "").trim();
  return name ? `${name} (${normalized})` : normalized;
}

function usePollingEffect({
  active,
  intervalMs = 5000,
  reset,
  setLoading,
  load,
  onError,
}: PollingEffectOptions): void {
  useEffect(() => {
    if (!active) {
      reset();
      setLoading(false);
      return undefined;
    }

    let canceled = false;
    let didCompleteInitialLoad = false;
    let currentController: AbortController | null = null;
    let timer: number | null = null;
    reset();
    setLoading(true);

    const scheduleNextLoad = () => {
      if (canceled) return;
      timer = window.setTimeout(() => void loadNext(), intervalMs);
    };

    const loadNext = async () => {
      const controller = new AbortController();
      currentController = controller;
      const showLoading = !didCompleteInitialLoad;
      if (showLoading) setLoading(true);
      try {
        await load(controller.signal);
      } catch (err: unknown) {
        if (canceled || controller.signal.aborted || isAbortError(err)) return;
        onError(err);
      } finally {
        if (currentController === controller) currentController = null;
        if (!controller.signal.aborted) {
          didCompleteInitialLoad = true;
          if (!canceled && showLoading) setLoading(false);
        }
        scheduleNextLoad();
      }
    };

    void loadNext();
    return () => {
      canceled = true;
      currentController?.abort();
      if (timer !== null) window.clearTimeout(timer);
    };
  }, [active, intervalMs, load, onError, reset, setLoading]);
}

function cameraSourceRefsFromPipelineGraph(graph: unknown): Array<{ cameraId: string; sourceId: string }> {
  if (!isRecord(graph) || !Array.isArray(graph.nodes)) return [];
  const refs: Array<{ cameraId: string; sourceId: string }> = [];
  for (const node of graph.nodes) {
    if (!isRecord(node)) continue;
    const operatorId = String(node.operator ?? node.operator_id ?? "").trim();
    if (operatorId !== "camera.source") continue;
    const config = isRecord(node.config) ? node.config : {};
    const cameraId = String(config.camera_id ?? "").trim();
    const sourceId = String(config.source_id ?? "").trim();
    if (cameraId && !refs.some((item) => item.cameraId === cameraId && item.sourceId === sourceId)) {
      refs.push({ cameraId, sourceId });
    }
  }
  return refs;
}

function isAutomaticPipeline(pipeline: Pipeline): boolean {
  const graph = isRecord(pipeline.graph) ? pipeline.graph : null;
  const meta = graph && isRecord(graph.meta) ? graph.meta : null;
  return isRecord(meta?.automatic) && typeof meta.automatic.intent_id === "string" && Boolean(meta.automatic.intent_id);
}

function isImplicitPipeline(pipeline: Pipeline): boolean {
  const name = String(pipeline.name || "").trim();
  if (name.startsWith("implicit__") || isAutomaticPipeline(pipeline)) return true;

  const graph = isRecord(pipeline.graph) ? pipeline.graph : null;
  const meta = graph && isRecord(graph.meta) ? graph.meta : null;
  const streaming = meta && isRecord(meta.streaming) ? meta.streaming : null;
  const generatedBy = String(streaming?.generated_by || "").trim();
  return generatedBy === "stream_publication" || generatedBy === "camera_live_view";
}

function comparePipelinesByName(left: Pipeline, right: Pipeline): number {
  const leftName = String(left.display_name || left.name || "").trim();
  const rightName = String(right.display_name || right.name || "").trim();
  const semanticOrder = PIPELINE_NAME_COLLATOR.compare(leftName, rightName);
  return semanticOrder || leftName.localeCompare(rightName);
}

function sortPipelinesForDisplay(items: Pipeline[]): Pipeline[] {
  return [...items].sort((left, right) => {
    const implicitOrder = Number(isImplicitPipeline(left)) - Number(isImplicitPipeline(right));
    return implicitOrder || comparePipelinesByName(left, right);
  });
}

export function PipelinesScreen({ onClose, onOpenMetrics, onOpenProcessingServers, operatorPanels = {}, reviewPanels = [], notificationDetailPanels = [], assistants = [] }: Props): React.ReactElement {
  const { t, locale } = i18n.useI18n();
  const pathname = usePathname();
  const routePipelineName = pipelineNameFromPipelinesPath(pathname);
  const query = new URLSearchParams(useSearch());
  const text = (pt: string, en: string) => locale.startsWith("pt") ? pt : en;
  const [editingFlow, setEditingFlow] = useState<string | null>(null);
  const returnPanel = query.get("return_panel");
  function backToPanel() {
    const cameraId = query.get("camera_id");
    const sourceId = query.get("source_id");
    if (!returnPanel || !cameraId) return onClose();
    const settings = new URLSearchParams({ panel: returnPanel, section: "pipelines", camera_id: cameraId });
    if (sourceId) settings.set("source_id", sourceId);
    replace(`/settings?${settings}`);
  }
  const isCatalog = routePipelineName == null;
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [pipelines, setPipelines] = useState<Pipeline[]>([]);
  const [servers, setServers] = useState<ProcessingServer[]>([]);
  const [compactLayout, setCompactLayout] = useState(() => {
    if (typeof window === "undefined") return false;
    try {
      return window.matchMedia("(max-width: 960px)").matches;
    } catch {
      return false;
    }
  });
  const [sidebarOpen, setSidebarOpen] = useState(() => !compactLayout);
  const sidebarToggleRef = useRef<HTMLButtonElement>(null);
  const closeSidebar = useCallback(() => {
    setSidebarOpen(false);
    sidebarToggleRef.current?.focus();
  }, []);
  const [showGeneratedPipelines, setShowGeneratedPipelines] = useState(false);
  const [duplicateOpen, setDuplicateOpen] = useState(false);
  const [operators, setOperators] = useState<PipelineOperatorDefinition[]>([]);
  const openPipeline = useCallback((name: string) => {
    const path = buildPipelinesPath(name);
    if (isCatalog) navigate(path);
    else replace(path);
  }, [isCatalog]);
  const [camerasIndex, setCamerasIndex] = useState<CamerasIndexResponse>({ cameras: [] });

  const [createName, setCreateName] = useState("");
  const [cameraDraft, setCameraDraft] = useState<{ name: string; composition?: string }>();
  const requestedCamera = isCatalog && query.get("recipe") === "observe_human_motion"
    ? camerasIndex.cameras.find(camera => camera.id === query.get("camera_id") &&
      camera.sources?.some(item => item.enabled !== false && (!item.kind || item.kind === "video"))) : undefined;

  const [draft, setDraft] = useState<Pipeline | null>(null);
  const [saving, setSaving] = useState(false);
  const [preparingHumanMotion, setPreparingHumanMotion] = useState(false);
  const [conflictDraft, setConflictDraft] = useState<Pipeline | null>(null);
  const [graphText, setGraphText] = useState<string>("");
  const [pythonText, setPythonText] = useState<string>("");
  const [mode, setMode] = useState<EditorMode>("interactive");
  const [topologyDirty, setTopologyDirty] = useState(false);
  const [topologyValidationLoading, setTopologyValidationLoading] = useState(false);
  const [topologyValidationError, setTopologyValidationError] = useState<string | null>(null);
  const [topologyValidationSuccessAt, setTopologyValidationSuccessAt] = useState<number | null>(null);

  const [recommendations, setRecommendations] = useState<PipelineAlert[]>([]);
  const [recommendationsError, setRecommendationsError] = useState<string | null>(null);
  const [recommendationsLoading, setRecommendationsLoading] = useState(false);
  const [modelArtifactRevision, setModelArtifactRevision] = useState(0);

  const [interactiveSteps, setInteractiveSteps] = useState<InteractiveStep[]>([]);
  const [interactiveWarning, setInteractiveWarning] = useState<string | null>(null);

  const [pipelineStats, setPipelineStats] = useState<PipelineStats | null>(null);
  const [selectedServerStatus, setSelectedServerStatus] = useState<ProcessingServerStatus | null>(null);
  const [selectedServerStatusLoading, setSelectedServerStatusLoading] = useState(false);
  const [runtimeGraphInfo, setRuntimeGraphInfo] = useState<PipelineRuntimeGraphInfoResponse | null>(null);
  const [runtimeGraphInfoLoading, setRuntimeGraphInfoLoading] = useState(false);
  const [runtimeGraphInfoError, setRuntimeGraphInfoError] = useState<string | null>(null);
  const [telemetryFieldInspector, setTelemetryFieldInspector] = useState<TelemetryFieldInspectorRequest | null>(null);
  const [telemetryResetting, setTelemetryResetting] = useState(false);
  const [telemetryResetNonce, setTelemetryResetNonce] = useState(0);

  const operatorsById = useMemo(() => {
    const entries = operators.map((operator) => [operator.id, operator] as const);
    return Object.fromEntries(entries);
  }, [operators]);

  const selected = useMemo(() => {
    if (!routePipelineName) return null;
    return pipelines.find((pipeline) => pipeline.name === routePipelineName) ?? null;
  }, [pipelines, routePipelineName]);
  const explicitPipelines = useMemo(() => pipelines.filter((pipeline) => !isImplicitPipeline(pipeline)).sort(comparePipelinesByName), [pipelines]);
  const implicitPipelines = useMemo(() => pipelines.filter(item => isImplicitPipeline(item) && !isAutomaticPipeline(item)).sort(comparePipelinesByName), [pipelines]);
  const selectedIsImplicitPipeline = useMemo(
    () => Boolean(routePipelineName && implicitPipelines.some((pipeline) => pipeline.name === routePipelineName)),
    [implicitPipelines, routePipelineName],
  );
  const catalogRows = useMemo<PipelineRow[]>(() => {
    if (!isCatalog) return [];
    const cameraNames = new Map(camerasIndex.cameras.map(camera => [camera.id, camera.name || camera.id]));
    return [...explicitPipelines, ...implicitPipelines].map(pipeline => ({
      name: pipeline.name,
      label: pipeline.display_name || pipeline.name,
      enabled: pipeline.enabled !== false,
      system: isImplicitPipeline(pipeline),
      cameras: [...new Set(cameraSourceRefsFromPipelineGraph(pipeline.graph).map(ref => cameraNames.get(ref.cameraId) || ref.cameraId))],
      server: processingServerLabel(pipeline.processing_server_id || "local", servers),
    }));
  }, [camerasIndex, explicitPipelines, implicitPipelines, isCatalog, servers]);

  const interactiveGraph = useMemo(
    () => buildGraphFromInteractiveSteps(interactiveSteps, operatorsById, draft?.graph),
    [draft?.graph, interactiveSteps, operatorsById],
  );

  const reload = useCallback(async (options?: { signal?: AbortSignal }) => {
    setLoading(true);
    setLoadError(null);
    try {
      const [pipelineList, serverList, operatorList, cameras] = await Promise.all([
        listPipelines({ signal: options?.signal }),
        listProcessingServers({ signal: options?.signal }),
        listPipelineOperators({ signal: options?.signal }),
        listCamerasIndex({ signal: options?.signal }).catch((err) => {
          if (isAbortError(err)) throw err;
          return { cameras: [] };
        }),
      ]);
      if (options?.signal?.aborted) return;
      setPipelines(sortPipelinesForDisplay(pipelineList));
      setServers(serverList);
      setOperators(operatorList);
      setCamerasIndex(cameras);
    } catch (err: any) {
      if (options?.signal?.aborted || isAbortError(err)) return;
      setLoadError(String(err?.message ?? err));
    } finally {
      if (options?.signal?.aborted) return;
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    void reload({ signal: controller.signal });
    return () => {
      controller.abort();
    };
  }, [reload]);

  useEffect(() => {
    if (selectedIsImplicitPipeline) setShowGeneratedPipelines(true);
  }, [selectedIsImplicitPipeline]);

  useEffect(() => {
    if (typeof window === "undefined") return;
    let mql: MediaQueryList | null = null;
    try {
      mql = window.matchMedia("(max-width: 960px)");
    } catch {
      return;
    }

    const apply = () => setCompactLayout(Boolean(mql?.matches));
    apply();
    mql.addEventListener("change", apply);
    return () => mql?.removeEventListener("change", apply);
  }, []);

  useEffect(() => {
    setSidebarOpen(!compactLayout);
  }, [compactLayout, isCatalog]);

  useEffect(() => {
    setError(null);
  }, [routePipelineName]);

  useEffect(() => {
    if (!compactLayout || !sidebarOpen) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") closeSidebar();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [compactLayout, sidebarOpen, closeSidebar]);

  useEffect(() => {
    if (!selected) {
      setDraft(null);
      setGraphText("");
      setPythonText("");
      setMode("interactive");
      setInteractiveSteps([]);
      setInteractiveWarning(null);
      setTopologyDirty(false);
      setTopologyValidationLoading(false);
      setTopologyValidationError(null);
      setTopologyValidationSuccessAt(null);
      return;
    }

    setDraft(selected);
    setGraphText(jsonPretty(selected.graph ?? emptyGraph()));
    setPythonText(String(selected.python_source ?? ""));
    setMode((selected.editor_mode as EditorMode) ?? "interactive");
    setTopologyDirty(false);
    setTopologyValidationLoading(false);
    setTopologyValidationError(null);
    setTopologyValidationSuccessAt(null);
    setTelemetryFieldInspector(null);

    const loaded = buildInteractiveStepsFromGraph(selected.graph, operatorsById);
    setInteractiveSteps(loaded.steps);
    setInteractiveWarning(loaded.warning);
  }, [selected, operatorsById]);

  useEffect(() => {
    if (mode !== "interactive") return;
    if (selected?.editor_mode && selected.editor_mode !== "interactive") return;
    if (interactiveWarning) return;
    if (!interactiveGraph.graph) return;
    setGraphText(jsonPretty(interactiveGraph.graph));
  }, [interactiveWarning, mode, interactiveGraph.graph, selected?.editor_mode]);

  const resetSelectedServerStatus = useCallback(() => {
    setSelectedServerStatus(null);
  }, []);
  const loadSelectedServerStatus = useCallback(
    async (signal: AbortSignal) => {
      const status = await getProcessingServerStatus(normalizeServerId(draft?.processing_server_id), { signal });
      setSelectedServerStatus(status);
    },
    [draft?.name, draft?.processing_server_id],
  );
  const setSelectedServerStatusError = useCallback((err: unknown) => {
    setSelectedServerStatus({ ok: false, error: String((err as any)?.message ?? err) });
  }, []);
  usePollingEffect({
    active: Boolean(draft),
    reset: resetSelectedServerStatus,
    setLoading: setSelectedServerStatusLoading,
    load: loadSelectedServerStatus,
    onError: setSelectedServerStatusError,
  });

  const resetRuntimeGraphInfo = useCallback(() => {
    setRuntimeGraphInfo(null);
    setRuntimeGraphInfoError(null);
  }, []);
  const loadRuntimeGraphInfo = useCallback(
    async (signal: AbortSignal) => {
      const info = await getPipelineRuntimeGraphInfo({ signal });
      setRuntimeGraphInfo(info);
      setRuntimeGraphInfoError(null);
    },
    [draft?.name],
  );
  const setRuntimeGraphInfoLoadError = useCallback((err: unknown) => {
    setRuntimeGraphInfo(null);
    setRuntimeGraphInfoError(String((err as any)?.message ?? err));
  }, []);
  usePollingEffect({
    active: Boolean(draft),
    reset: resetRuntimeGraphInfo,
    setLoading: setRuntimeGraphInfoLoading,
    load: loadRuntimeGraphInfo,
    onError: setRuntimeGraphInfoLoadError,
  });

  const isPythonLocked = Boolean(draft && draft.editor_mode === "python");
  const isDraftReadOnly = Boolean(draft && isImplicitPipeline(draft));
  const selectedServerIssues = useMemo(() => {
    if (!selectedServerStatus?.ok) return [];
    return filterProcessingRuntimeIssuesForPipeline(
      extractProcessingRuntimeNodeIssues(selectedServerStatus),
      draft?.name ?? "",
    );
  }, [draft?.name, selectedServerStatus]);
  const selectedRuntimeGraphInfo = useMemo<GraphRuntimeInfo | null>(() => {
    if (!draft) return null;
    return projectRuntimeGraphInfoForPipeline(runtimeGraphInfo?.graphs ?? [], draft.name);
  }, [draft?.name, runtimeGraphInfo]);
  const executionObservation = useMemo(() => {
    if (!selected || normalizeServerId(selected.processing_server_id) !== "local"
      || !runtimeGraphInfo?.execution_observations || runtimeGraphInfo.status.error) return null;
    const observations = runtimeGraphInfo.execution_observations;
    if (Object.prototype.hasOwnProperty.call(observations, selected.name)) return observations[selected.name];
    // An absent local pipeline has not started. Legacy/failed reads above
    // cannot establish this, and remote continuity remains unverified.
    return typeof runtimeGraphInfo.status.running === "boolean"
      ? { state: "not_running" as const, last_received_at: null, last_completed_at: null } : null;
  }, [selected, runtimeGraphInfo]);
  const topologyRuntimeStatus = useMemo(() => {
    const generatedAt = Number(selectedRuntimeGraphInfo?.generated_at ?? 0);
    const stale = Boolean(
      selectedRuntimeGraphInfo &&
        Number.isFinite(generatedAt) &&
        generatedAt > 0 &&
        Date.now() / 1000 - generatedAt > 15,
    );
    return {
      loading: runtimeGraphInfoLoading,
      error: runtimeGraphInfoError,
      stale,
    };
  }, [runtimeGraphInfoError, runtimeGraphInfoLoading, selectedRuntimeGraphInfo]);
  const topologyGraph = useMemo(() => {
    if (!draft) return null;
    if (mode === "json") {
      const parsed = safeJsonParse(graphText);
      return parsed.ok ? parsed.data : null;
    }
    if (mode === "interactive" && !interactiveWarning && interactiveGraph.graph) return interactiveGraph.graph;
    return draft.graph;
  }, [draft, graphText, interactiveGraph.graph, interactiveWarning, mode]);
  const reviewingFlow = Boolean(query.get("review") === "1" && draft && !isDraftReadOnly && !isPythonLocked
    && routePipelineName === draft.name && editingFlow !== draft.name && reviewPanels.some(panel => panel.supports(draft.graph)));
  const reviewGraph = reviewingFlow ? draft?.graph : topologyGraph;
  const activationError = draft && runtimeGraphInfo?.status?.activation_errors?.[draft.name];
  const savedServer = normalizeServerId(selected?.processing_server_id);
  const runtimeServers = runtimeGraphInfo?.status?.servers;
  const remote = savedServer !== "local" && Array.isArray(runtimeServers)
    ? runtimeServers.find(server => server?.id === savedServer) : undefined;
  const affected = remote?.affected_pipelines;
  const remoteIssue = selected && (!affected?.length || affected.includes(selected.name))
    ? remote?.configuration_issue : null;
  const executionMessage = activationError ? "core.ui.pipelines.execution_blocked"
    : remoteIssue ? remoteIssueMessages[remoteIssue] ?? remoteIssueMessages.unconfirmed
    : executionObservation ? `core.ui.pipelines.execution.${executionObservation.state}` : "core.ui.pipelines.execution_unknown";
  const unavailableSource = activationError === "automatic_source_unavailable";
  const pipelineIngestNotices = useMemo(() => {
    if (!draft) return [];
    const pipelineServerId = normalizeServerId(draft.processing_server_id);
    const pipelineServerLabel = processingServerLabel(pipelineServerId, servers);
    const camerasById = new Map(camerasIndex.cameras.map((camera) => [String(camera.id || "").trim(), camera]));
    return cameraSourceRefsFromPipelineGraph(draft.graph)
      .map(({ cameraId, sourceId }) => {
        const camera = camerasById.get(cameraId);
        const source =
          (camera?.sources || []).find((item) => String(item.id || "").trim() === sourceId) ??
          (camera?.sources || []).find((item) => Boolean(item.is_default)) ??
          camera?.sources?.[0];
        const ingest = source?.ingest;
        const mode = ingest?.mode === "runtime_local" || ingest?.mode === "direct" ? ingest.mode : "centralized";
        const sourceLabel = source?.name ? ` / ${source.name}` : "";
        const cameraLabel = `${camera?.name || cameraId}${sourceLabel}`;
        if (mode === "direct") {
          return t(
            "core.ui.pipelines.ingest.direct",
            { camera: cameraLabel },
            `This flow will open a direct connection to the camera source for ${cameraLabel}.`,
          );
        }
        if (mode === "runtime_local") return "";
        const ingestHost = normalizeServerId(ingest?.host_server_id);
        if (ingestHost === pipelineServerId) return "";
        const ingestHostLabel = processingServerLabel(ingestHost, servers);
        return t(
          "core.ui.pipelines.ingest.centralizer_mismatch",
          { pipelineHost: pipelineServerLabel, camera: cameraLabel, ingestHost: ingestHostLabel },
          `This pipeline runs on ${pipelineServerLabel} and will read camera ${cameraLabel} through ingest on ${ingestHostLabel}.`,
        );
      })
      .filter(Boolean);
  }, [camerasIndex.cameras, draft, servers, t]);

  const resolveGraphFromActiveMode = (): { ok: true; graph: Record<string, unknown> } | { ok: false; message: string } => {
    if (!draft) return { ok: false, message: t("core.ui.pipelines.error.no_selection") };

    if (mode === "interactive") {
      if (interactiveWarning && isRecord(draft.graph)) {
        // The topology editor preserves branching graphs; only the legacy step builder is linear.
        return { ok: true, graph: draft.graph };
      }
      if (!interactiveGraph.graph) {
        return { ok: false, message: interactiveGraph.error || t("core.ui.pipelines.editor.error.interactive_graph_invalid") };
      }
      return { ok: true, graph: interactiveGraph.graph };
    }

    if (mode === "json") {
      const parsed = safeJsonParse(graphText);
      if (!parsed.ok) {
        return {
          ok: false,
          message: t(
            "core.ui.pipelines.editor.error.invalid_graph_json",
            { error: parsed.error },
            `Invalid graph JSON: ${parsed.error}`,
          ),
        };
      }
      if (!isRecord(parsed.data)) {
        return { ok: false, message: t("core.ui.pipelines.editor.error.graph_json_object") };
      }
      return { ok: true, graph: parsed.data };
    }

    // Python mode compiles to graph on save/compile. Keep the latest JSON around for reference.
    const parsed = safeJsonParse(graphText);
    if (parsed.ok && isRecord(parsed.data)) return { ok: true, graph: parsed.data };
    const graph = isRecord(draft.graph) ? draft.graph : emptyGraph();
    return { ok: true, graph };
  };

  const applyTopologyGraphChange = useCallback((nextGraph: Record<string, unknown>) => {
    setMode("json");
    setGraphText(jsonPretty(nextGraph));
    setTopologyDirty(true);
    setTopologyValidationError(null);
    setTopologyValidationSuccessAt(null);
    setError(null);
  }, []);

  const discardTopologyChanges = useCallback(() => {
    if (!draft) return;
    setGraphText(jsonPretty(draft.graph ?? emptyGraph()));
    setMode((draft.editor_mode as EditorMode) ?? "interactive");
    setTopologyDirty(false);
    setTopologyValidationError(null);
    setTopologyValidationSuccessAt(null);
    setError(null);
  }, [draft]);

  const validateResolvedGraph = async (
    graph: Record<string, unknown>, compiledAlerts?: PipelineAlert[], allowDisabledDraft = false, candidate = draft,
  ): Promise<{ ok: true; diagnosticError?: string } | { ok: false; message: string }> => {
    if (!candidate) return { ok: false, message: t("core.ui.pipelines.error.no_selection") };

    setTopologyValidationLoading(true);
    setTopologyValidationError(null);
    setTopologyValidationSuccessAt(null);
    try {
      const output = compiledAlerts === undefined ? await compilePipeline({ ...candidate, graph }, { signal: AbortSignal.timeout(30_000) }) : { alerts: compiledAlerts };
      const nextAlerts = Array.isArray(output.alerts) ? output.alerts : [];
      setRecommendations(nextAlerts);
      setRecommendationsError(null);
      const blocking = nextAlerts.find((alert) => alert.severity === "error" || alert.code === "operator_diagnostics_failed") ?? null;
      if (blocking) {
        const localized = localizePipelineAlert(blocking, t);
        const message = localized.message || blocking.message || blocking.code;
        setTopologyValidationError(message);
        setTopologyValidationSuccessAt(null);
        if (allowDisabledDraft && candidate.enabled === false) return { ok: true, diagnosticError: message };
        return { ok: false, message };
      }
      setTopologyValidationSuccessAt(Date.now());
      return { ok: true };
    } catch (err: any) {
      const message = String(err?.message ?? err);
      setTopologyValidationError(message);
      setTopologyValidationSuccessAt(null);
      setRecommendationsError(message);
      return { ok: false, message };
    } finally {
      setTopologyValidationLoading(false);
    }
  };

  const validateActiveGraph = async (): Promise<{ ok: true } | { ok: false; message: string }> => {
    const resolved = resolveGraphFromActiveMode();
    if (!resolved.ok) {
      setTopologyValidationError(resolved.message);
      return { ok: false, message: resolved.message };
    }
    return validateResolvedGraph(resolved.graph);
  };

  const draftProcessingServerId = draft?.processing_server_id?.trim() || "local";
  useEffect(() => {
    const onArtifactUpdated = (event: Event) => {
      if ((event as CustomEvent<string>).detail === draftProcessingServerId) {
        setModelArtifactRevision(revision => revision + 1);
      }
    };
    window.addEventListener(visionModelArtifactUpdatedEvent, onArtifactUpdated);
    return () => window.removeEventListener(visionModelArtifactUpdatedEvent, onArtifactUpdated);
  }, [draftProcessingServerId]);

  useEffect(() => {
    if (!draft) {
      setRecommendations([]);
      setRecommendationsError(null);
      setRecommendationsLoading(false);
      return;
    }

    let cancelled = false;
    const controller = new AbortController();
    setRecommendationsLoading(true);
    setRecommendationsError(null);

    const handle = window.setTimeout(() => {
      const run = async () => {
        try {
          let output: { alerts?: PipelineAlert[] };
          if (mode === "python") {
            if (!pythonText.trim()) {
              setRecommendations([]);
              setRecommendationsError(null);
              return;
            }
            output = await compilePipelinePython(
              {
                ...draft,
                editor_mode: "python",
                python_source: pythonText,
              },
              { signal: controller.signal },
            );
          } else {
            const resolved =
              mode === "interactive" && interactiveWarning && isRecord(draft.graph)
                ? { ok: true as const, graph: draft.graph }
                : resolveGraphFromActiveMode();
            if (!resolved.ok) {
              if (cancelled) return;
              setRecommendations([]);
              setRecommendationsError(resolved.message);
              return;
            }
            output = await compilePipeline(
              { ...draft, graph: resolved.graph },
              { signal: controller.signal },
            );
          }
          if (cancelled) return;
          const nextAlerts = Array.isArray(output.alerts) ? output.alerts : [];
          setRecommendations(nextAlerts);
          setRecommendationsError(null);
          const blocking = nextAlerts.find((alert) => alert.severity === "error" || alert.code === "operator_diagnostics_failed") ?? null;
          if (blocking) {
            const localized = localizePipelineAlert(blocking, t);
            setTopologyValidationError(localized.message || blocking.message || blocking.code);
            setTopologyValidationSuccessAt(null);
          } else {
            setTopologyValidationError(null);
            setTopologyValidationSuccessAt(Date.now());
          }
        } catch (err: any) {
          if (cancelled || isAbortError(err)) return;
          setRecommendations([]);
          setRecommendationsError(String(err?.message ?? err));
          setTopologyValidationError(String(err?.message ?? err));
          setTopologyValidationSuccessAt(null);
        } finally {
          if (cancelled) return;
          setRecommendationsLoading(false);
        }
      };

      void run();
    }, 450);

    return () => {
      cancelled = true;
      window.clearTimeout(handle);
      controller.abort();
    };
  }, [draft, mode, interactiveGraph.graph, graphText, interactiveWarning, pythonText, modelArtifactRevision]);

  useEffect(() => {
    if (!draft) {
      setPipelineStats(null);
      return;
    }

    let cancelled = false;
    setPipelineStats(null);

    getPipelineStats(draft.name)
      .then((stats) => {
        if (cancelled) return;
        setPipelineStats(stats);
      })
      .catch(() => {
        if (cancelled) return;
        setPipelineStats(null);
      });

    return () => {
      cancelled = true;
    };
  }, [draft?.name]);

  const stepOutputsByNodeId = useMemo(() => {
    if (!pipelineStats || typeof pipelineStats !== "object") return null;
    const raw = (pipelineStats as any).node_outputs;
    if (!raw || typeof raw !== "object") return null;
    return raw as Record<string, number>;
  }, [pipelineStats]);

  const pipelineStorageLimitBytes = useMemo(() => {
    if (!isRecord(topologyGraph) || !isRecord(topologyGraph.limits)) return null;
    const value = Number(topologyGraph.limits.storage_max_bytes ?? 0);
    if (!Number.isFinite(value) || value <= 0) return null;
    return Math.round(value);
  }, [topologyGraph]);

  const updatePipelineStorageLimitBytes = useCallback((value: number | null) => {
    if (!isRecord(topologyGraph)) return;
    const graph = { ...topologyGraph };
    const limits = isRecord(graph.limits) ? { ...graph.limits } : {};
    if (value && Number.isFinite(value) && value > 0) {
      limits.storage_max_bytes = Math.round(value);
    } else {
      delete limits.storage_max_bytes;
    }
    if (Object.keys(limits).length > 0) {
      graph.limits = limits;
    } else {
      delete graph.limits;
    }
    if (mode === "json") {
      applyTopologyGraphChange(graph);
    } else {
      setDraft((prev) => prev ? { ...prev, graph } : prev);
    }
  }, [applyTopologyGraphChange, mode, topologyGraph]);

  const openTelemetryFieldInspector = useCallback((request: TelemetryFieldInspectorRequest) => {
    setTelemetryFieldInspector(request);
  }, []);

  const resetTelemetryAndStats = useCallback(async () => {
    const name = draft?.name ?? null;
    if (!name) return;
    setTelemetryResetting(true);
    setError(null);
    try {
      const stats = await resetPipelineStats(name);
      setPipelineStats(stats);
      setTelemetryResetNonce((prev) => prev + 1);
    } catch (err: any) {
      setError(String(err?.message ?? err));
    } finally {
      setTelemetryResetting(false);
    }
  }, [draft?.name]);

  const applyTelemetryFieldValue = useCallback(
    async (value: number) => {
      const target = telemetryFieldInspector;
      if (!target) return;
      const nextValue = Number.isFinite(value) ? value : 0;
      if (isRecord(topologyGraph)) {
        const nodes = Array.isArray((topologyGraph as any).nodes) ? ((topologyGraph as any).nodes as unknown[]) : [];
        const rawNode = nodes.find((item) => isRecord(item) && String(item.id || "").trim() === target.nodeId);
        const currentConfig = isRecord((rawNode as any)?.config) ? { ...((rawNode as any).config as Record<string, unknown>) } : {};
        currentConfig[target.configKey] = nextValue;
        const result = updateTopologyGraphNodeConfig(topologyGraph, target.nodeId, currentConfig);
        if (result.ok) applyTopologyGraphChange(result.graph);
        else setError(result.message);
        setTelemetryFieldInspector((prev) => (prev ? { ...prev, value: nextValue } : prev));
        return;
      }
      setInteractiveSteps((prev) =>
        prev.map((step) => {
          if (step.uid !== target.stepUid) return step;
          const parsed = safeJsonParse(step.configText || "{}");
          const base = parsed.ok && isRecord(parsed.data) ? { ...(parsed.data as Record<string, unknown>) } : {};
          base[target.configKey] = nextValue;
          return { ...step, configText: jsonPretty(base) };
        }),
      );
      setTelemetryFieldInspector((prev) => (prev ? { ...prev, value: nextValue } : prev));
    },
    [applyTopologyGraphChange, telemetryFieldInspector, topologyGraph],
  );

  const handleCreate = async (camera?: CamerasIndexResponse["cameras"][number]) => {
    if (saving || loading || loadError) return;
    const name = camera ? t("core.ui.pipelines.recipe_name.vision.observe_human_motion") + " · " + (camera.name || camera.id) : createName.trim();
    if (!name) return;
    setError(null);
    try {
      setSaving(true);
      const pipeline = defaultPipeline(newPipelineIdentifier());
      if (camera) {
        const source = operatorsById["camera.source"];
        if (!source) throw new Error(t("core.ui.pipelines.human_motion.source_unavailable"));
        const enabledSources = camera.sources?.filter(item => item.enabled !== false && (!item.kind || item.kind === "video")) ?? [];
        const selectedSource = enabledSources.find(item => item.is_default) ?? enabledSources[0];
        const step = createInteractiveStep(source.id, { ...source.defaults, camera_id: camera.id,
          source_id: selectedSource?.id ?? "", rtsp_url: "", username: "", password: "" }, new Set<string>());
        const result = buildGraphFromInteractiveSteps([step], operatorsById, pipeline.graph);
        if (!result.graph || result.error) throw new Error(result.error || t("core.ui.pipelines.human_motion.source_unavailable"));
        pipeline.graph = result.graph;
      }
      const created = await createPipeline({ ...pipeline, display_name: name });
      setCameraDraft(camera ? { name: created.name, composition: query.get("composition_id") || undefined } : undefined);
      setPipelines((prev) => sortPipelinesForDisplay([...prev, created]));
      openPipeline(created.name);
      if (compactLayout) closeSidebar();
      setCreateName("");
    } catch (err: any) {
      setError(String(err?.message ?? err));
    } finally { setSaving(false); }
  };

  const handleSave = async (enabled?: boolean) => {
    if (!draft || saving || preparingHumanMotion) return;
    if (isDraftReadOnly) {
      setError(t("core.ui.pipelines.read_only.error", {}, "System flows are read-only here."));
      return;
    }
    setSaving(true);
    try {
      setError(null);

      let updated: Pipeline;
      let diagnosticError: string | null = null;

      if (enabled !== undefined) {
        if (!reviewingFlow || !isRecord(draft.graph)) return;
        // Review and toggle the exact saved graph, independent of visual editor conversion.
        updated = { ...draft, enabled };
        if (enabled) {
          const validation = await validateResolvedGraph(draft.graph, undefined, false, updated);
          if (!validation.ok) {
            setError(validation.message);
            return;
          }
        }
      } else if (mode === "python") {
        if (!pythonText.trim()) {
          setError(t("core.ui.pipelines.editor.error.python_source_required"));
          return;
        }
        try {
          const compiled = await compilePipelinePython({
            ...draft,
            editor_mode: "python",
            python_source: pythonText,
          }, { signal: AbortSignal.timeout(30_000) });
          const validation = await validateResolvedGraph(compiled.graph, compiled.alerts ?? [], true);
          if (!validation.ok) {
            setError(validation.message);
            return;
          }
          diagnosticError = validation.diagnosticError ?? null;
          setGraphText(jsonPretty(compiled.graph ?? emptyGraph()));
          updated = {
            ...draft,
            graph: compiled.graph,
            editor_mode: "python",
            python_source: pythonText,
          };
        } catch (err: any) {
          setError(String(err?.message ?? err));
          return;
        }
      } else {
        const resolved = resolveGraphFromActiveMode();
        if (!resolved.ok) {
          setError(resolved.message);
          return;
        }
        const validation = await validateResolvedGraph(resolved.graph, undefined, true);
        if (!validation.ok) {
          setError(validation.message);
          return;
        }
        diagnosticError = validation.diagnosticError ?? null;
        updated = {
          ...draft,
          graph: resolved.graph,
          editor_mode: mode,
          python_source: draft.python_source ?? "",
        };
      }

      try {
        const saved = await putPipeline(draft.name, updated).catch(async error => {
          if (enabled === undefined || error?.message === "pipeline_revision_conflict" || error?.message === "pipeline_revision_required") throw error;
          const actual = await getPipeline(updated.name).catch(() => null);
          if (actual?.enabled === enabled && actual.revision !== draft.revision) return actual;
          throw error;
        });
        setPipelines((prev) =>
          sortPipelinesForDisplay(prev.map((pipeline) => (pipeline.name === saved.name ? saved : pipeline))),
        );
        setDraft(saved);
        setConflictDraft(null);
        setGraphText(jsonPretty(saved.graph ?? emptyGraph()));
        setTopologyDirty(false);
        setTopologyValidationError(diagnosticError);
        setTopologyValidationSuccessAt(diagnosticError ? null : Date.now());
      } catch (err: any) {
        if (err?.message === "pipeline_revision_conflict" || err?.message === "pipeline_revision_required") {
          setConflictDraft(updated);
          setError(t("core.ui.pipelines.save_conflict"));
        } else setError(String(err?.message ?? err));
      }
    } finally { setSaving(false); }
  };

  const handleDuplicate = useCallback(
    async (newName: string) => {
      if (!draft) return;
      if (isImplicitPipeline(draft)) return;
      const created = await duplicatePipeline(draft.name, newPipelineIdentifier(), newName);
      setPipelines((prev) => sortPipelinesForDisplay([...prev, created]));
      openPipeline(created.name);
      if (compactLayout) closeSidebar();
    },
    [draft, compactLayout, closeSidebar, openPipeline],
  );

  const handleDelete = async () => {
    if (!draft || saving) return;
    if (isDraftReadOnly) {
      setError(t("core.ui.pipelines.read_only.error", {}, "System flows are read-only here."));
      return;
    }
    if (!confirm(t("core.ui.pipelines.confirm_delete", { name: draft.display_name || draft.name }))) return;
    setError(null);
    try {
      setSaving(true);
      await deletePipeline(draft.name);
      setPipelines((prev) => prev.filter((pipeline) => pipeline.name !== draft.name));
      if (getPreviousPathname() === PIPELINES_BASE_PATH) window.history.back();
      else replace(PIPELINES_BASE_PATH);
    } catch (err: any) {
      setError(String(err?.message ?? err));
    } finally {
      setSaving(false);
    }
  };

  const createControl = (
    <form className="pipelinesCreate" onSubmit={event => {
      event.preventDefault();
      void handleCreate();
    }}>
      <input
        className="pipelinesInput"
        id="pipeline-create-name"
        data-flow-action="create"
        name="pipeline_create_name"
        aria-label={t("core.ui.pipelines.create.placeholder_name")}
        placeholder={t("core.ui.pipelines.create.placeholder_name")}
        value={createName}
        maxLength={160}
        onChange={event => setCreateName(event.target.value)}
      />
      <button className="pillButton pillButtonPrimary" type="submit" disabled={!createName.trim() || loading || Boolean(loadError) || saving}>
        <i className="fa-solid fa-plus" aria-hidden="true" />
        {t("core.ui.pipelines.create.button")}
      </button>
    </form>
  );

  const renderPipelineListItem = (pipeline: Pipeline): React.ReactElement => {
    const implicit = isImplicitPipeline(pipeline);
    const metaParts = [
      pipeline.enabled === false ? t("core.ui.pipelines.status.disabled") : t("core.ui.pipelines.status.enabled"),
      pipeline.processing_server_id ?? "local",
      implicit ? t("core.ui.pipelines.status.read_only", {}, "read-only") : "",
    ].filter(Boolean);
    return (
      <button
        key={pipeline.name}
        type="button"
        className={[
          "pipelinesListItem",
          routePipelineName === pipeline.name ? "isActive" : "",
          implicit ? "isReadOnly" : "",
        ]
          .filter(Boolean)
          .join(" ")}
        onClick={() => {
          openPipeline(pipeline.name);
          if (compactLayout) closeSidebar();
        }}
      >
        <div className="pipelinesListItemName">{pipeline.display_name || pipeline.name}</div>
        <div className="pipelinesListItemMeta">{metaParts.join(" · ")}</div>
      </button>
    );
  };

  return (
    <div className="pipelinesRoot screenRoot" ref={element => { if (element) element.inert = saving; }} aria-busy={saving}>
      <div className="pipelinesTopbar">
        <button className="iconButton" type="button" onClick={backToPanel} aria-label={returnPanel ? text("Voltar à câmera", "Back to camera") : t("core.actions.back", {}, "Back")}>
          <i className="fa-solid fa-arrow-left" aria-hidden="true" />
        </button>
        <div className="pipelinesTitle">{t("core.ui.pipelines.title")}</div>
        <div className="pipelinesTopbarRight">
          {isCatalog ? (
            onOpenProcessingServers && (
              <button className="pillButton pipelineCatalogServers" type="button" onClick={() => onOpenProcessingServers()}
                title={t("core.ui.pipelines.sidebar.processing_servers.manage")}
                aria-label={t("core.ui.pipelines.sidebar.processing_servers.manage")}>
                <i className="fa-solid fa-server" aria-hidden="true" />
                <span>{t("core.ui.pipelines.sidebar.processing_servers.manage")}</span>
              </button>
            )
          ) : draft && !reviewingFlow ? (
            <div className="pipelinesFlag">{draft.display_name || draft.name}</div>
          ) : null}
          {compactLayout && !isCatalog && !reviewingFlow ? (
            <button
              ref={sidebarToggleRef}
              className={["iconButton", sidebarOpen ? "isActive" : ""].filter(Boolean).join(" ")}
              type="button"
              onClick={() => sidebarOpen ? closeSidebar() : setSidebarOpen(true)}
              aria-expanded={sidebarOpen}
              aria-controls="pipeline-list"
              aria-label={t("core.ui.pipelines.aria.toggle_list")}
              title={t("core.ui.pipelines.aria.toggle_list")}
            >
              <i className="fa-solid fa-list" aria-hidden="true" />
            </button>
          ) : null}
        </div>
      </div>

      <div
        className={[
          "pipelinesBody",
          isCatalog || reviewingFlow ? "pipelinesBodyAggregate" : "",
          compactLayout ? "isCompact" : "",
          compactLayout && sidebarOpen && !isCatalog ? "isSidebarOpen" : "",
        ]
          .filter(Boolean)
          .join(" ")}
      >
        {compactLayout && sidebarOpen && !isCatalog ? (
          <button
            className="pipelinesSidebarBackdrop"
            type="button"
            aria-label={t("core.ui.pipelines.aria.close_list")}
            tabIndex={-1}
            onClick={closeSidebar}
          />
        ) : null}
        {!isCatalog && !reviewingFlow && <div className="pipelinesSidebar" id="pipeline-list">
          <div className="pipelinesSidebarHeader">
            <div className="pipelinesSidebarTitle">{t("core.ui.pipelines.title")}</div>
          </div>

          {createControl}

          <div className="pipelinesList">
            {explicitPipelines.map(renderPipelineListItem)}
            {implicitPipelines.length > 0 ? (
              <>
                <button
                  className="pipelinesListSeparator pipelinesListDisclosure"
                  type="button"
                  onClick={() => setShowGeneratedPipelines((prev) => !prev)}
                  aria-expanded={showGeneratedPipelines}
                  aria-controls="pipelines-generated-list"
                  title={
                    showGeneratedPipelines
                      ? t("core.ui.pipelines.generated.hide", {}, "Hide system flows")
                      : t("core.ui.pipelines.generated.show", {}, "Show system flows")
                  }
                >
                  <span className="pipelinesListDisclosureLabel">
                    {t("core.ui.pipelines.generated.separator", {}, "System flows")}
                  </span>
                  <i className={`fa-solid ${showGeneratedPipelines ? "fa-chevron-up" : "fa-chevron-down"}`} aria-hidden="true" />
                </button>
                {showGeneratedPipelines ? (
                  <div id="pipelines-generated-list" className="pipelinesGeneratedList">
                    {implicitPipelines.map(renderPipelineListItem)}
                  </div>
                ) : null}
              </>
            ) : null}
          </div>

          <div className="pipelinesSidebarFooter">
            <div className="pipelinesSidebarTitle">{t("core.ui.pipelines.sidebar.processing_servers.title")}</div>
            <div className="pipelinesHint">{t("core.ui.pipelines.sidebar.processing_servers.desc")}</div>
            {onOpenProcessingServers ? (
              <button className="pillButton" type="button" onClick={() => onOpenProcessingServers()}>
                <i className="fa-solid fa-server" aria-hidden="true" />
                {t("core.ui.pipelines.sidebar.processing_servers.manage")}
              </button>
            ) : null}
          </div>
        </div>}

        <div key={isCatalog ? "catalog" : "editor"} className={["pipelinesEditor", isCatalog ? "pipelinesEditorAggregate isCatalog" : ""].filter(Boolean).join(" ")}>
          {loading ? (
            <div className="pipelinesHint" role="status">{t("core.ui.loading")}</div>
          ) : loadError ? (
            <div className="card cardDanger" role="alert">
              <div className="cardBody">{loadError}</div>
              <button type="button" className="pillButton" onClick={() => void reload()}>{t("core.actions.retry")}</button>
            </div>
          ) : isCatalog ? (
            <>
              {error && (
                <div className="card cardDanger" role="alert">
                  <div className="cardBody">{error}</div>
                </div>
              )}
              {requestedCamera && <button type="button" className="pillButton" disabled={saving}
                onClick={() => void handleCreate(requestedCamera)}>{t("core.ui.pipelines.human_motion.create_camera_flow", { camera: requestedCamera.name || requestedCamera.id })}</button>}
              <PipelineCatalog rows={catalogRows} create={createControl} onOpen={openPipeline} onOpenMetrics={onOpenMetrics} />
            </>
          ) : error && !draft ? (
            <div className="card cardDanger">
              <div className="cardBody">{error}</div>
            </div>
          ) : !draft ? (
            <div className="card">
              <div className="cardBody">{t("core.ui.pipelines.empty")}</div>
            </div>
          ) : (
            <div className="pipelinesEditorInner" style={reviewingFlow ? { width: "100%", maxWidth: 800, marginInline: "auto", gap: 16 } : undefined}>
              {error ? (
                <div className="card cardDanger" role="alert">
                  <div className="cardBody">{error}</div>
                </div>
              ) : null}
              {conflictDraft?.name === draft.name && <div className="card"><div className="cardBody">
                <details><summary>{t("core.ui.pipelines.conflict_draft")}</summary>
                  <textarea readOnly rows={8} className="input" aria-label={t("core.ui.pipelines.conflict_draft")}
                    value={jsonPretty(conflictDraft)} />
                </details>
                <button type="button" className="chipButton" onClick={async () => {
                  setSaving(true);
                  try {
                    const latest = await getPipeline(draft.name);
                    setPipelines(previous => previous.map(item => item.name === latest.name ? latest : item));
                    setError(null);
                  } catch (err: any) { setError(String(err?.message ?? err)); }
                  finally { setSaving(false); }
                }}>{t("core.ui.pipelines.conflict_reload")}</button>
              </div></div>}
              {reviewingFlow ? <div className="pipelinesEditorHeader">
                <div className="pipelinesEditorIdentity">
                  <div className="pipelinesEditorTitle">{draft.display_name || draft.name}</div>
                  <span className="pipelinesHint">{t(draft.enabled ? "core.ui.pipelines.status.enabled" : "core.ui.pipelines.status.disabled")}</span>
                </div>
                <div className="pipelinesEditorActions" style={{ flexWrap: "wrap" }}>
                  <button className="pillButton" type="button" onClick={() => setEditingFlow(draft.name)} disabled={saving}>
                    <i className="fa-solid fa-pen" aria-hidden="true" />{text("Editar fluxo", "Edit flow")}
                  </button>
                  <button className={draft.enabled ? "pillButton" : "pillButton pillButtonPrimary"} type="button"
                    data-testid={draft.enabled ? "pause-reviewed-flow" : "activate-reviewed-flow"}
                    onClick={() => void handleSave(!draft.enabled)} disabled={saving || Boolean(conflictDraft) || preparingHumanMotion}>
                    <i className={draft.enabled ? "fa-solid fa-pause" : "fa-solid fa-play"} aria-hidden="true" />
                    {draft.enabled ? text("Pausar fluxo", "Pause flow") : text("Ativar fluxo", "Activate flow")}
                  </button>
                  {draft.enabled && !activationError && Boolean(executionObservation?.last_completed_at) && <button
                    type="button" className="pillButton pillButtonPrimary" data-testid="view-flow-detections"
                    onClick={() => navigate(`/notifications/pipelines/${encodeURIComponent(draft.name)}?${query}`)}>
                    <i className="fa-regular fa-images" aria-hidden="true" />{text("Ver detecções", "View detections")}
                  </button>}
                </div>
              </div> : <div className="pipelinesEditorHeader">
                <div className="pipelinesEditorIdentity">
                  <div className="pipelinesEditorTitle">{draft.display_name || draft.name}</div>
                  <label className="pipelinesInlineToggle">
                    <input
                      id="pipeline-enabled"
                      name="pipeline_enabled"
                      type="checkbox"
                      checked={draft.enabled !== false}
                      disabled={isDraftReadOnly}
                      onChange={(event) => setDraft((prev) => (prev ? { ...prev, enabled: event.target.checked } : prev))}
                    />
                    <span>{t("core.ui.pipelines.form.enabled")}</span>
                  </label>
                </div>
                <div className="pipelinesEditorActions">
                  <PipelineInspectionPanel key={`inspection:${draft.name}`} initialPipeline={draft.name} />
                  <button
                    className="pillButton pillButtonPrimary"
                    type="button"
                    onClick={() => void handleSave()}
                    disabled={isDraftReadOnly || saving || preparingHumanMotion}
                    title={isDraftReadOnly ? t("core.ui.pipelines.read_only.error", {}, "System flows are read-only here.") : undefined}
                  >
                    <i className="fa-solid fa-floppy-disk" aria-hidden="true" />
                    {t(saving ? "core.ui.pipelines.saving" : "core.actions.save")}
                  </button>
                  <details
                    key={draft.name}
                    className="pipelinesMoreActions"
                    onKeyDown={(event) => {
                      if (event.key !== "Escape" || !event.currentTarget.open) return;
                      event.preventDefault();
                      event.currentTarget.open = false;
                      event.currentTarget.querySelector("summary")?.focus();
                    }}
                  >
                    <summary className="pillButton" onKeyDown={(event) => {
                      if (event.key === " ") event.stopPropagation();
                    }}>
                      <i className="fa-solid fa-ellipsis" aria-hidden="true" />
                      {t("core.ui.pipelines.actions.more")}
                    </summary>
                    <div className="pipelinesMoreActionsContent">
                      {!isDraftReadOnly && assistants.map(assistant => <button key={assistant.id} type="button" className="pillButton" onClick={() => navigate(`/settings?${new URLSearchParams({ panel: assistant.id, pipeline: draft.name })}`)}>{resolveLocalizedString(assistant.name)}</button>)}
                      <button
                        className="pillButton"
                        type="button"
                        onClick={() => setDuplicateOpen(true)}
                        disabled={isDraftReadOnly}
                        title={isDraftReadOnly ? t("core.ui.pipelines.read_only.error", {}, "System flows are read-only here.") : undefined}
                      >
                        <i className="fa-solid fa-copy" aria-hidden="true" />
                        {t("core.ui.pipelines.actions.duplicate")}
                      </button>
                      <button
                        className="pillButton pillButtonDanger"
                        type="button"
                        onClick={() => void handleDelete()}
                        disabled={isDraftReadOnly}
                        title={isDraftReadOnly ? t("core.ui.pipelines.read_only.error", {}, "System flows are read-only here.") : undefined}
                      >
                        <i className="fa-solid fa-trash" aria-hidden="true" />
                        {t("core.actions.delete")}
                      </button>
                    </div>
                  </details>
                </div>
              </div>}

              {unavailableSource && <div className="pipelinesAlertRow isError" role="status">
                <span>{text("A fonte deste fluxo está suspensa. Escolha outra fonte ou crie um fluxo manual.", "This flow's source is suspended. Choose another source or create a manual flow.")}</span>
                <button type="button" className="chipButton" onClick={() => {
                  setEditingFlow(draft.name);
                  if (compactLayout) setSidebarOpen(true);
                  requestAnimationFrame(() => document.getElementById("pipeline-create-name")?.focus());
                }}>{text("Criar fluxo manual", "Create manual flow")}</button>
              </div>}
              {isDraftReadOnly ? (
                <div className="pipelinesAlertRow isInfo">
                  <div className="pipelinesAlertBadge">{t("core.ui.pipelines.read_only.badge", {}, "Read-only")}</div>
                  <div className="pipelinesAlertText">
                    <div className="pipelinesAlertMessage">
                      {t("core.ui.pipelines.read_only.message", {}, "This system flow is managed by its source. You can inspect it here.")}
                    </div>
                  </div>
                </div>
              ) : null}

              {recommendationsError ? (
                <div className="card cardDanger">
                  <div className="cardBody">{t("core.ui.pipelines.analysis.failed", { error: recommendationsError })}</div>
                </div>
              ) : null}

              {recommendations.length > 0 ? (
                <section className="pipelinesTopologyRecommendations" aria-label={t("core.ui.pipelines.recommendations.title")}>
                  <div className="pipelinesTopologyRecommendationsHeader">
                    <strong>{t("core.ui.pipelines.recommendations.title")}</strong>
                    <span>{recommendations.length}</span>
                  </div>
                  <div className="pipelinesAlerts">
                    {recommendations.map((alert, index) => {
                      const localizedAlert = localizePipelineAlert(alert, t);
                      return (
                        <div
                          key={`${alert.code}:${alert.node_id ?? ""}:${index}`}
                          className={[
                            "pipelinesAlertRow",
                            alert.severity === "error" ? "isError" : alert.severity === "warning" ? "isWarning" : "isInfo",
                          ]
                            .filter(Boolean)
                            .join(" ")}
                        >
                          <div className="pipelinesAlertBadge">{pipelineAlertSeverityLabel(alert.severity, t)}</div>
                          <div className="pipelinesAlertText">
                            <div className="pipelinesAlertMessage">{localizedAlert.message}</div>
                            {localizedAlert.suggestion ? <div className="pipelinesAlertSuggestion">{localizedAlert.suggestion}</div> : null}
                            {alert.node_id ? <div className="pipelinesHint">{t("core.ui.pipelines.recommendations.node", { node_id: alert.node_id })}</div> : null}
                            {alert.edge ? (
                              <details className="pipelinesRecommendationDetails">
                                <summary>{t("core.ui.pipelines.recommendations.edge_details", {}, "Edge details")}</summary>
                                <pre className="pipelinesPre">{JSON.stringify(alert.edge, null, 2)}</pre>
                              </details>
                            ) : null}
                          </div>
                        </div>
                      );
                    })}
                  </div>
                </section>
              ) : null}

              {selectedServerStatus && !selectedServerStatus.ok && !recommendations.some(alert => alert.code === "processing_server_unavailable") ? (
                <div className="pipelinesAlertRow isError">
                  <div className="pipelinesAlertBadge">{t("core.ui.processing_servers.status.offline")}</div>
                  <div className="pipelinesAlertText">
                    <div className="pipelinesAlertMessage">
                      {t("core.ui.pipelines.processing_server_status.unreachable", {
                        server: draft.processing_server_id ?? "local",
                      })}
                    </div>
                    {selectedServerStatus.error ? <div className="pipelinesAlertSuggestion">{selectedServerStatus.error}</div> : null}
                  </div>
                </div>
              ) : selectedServerIssues.length ? (
                <div className="pipelinesAlertRow isError">
                  <div className="pipelinesAlertBadge">{t("core.ui.processing_servers.runtime_issues.badge")}</div>
                  <div className="pipelinesAlertText">
                    <div className="pipelinesAlertMessage">
                      {t("core.ui.pipelines.processing_server_status.runtime_errors", {
                        server: draft.processing_server_id ?? "local",
                        count: selectedServerIssues.length,
                      })}
                    </div>
                    <div className="pipelinesAlertSuggestion">
                      {t("core.ui.processing_servers.runtime_issues.node", {
                        pipeline: selectedServerIssues[0].pipelineName || draft.name,
                        node: selectedServerIssues[0].nodeId,
                        count: selectedServerIssues[0].errorCount,
                      })}
                      {selectedServerIssues[0].lastError ? `: ${selectedServerIssues[0].lastError}` : ""}
                    </div>
                  </div>
                </div>
              ) : selectedServerStatusLoading && !reviewingFlow ? (
                <div className="pipelinesHint">{t("core.ui.pipelines.processing_server_status.checking")}</div>
              ) : null}

              {reviewPanels.filter(panel => panel.supports(reviewGraph)).map(panel => <React.Fragment key={panel.id}>{panel.render(reviewGraph)}</React.Fragment>)}
              {selected && <PipelineActivityHistory graph={selected.graph} name={selected.display_name || selected.name}
                panels={notificationDetailPanels} />}
              {selected && draft.enabled !== selected.enabled ? (
                <p className="pipelinesHint" role="status">{t(draft.enabled ? "core.ui.pipelines.activation_pending" : "core.ui.pipelines.deactivation_pending")}</p>
              ) : selected?.enabled ? <div className="pipelinesHint" data-testid="reviewed-flow-execution" data-state={activationError ? "blocked" : remoteIssue ?? executionObservation?.state ?? "unknown"} role="status" style={{ display: "grid", gap: 6 }}>
                <span style={{ display: "grid" }}>
                  {savedServer !== "local" && Object.values(remoteIssueMessages).map(key => (
                    <span key={key} aria-hidden="true" style={{ gridArea: "1 / 1", visibility: "hidden" }}>{t(key)}</span>
                  ))}
                  <span style={{ gridArea: "1 / 1" }}>{t(executionMessage)}</span>
                </span>
                {executionObservation?.last_completed_at ? <span>{t("core.ui.pipelines.last_processed")}{" "}
                  <time dateTime={new Date(executionObservation.last_completed_at * 1000).toISOString()}>{new Date(executionObservation.last_completed_at * 1000).toLocaleString(locale)}</time>
                </span> : executionObservation?.last_received_at ? <span>{t("core.ui.pipelines.last_received")}{" "}
                  <time dateTime={new Date(executionObservation.last_received_at * 1000).toISOString()}>{new Date(executionObservation.last_received_at * 1000).toLocaleString(locale)}</time>
                </span> : null}
              </div>
                : recommendations.some(alert => alert.severity === "error" || alert.code === "operator_diagnostics_failed")
                  ? <p className="pipelinesHint" role="status">{t("core.ui.pipelines.disabled_with_issues")}</p> : null}

              {!reviewingFlow && <details className="pipelinesAdvancedEditor" key={draft.name} open={editingFlow !== draft.name && reviewPanels.some(panel => panel.supports(topologyGraph)) ? undefined : true}>
                <summary onKeyDown={(event) => {
                  if (event.key === " ") event.stopPropagation();
                }}>{t("core.ui.pipelines.advanced_editor")}</summary>
                <div className="pipelinesAdvancedContent">
                  <div className="pipelinesConnectionControls">
                    {pipelineIngestNotices.map((message) => (
                      <div className="pipelinesAlertRow isInfo" key={message}>
                        <div className="pipelinesAlertBadge">{t("core.ui.pipelines.ingest.badge")}</div>
                        <div className="pipelinesAlertText">
                          <div className="pipelinesAlertMessage">{message}</div>
                        </div>
                      </div>
                    ))}
                    <label className="pipelinesControlField pipelinesProcessingServerField">
                      <span>{t("core.ui.pipelines.form.processing_server")}</span>
                      <div className="pipelinesControlRow">
                        <select
                          className="pipelinesSelect"
                          id="pipeline-processing-server"
                          name="processing_server_id"
                          value={draft.processing_server_id ?? "local"}
                          disabled={isDraftReadOnly}
                          onChange={(event) =>
                            setDraft((prev) => (prev ? { ...prev, processing_server_id: event.target.value } : prev))
                          }
                        >
                          {servers.map((server) => (
                            <option key={server.id} value={server.id}>
                              {server.id}
                            </option>
                          ))}
                        </select>
                      </div>
                    </label>
                  </div>
                  <div className="pipelinesEditorPanel">
                    <TopologyView
                      preparingHumanMotion={preparingHumanMotion}
                      setPreparingHumanMotion={setPreparingHumanMotion}
                      pipelineName={draft.name}
                      graph={topologyGraph}
                      graphText={graphText}
                      operatorsById={operatorsById}
                      camerasIndex={camerasIndex}
                      processingServerId={draft?.processing_server_id ?? "local"}
                      onOpenProcessingServers={onOpenProcessingServers && (() => onOpenProcessingServers(draft.processing_server_id || "local"))}
                      operatorPanels={operatorPanels}
                      onOpenTelemetryField={isDraftReadOnly ? undefined : openTelemetryFieldInspector}
                      alerts={recommendations}
                      runtimeInfo={selectedRuntimeGraphInfo}
                      runtimeStatus={topologyRuntimeStatus}
                      editable={!isDraftReadOnly && !isPythonLocked}
                      dirty={topologyDirty}
                      validationLoading={topologyValidationLoading || recommendationsLoading}
                      validationError={topologyValidationError}
                      validationSuccessAt={topologyValidationSuccessAt}
                      onChangeGraph={applyTopologyGraphChange}
                      onValidate={() => {
                        void validateActiveGraph();
                      }}
                      onDiscard={discardTopologyChanges}
                    />
                  </div>

                  <PipelineTelemetryOverviewCard
                    operators={operators}
                    pipelineName={draft?.name ?? null}
                    steps={interactiveSteps}
                    externalRefreshNonce={telemetryResetNonce}
                    resetting={telemetryResetting}
                    onReset={resetTelemetryAndStats}
                  />
                  <PipelineStorageCard
                    pipelineName={draft?.name ?? null}
                    limitBytes={pipelineStorageLimitBytes}
                    onUpdateLimitBytes={updatePipelineStorageLimitBytes}
                    steps={interactiveSteps}
                    readOnly={isDraftReadOnly}
                  />
                </div>
              </details>}
            </div>
            )}
        </div>
      </div>

      <PipelineTelemetryFieldModal
        open={Boolean(telemetryFieldInspector && draft && !isDraftReadOnly)}
        pipelineName={draft?.name ?? null}
        request={telemetryFieldInspector}
        refreshNonce={telemetryResetNonce}
        onClose={() => setTelemetryFieldInspector(null)}
        onApplyValue={(value) => void applyTelemetryFieldValue(value)}
      />

      <PipelineDuplicateModal
        open={duplicateOpen}
        pipeline={draft}
        existingNames={pipelines.map((pipeline) => pipeline.display_name || pipeline.name)}
        onClose={() => setDuplicateOpen(false)}
        onDuplicate={handleDuplicate}
      />

    </div>
  );
}
