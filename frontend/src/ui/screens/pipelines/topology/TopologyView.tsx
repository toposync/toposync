import type React from "react";
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import type { PipelineOperatorPanel } from "@toposync/plugin-api";
import { applyNodeChanges, Background, Controls, MiniMap, ReactFlow, useUpdateNodeInternals } from "@xyflow/react";
import type {
  Connection,
  EdgeChange,
  EdgeTypes,
  NodeChange,
  NodeTypes,
  OnNodeDrag,
  ReactFlowInstance,
  XYPosition,
} from "@xyflow/react";

import "@xyflow/react/dist/style.css";
import "./topology.css";

import type { CamerasIndexResponse, GraphRuntimeInfo, PipelineAlert, PipelineOperatorDefinition } from "../../../../util/api";
import { getComposition, getProcessingServerStatus } from "../../../../util/api";
import { i18n } from "../../../../util/i18n";
import { isRecord, buildGraphFromInteractiveSteps, buildInteractiveStepsFromGraph, createInteractiveStep, prettyOperatorDescription, prettyOperatorName } from "../utils";
import { PIPELINE_OPERATOR_RECIPES, type PipelineOperatorRecipeStep } from "../constants";
import { readTaskCatalog, readPalmModels, PalmModelControls, installPoseArtifact, type VisionModelCatalogItem } from "../editor/panels/VisionPanels";
import { selectHumanMotionModels } from "../editor/panels/visionCatalogSelection";
import type { SelectOption, TelemetryFieldInspectorRequest } from "../types";
import { useCameraContexts } from "../editor/useCameraContexts";
import {
  addTopologyGraphNodeContextual,
  connectTopologyGraphEdge,
  deleteTopologyGraphEdge,
  deleteTopologyGraphNode,
  insertTopologyGraphNodeOnEdge,
  updateTopologyGraphEdgePolicy,
  updateTopologyGraphNodeConfig,
  updateTopologyGraphNodePosition,
  updateTopologyGraphNodePositions,
  type TopologyAddNodeContext,
  type TopologyEdgePolicyPatch,
  type TopologyGraphEditResult,
} from "./topologyGraph";
import { layoutTopologyNodes } from "./topologyLayout";
import { buildTopologyModel } from "./topologyModel";
import { TopologyEdgeComponent } from "./TopologyEdge";
import { TopologyInspector } from "./TopologyInspector";
import { TopologyNodeComponent } from "./TopologyNode";
import type { TopologyEdge, TopologyNode, TopologyRuntimeStatus, TopologySelection } from "./topologyTypes";

const NODE_TYPES: NodeTypes = { topologyNode: TopologyNodeComponent };
const EDGE_TYPES: EdgeTypes = { topologyEdge: TopologyEdgeComponent };
const NODE_WIDTH = 232;
const NODE_HEIGHT = 112;
const EDGE_INSERT_THRESHOLD = 72;

type Props = {
  preparingHumanMotion: boolean;
  setPreparingHumanMotion: (value: boolean) => void;
  suggestHumanMotion?: boolean;
  cameraCompositionId?: string;
  pipelineName: string;
  graph: unknown;
  graphText: string;
  operatorsById: Record<string, PipelineOperatorDefinition>;
  camerasIndex: CamerasIndexResponse;
  processingServerId: string;
  onOpenProcessingServers?: () => void;
  operatorPanels?: Record<string, PipelineOperatorPanel>;
  onOpenTelemetryField?: (request: TelemetryFieldInspectorRequest) => void;
  alerts: PipelineAlert[];
  runtimeInfo: GraphRuntimeInfo | null;
  runtimeStatus: TopologyRuntimeStatus;
  editable?: boolean;
  dirty?: boolean;
  validationLoading?: boolean;
  validationError?: string | null;
  validationSuccessAt?: number | null;
  onChangeGraph?: (graph: Record<string, unknown>) => void;
  onValidate?: () => void;
  onDiscard?: () => void;
};

type TopologyDeleteGraphItem = (graph: unknown, id: string) => TopologyGraphEditResult;

function minimapStrokeColor(node: TopologyNode): string {
  if (node.data.pressureState === "error") return "#EF4444";
  if (node.data.pressureState === "critical") return "#F97316";
  if (node.data.pressureState === "warning") return "#F59E0B";
  return "rgba(226, 232, 240, 0.72)";
}

function operatorSortKey(operator: PipelineOperatorDefinition): string {
  const group = String(operator.ui?.pipeline_group ?? "");
  const order = Number(operator.ui?.pipeline_order ?? 9999);
  return `${group}:${order.toString().padStart(4, "0")}:${operator.id}`;
}

function mergeNodePositions(modelNodes: TopologyNode[], canvasNodes: TopologyNode[]): TopologyNode[] {
  if (canvasNodes.length === 0) return modelNodes;
  const positions = new Map(canvasNodes.map((node) => [node.id, node.position]));
  return modelNodes.map((node) => {
    const position = positions.get(node.id);
    return position ? { ...node, position } : node;
  });
}

function distanceToSegment(point: XYPosition, start: XYPosition, end: XYPosition): number {
  const dx = end.x - start.x;
  const dy = end.y - start.y;
  if (dx === 0 && dy === 0) return Math.hypot(point.x - start.x, point.y - start.y);
  const t = Math.max(0, Math.min(1, ((point.x - start.x) * dx + (point.y - start.y) * dy) / (dx * dx + dy * dy)));
  return Math.hypot(point.x - (start.x + t * dx), point.y - (start.y + t * dy));
}

function editResultMessage(result: Extract<TopologyGraphEditResult, { ok: false }>, t: ReturnType<typeof i18n.useI18n>["t"]): string {
  return result.messageKey ? t(result.messageKey, result.messageParams ?? {}, result.message) : result.message;
}

function TopologyInternalsUpdater({ nodes }: { nodes: TopologyNode[] }): null {
  const updateNodeInternals = useUpdateNodeInternals();
  const nodePortsKey = useMemo(
    () => nodes.map((node) => `${node.id}:${node.data.inputPorts.join(",")}:${node.data.outputPorts.join(",")}`).join("|"),
    [nodes],
  );

  useLayoutEffect(() => {
    if (!nodes.length) return;
    const nodeIds = nodes.map((node) => node.id);
    updateNodeInternals(nodeIds);
    const frame = window.requestAnimationFrame(() => updateNodeInternals(nodeIds));
    return () => window.cancelAnimationFrame(frame);
  }, [nodePortsKey, updateNodeInternals]);

  return null;
}

export function TopologyView({
  preparingHumanMotion,
  setPreparingHumanMotion,
  suggestHumanMotion,
  cameraCompositionId,
  pipelineName,
  graph,
  graphText,
  operatorsById,
  camerasIndex,
  processingServerId,
  onOpenProcessingServers,
  operatorPanels = {},
  onOpenTelemetryField,
  alerts,
  runtimeInfo,
  runtimeStatus,
  editable = false,
  dirty = false,
  validationLoading = false,
  validationError = null,
  validationSuccessAt = null,
  onChangeGraph,
  onValidate,
  onDiscard,
}: Props): React.ReactElement {
  const { t } = i18n.useI18n();
  const [selection, setSelection] = useState<TopologySelection>({ kind: "summary" });
  const [inspectorCollapsed, setInspectorCollapsed] = useState(false);
  const [paletteOpen, setPaletteOpen] = useState(false);
  const [operatorQuery, setOperatorQuery] = useState("");
  const [actionError, setActionError] = useState<string | null>(null);
  const [estimateHands, setEstimateHands] = useState(false);
  const [spatialObservation, setSpatialObservation] = useState(false);
  const [spatialCameraId, setSpatialCameraId] = useState("");
  const [humanMotionNeedsModels, setHumanMotionNeedsModels] = useState(false);
  const [installingPalm, setInstallingPalm] = useState(false);
  const catalogRequest = useRef<AbortController | null>(null);
  const [catalogRetry, setCatalogRetry] = useState<{ server: string; hands: boolean } | null>(null);
  const normalizeSearch = (value: string) => value.normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase().trim();
  const showHumanRecipe = normalizeSearch([t("core.ui.pipelines.recipe_name.vision.observe_human_motion"),
    t("core.ui.pipelines.human_motion.search_terms")].join(" ")).includes(normalizeSearch(operatorQuery));
  const [flowInstance, setFlowInstance] = useState<ReactFlowInstance<TopologyNode, TopologyEdge> | null>(null);
  const [canvasNodes, setCanvasNodes] = useState<TopologyNode[]>([]);
  const [pendingFocusNodeId, setPendingFocusNodeId] = useState<string | null>(null);
  const [undoGraphStack, setUndoGraphStack] = useState<Record<string, unknown>[]>([]);
  const [fullscreenActive, setFullscreenActive] = useState(false);
  const [insertEdgeId, setInsertEdgeId] = useState<string | null>(null);
  const graphPaneRef = useRef<HTMLDivElement | null>(null);
  const latestGraphRef = useRef<unknown>(graph);
  const undoGraphStackRef = useRef<Record<string, unknown>[]>([]);
  const built = useMemo(
    () => buildTopologyModel({ graph, operatorsById, alerts, runtimeInfo }),
    [graph, operatorsById, alerts, runtimeInfo],
  );
  const interactiveCameraId = useMemo(() => {
    if (!built.ok) return "";
    const sourceNode = built.model.nodes.find((node) => node.data.operatorId === "camera.source");
    return String(sourceNode?.data.config?.camera_id ?? "").trim();
  }, [built]);
  const cameraSelectOptions = useMemo<SelectOption[]>(() => {
    const cameras = Array.isArray(camerasIndex.cameras) ? camerasIndex.cameras : [];
    return cameras
      .map((camera) => {
        const name = String(camera.name || "").trim();
        const id = String(camera.id || "").trim();
        return { value: id, label: name ? `${name} (${id})` : id };
      })
      .filter((option) => option.value.length > 0)
      .sort((a, b) => a.label.localeCompare(b.label));
  }, [camerasIndex]);
  const cameraSelectOptionById = useMemo(() => {
    const map = new Map<string, SelectOption>();
    for (const option of cameraSelectOptions) map.set(option.value, option);
    return map;
  }, [cameraSelectOptions]);
  const { activeCameraContexts, activeCameraContextsError, cameraAreaOptions } = useCameraContexts(interactiveCameraId);
  const canEdit = Boolean(editable && built.ok && onChangeGraph);
  const presetContext = useMemo(() => ({ graph, processingServerId, editable: canEdit }),
    [graph, processingServerId, canEdit, pipelineName]);
  const [palmSetup, setPalmSetup] = useState<{ context: typeof presetContext; models: ReturnType<typeof readPalmModels> } | null>(null);
  const latestPresetContext = useRef(presetContext);
  latestPresetContext.current = presetContext;
  const operatorOptions = useMemo(
    () => Object.values(operatorsById).sort((left, right) => operatorSortKey(left).localeCompare(operatorSortKey(right))),
    [operatorsById],
  );
  const filteredOperatorOptions = useMemo(() => {
    const query = operatorQuery.trim().toLowerCase();
    return operatorOptions
      .filter((operator) => {
        if (!query) return true;
        return `${operator.id} ${prettyOperatorName(operator.id)} ${prettyOperatorDescription(operator)}`.toLowerCase().includes(query);
      })
      .slice(0, 80);
  }, [operatorOptions, operatorQuery]);
  const graphIdentityKey = built.ok ? `${pipelineName}:${built.model.summary.graphUid}` : `${pipelineName}:unsupported`;
  const sourceNodes = built.ok && canEdit ? mergeNodePositions(built.model.nodes, canvasNodes) : built.ok ? built.model.nodes : [];
  const nodesById = useMemo(() => new Map(sourceNodes.map((node) => [node.id, node])), [sourceNodes]);

  const edgeInsertPosition = useCallback(
    (edgeId: string): XYPosition | undefined => {
      if (!built.ok) return undefined;
      const edge = built.model.edges.find((item) => item.id === edgeId);
      const source = edge ? nodesById.get(edge.source) : null;
      const target = edge ? nodesById.get(edge.target) : null;
      if (!source || !target) return undefined;
      return {
        x: Math.round((source.position.x + NODE_WIDTH + target.position.x) / 2 - NODE_WIDTH / 2),
        y: Math.round((source.position.y + target.position.y) / 2),
      };
    },
    [built, nodesById],
  );

  const findInsertEdge = useCallback(
    (point: XYPosition, ignoreNodeId?: string): TopologyEdge | null => {
      if (!built.ok) return null;
      let selected: { edge: TopologyEdge; distance: number } | null = null;
      for (const edge of built.model.edges) {
        if (edge.source === ignoreNodeId || edge.target === ignoreNodeId) continue;
        const source = nodesById.get(edge.source);
        const target = nodesById.get(edge.target);
        if (!source || !target) continue;
        const distance = distanceToSegment(
          point,
          { x: source.position.x + NODE_WIDTH, y: source.position.y + NODE_HEIGHT / 2 },
          { x: target.position.x, y: target.position.y + NODE_HEIGHT / 2 },
        );
        if (distance <= EDGE_INSERT_THRESHOLD && (!selected || distance < selected.distance)) {
          selected = { edge, distance };
        }
      }
      return selected?.edge ?? null;
    },
    [built, nodesById],
  );

  useEffect(() => {
    setSelection({ kind: "summary" });
    undoGraphStackRef.current = [];
    setUndoGraphStack([]);
    setCanvasNodes(built.ok ? built.model.nodes : []);
    setInsertEdgeId(null);
  }, [graphIdentityKey]);

  useEffect(() => {
    if (dirty) return;
    undoGraphStackRef.current = [];
    setUndoGraphStack([]);
    setCanvasNodes(built.ok ? built.model.nodes : []);
  }, [dirty]);

  useEffect(() => {
    latestGraphRef.current = graph;
  }, [graph]);

  const commitGraphResult = useCallback(
    (result: TopologyGraphEditResult) => {
      if (!result.ok) {
        setActionError(editResultMessage(result, t));
        return;
      }
      setActionError(null);
      setHumanMotionNeedsModels(false);
      if (latestGraphRef.current && latestGraphRef.current !== result.graph) {
        const nextUndoStack = [...undoGraphStackRef.current.slice(-9), latestGraphRef.current as Record<string, unknown>];
        undoGraphStackRef.current = nextUndoStack;
        setUndoGraphStack(nextUndoStack);
      }
      latestGraphRef.current = result.graph;
      onChangeGraph?.(result.graph);
      if (result.nodeId) {
        setSelection({ kind: "node", id: result.nodeId });
        setPendingFocusNodeId(result.nodeId);
      } else if (result.edgeId) {
        setSelection({ kind: "edge", id: result.edgeId });
      }
    },
    [onChangeGraph, t],
  );

  useEffect(() => {
    setPreparingHumanMotion(false);
    setPalmSetup(null);
    setInstallingPalm(false);
    setSpatialObservation(false);
    setEstimateHands(false);
    setHumanMotionNeedsModels(false);
    setCatalogRetry(null);
    setActionError(null);
    return () => {
      catalogRequest.current?.abort();
      catalogRequest.current = null;
      setPreparingHumanMotion(false);
    };
  }, [processingServerId, pipelineName, setPreparingHumanMotion]);

  const prepareHumanMotion = async (hands = estimateHands) => {
    if (!canEdit || catalogRequest.current) return;
    const snapshot = presetContext;
    const parsed = buildInteractiveStepsFromGraph(snapshot.graph, operatorsById);
    if (parsed.warning || parsed.steps.length > 1 || (parsed.steps.length === 1 && parsed.steps[0].operatorId !== "camera.source")) {
      setActionError(t("core.ui.pipelines.human_motion.new_flow"));
      return;
    }
    const request = new AbortController();
    const isCurrent = () => !request.signal.aborted && latestPresetContext.current === snapshot;
    catalogRequest.current = request;
    setCatalogRetry(null);
    setPreparingHumanMotion(true);
    setHumanMotionNeedsModels(false);
    setPaletteOpen(false);
    setPalmSetup(null);
    setActionError(t("core.ui.pipelines.human_motion.checking"));
    try {
      const response = await getProcessingServerStatus(snapshot.processingServerId, { signal: request.signal });
      if (!isCurrent()) return;
      const detection = readTaskCatalog(response.status, "detection"), pose = readTaskCatalog(response.status, "pose");
      if (!response.ok || !detection || !pose) throw new Error("Catalog unavailable");
      const models = selectHumanMotionModels({
        serverId: snapshot.processingServerId, responseServerId: snapshot.processingServerId, responseOk: response.ok,
        detection: detection.items, pose: spatialObservation ? pose.items.filter(item => item.modelId === "mediapipe_pose_33") : pose.items,
      });
      if (!models) {
        setHumanMotionNeedsModels(true);
        const invalid = [...detection.items.filter(item => item.classesSource === "coco80"),
          ...pose.items.filter(item => item.modelId === "mediapipe_pose_33" || (!spatialObservation && item.modelId === "rtmpose_halpe26"))]
          .find(item => item.artifactExists && item.availability === "incompatible");
        const reason = invalid ? "repair_required" : spatialObservation ? "metric_models_required" : "models_required";
        setActionError(t("core.ui.pipelines.human_motion." + reason, { server: processingServerId, model: invalid?.displayName ?? "" }));
        return;
      }
      if (hands) {
        const models = readPalmModels(response.status);
        if (!models.every(item => item.ready)) {
          setPalmSetup({ context: snapshot, models });
          setActionError(t("core.ui.pipelines.human_motion.palm_required"));
          return;
        }
      }
      const recipe = PIPELINE_OPERATOR_RECIPES.find(item => item.id === "recipe.vision.observe_human_motion")!;
      const steps = [...parsed.steps];
      const used = new Set(steps.map(step => step.nodeId));
      const recipeSteps: PipelineOperatorRecipeStep[] = [];
      for (const item of recipe.steps) {
        if (spatialObservation && item.operatorId === "vision.gesture_recognize") {
          let composition: string | undefined;
          try { composition = cameraCompositionId || (await getComposition()).id; }
          catch { /* Report a composition-specific error below. */ }
          if (!isCurrent()) return;
          if (!composition) { setActionError(t("core.ui.pipelines.human_motion.composition_required")); return; }
          recipeSteps.push({ operatorId: "camera.person_ground_estimate", defaultsOverride: {
            complete_hidden_feet: true, mapping: { composition_id: composition, ptz_state_fetch: { enabled: false } },
          } });
        }
        if (spatialObservation && item.operatorId === "core.notify") recipeSteps.push({
          operatorId: "camera.pointing_target", defaultsOverride: { arm: "gesture" },
        });
        recipeSteps.push(item);
      }
      for (const item of recipeSteps) {
        if (item.operatorId === "camera.source" && steps.length) continue;
        const operator = operatorsById[item.operatorId];
        if (!operator) {
          setActionError(t("core.ui.pipelines.human_motion.operator_unavailable", { operator: item.operatorId }));
          return;
        }
        const config: Record<string, unknown> = { ...operator.defaults, ...item.defaultsOverride };
        if (item.operatorId === "camera.source" && spatialObservation && spatialCameraId) config.camera_id = spatialCameraId;
        if (item.operatorId === "camera.source" && hands) config.fps = 12;
        if (item.operatorId === "vision.detect") config.model_id = models.detection;
        if (item.operatorId === "vision.pose_estimate") {
          config.model_id = models.pose;
          config.estimate_hands = hands;
        }
        if (item.operatorId === "core.notify") {
          config.title = t(recipe.labelKey);
          if (spatialObservation && Array.isArray(config.include_payload_paths)) {
            config.include_payload_paths = [...config.include_payload_paths, "spatial.person_ground", "spatial.pointing",
              "spatial.camera.status", "spatial.camera.frame_packet_id", "spatial.camera.camera_id",
              "spatial.camera.composition_id", "spatial.camera.physical_view_id", "spatial.camera.geometry.calibration_digest"];
          }
        }
        steps.push(createInteractiveStep(item.operatorId, config, used));
      }
      const result = buildGraphFromInteractiveSteps(steps, operatorsById, snapshot.graph);
      if (!result.graph || result.error) {
        setActionError(result.error || t("core.ui.pipelines.human_motion.new_flow"));
        return;
      }
      // Tracking fans one frame out into several subjects. A global latest-only queue drops siblings.
      const trackIndex = steps.findIndex(step => step.operatorId === "vision.track");
      const subjectNodes = new Set(steps.slice(trackIndex).map(step => step.nodeId));
      for (const edge of Array.isArray(result.graph.edges) ? result.graph.edges : []) {
        if (isRecord(edge) && isRecord(edge.from) && subjectNodes.has(String(edge.from.node))) {
          edge.queue = { ...(isRecord(edge.queue) ? edge.queue : {}), max_items: 16, drop_policy: "keyed_latest_only" };
        }
      }
      commitGraphResult({ ok: true, graph: result.graph, nodeId: steps[0].nodeId });
      if (hands && parsed.steps.length) {
        const fps = JSON.parse(parsed.steps[0].configText).fps ?? operatorsById["camera.source"]?.defaults?.fps;
        if (typeof fps === "number" && fps < 5) setActionError(t("core.ui.pipelines.human_motion.palm_cadence"));
      }
      setPaletteOpen(false);
    } catch {
      if (!isCurrent()) return;
      setCatalogRetry({ server: snapshot.processingServerId, hands });
      setActionError(t("core.ui.pipelines.human_motion.catalog_failed", { server: processingServerId }));
    } finally {
      if (catalogRequest.current === request) {
        catalogRequest.current = null;
        setPreparingHumanMotion(false);
      }
    }
  };

  useEffect(() => { setInstallingPalm(false); }, [presetContext]);

  const visiblePalmSetup = palmSetup?.context === presetContext ? palmSetup : null;
  const palmStatus = useRef<HTMLDivElement>(null);
  const setupContext = visiblePalmSetup?.context;
  useEffect(() => {
    if (setupContext) palmStatus.current?.focus();
  }, [setupContext]);
  useEffect(() => {
    if (palmSetup && !visiblePalmSetup) {
      setPalmSetup(null);
      setActionError(null);
    }
  }, [palmSetup, visiblePalmSetup]);
  useEffect(() => {
    if (!visiblePalmSetup?.models.some(model => model.installing)) return;
    const server = visiblePalmSetup.context.processingServerId;
    const request = new AbortController();
    const timer = window.setTimeout(async () => {
      try {
        const response = await getProcessingServerStatus(server, { signal: request.signal });
        if (request.signal.aborted || latestPresetContext.current !== visiblePalmSetup.context) return;
        if (!response.ok) throw new Error();
        setPalmSetup({ context: visiblePalmSetup.context, models: readPalmModels(response.status) });
      } catch {
        if (!request.signal.aborted && latestPresetContext.current === visiblePalmSetup.context) {
          setPalmSetup(null);
          setCatalogRetry({ server, hands: true });
          setActionError(t("core.ui.pipelines.human_motion.catalog_failed", { server }));
        }
      }
    }, 1500);
    return () => { window.clearTimeout(timer); request.abort(); };
  }, [visiblePalmSetup, t]);

  const installPalm = async (item: VisionModelCatalogItem) => {
    if (!visiblePalmSetup || installingPalm) return;
    const server = visiblePalmSetup.context.processingServerId;
    const current = () => latestPresetContext.current === presetContext;
    setInstallingPalm(true);
    try {
      await installPoseArtifact(server, item);
      if (!current()) return;
      const status = await getProcessingServerStatus(server);
      if (!status.ok) throw new Error(t("core.ui.pipelines.human_motion.catalog_failed", { server }));
      if (current()) setPalmSetup({ context: presetContext, models: readPalmModels(status.status) });
    } catch (error) {
      if (current()) setActionError(String(error instanceof Error ? error.message : error));
    } finally {
      if (current()) setInstallingPalm(false);
    }
  };

  const undoLastEdit = useCallback(() => {
    if (!canEdit) return;
    const previousGraph = undoGraphStackRef.current.at(-1);
    if (!previousGraph) return;
    const nextUndoStack = undoGraphStackRef.current.slice(0, -1);
    undoGraphStackRef.current = nextUndoStack;
    latestGraphRef.current = previousGraph;
    onChangeGraph?.(previousGraph);
    setSelection({ kind: "summary" });
    setActionError(null);
    setUndoGraphStack(nextUndoStack);
  }, [canEdit, onChangeGraph]);

  const fitTopologyView = useCallback(() => {
    flowInstance?.fitView({ padding: 0.24, duration: 180 });
  }, [flowInstance]);

  const arrangeTopology = useCallback(() => {
    if (!canEdit || !built.ok) return;
    const arrangedNodes = layoutTopologyNodes(built.model.nodes, built.model.edges);
    const positions = Object.fromEntries(arrangedNodes.map((node) => [node.id, node.position]));
    const currentPositions = new Map(sourceNodes.map((node) => [node.id, node.position]));
    const changed = arrangedNodes.some((node) => {
      const current = currentPositions.get(node.id);
      return !current || Math.round(current.x) !== Math.round(node.position.x) || Math.round(current.y) !== Math.round(node.position.y);
    });
    setCanvasNodes(arrangedNodes);
    if (!changed) {
      window.requestAnimationFrame(fitTopologyView);
      return;
    }
    commitGraphResult(updateTopologyGraphNodePositions(latestGraphRef.current, positions));
    window.requestAnimationFrame(fitTopologyView);
  }, [built, canEdit, commitGraphResult, fitTopologyView, sourceNodes]);

  const toggleFullscreen = useCallback(async () => {
    const element = graphPaneRef.current;
    if (!element) return;
    try {
      if (document.fullscreenElement === element) {
        await document.exitFullscreen();
        return;
      }
      if (document.fullscreenElement) await document.exitFullscreen();
      if (document.fullscreenEnabled && typeof element.requestFullscreen === "function") {
        await element.requestFullscreen();
        return;
      }
    } catch {
      // Fall back to a useful canvas action when the browser blocks fullscreen.
    }
    fitTopologyView();
  }, [fitTopologyView]);

  const addOperator = useCallback(
    (operator: PipelineOperatorDefinition, position?: XYPosition, edgeId?: string | null) => {
      if (!canEdit) return;
      let context: TopologyAddNodeContext = { kind: "none" };
      if (edgeId) context = { kind: "edge", edgeId };
      else if (edgeId !== null && selection.kind === "edge") context = { kind: "edge", edgeId: selection.id };
      else if (edgeId !== null && selection.kind === "node") context = { kind: "node", nodeId: selection.id };
      let insertPosition = position;
      if (!insertPosition && context.kind === "edge") insertPosition = edgeInsertPosition(context.edgeId);
      if (!insertPosition && context.kind === "node") {
        const node = nodesById.get(context.nodeId);
        insertPosition = node ? { x: node.position.x + NODE_WIDTH + 140, y: node.position.y } : undefined;
      }
      commitGraphResult(
        addTopologyGraphNodeContextual(
          latestGraphRef.current,
          operator.id,
          operator,
          operatorsById,
          context,
          insertPosition,
        ),
      );
      setPaletteOpen(false);
      setOperatorQuery("");
      setInsertEdgeId(null);
    },
    [canEdit, commitGraphResult, edgeInsertPosition, nodesById, operatorsById, selection],
  );

  const handleNodesChange = useCallback(
    (changes: NodeChange<TopologyNode>[]) => {
      for (const change of changes) {
        if (change.type !== "select") continue;
        setSelection((previous) => {
          if (change.selected) return { kind: "node", id: change.id };
          return previous.kind === "node" && previous.id === change.id ? { kind: "summary" } : previous;
        });
      }
      if (!canEdit) return;
      setCanvasNodes((previous) => applyNodeChanges(changes, previous) as TopologyNode[]);
    },
    [canEdit],
  );

  const handleEdgesChange = useCallback((changes: EdgeChange<TopologyEdge>[]) => {
    for (const change of changes) {
      if (change.type !== "select") continue;
      setSelection((previous) => {
        if (change.selected) return { kind: "edge", id: change.id };
        return previous.kind === "edge" && previous.id === change.id ? { kind: "summary" } : previous;
      });
    }
  }, []);

  const handleNodeDragStop = useCallback<OnNodeDrag<TopologyNode>>(
    (_, node) => {
      if (!canEdit) return;
      const edge = findInsertEdge({ x: node.position.x + NODE_WIDTH / 2, y: node.position.y + NODE_HEIGHT / 2 }, node.id);
      setInsertEdgeId(null);
      if (edge) {
        commitGraphResult(insertTopologyGraphNodeOnEdge(latestGraphRef.current, node.id, edge.id, operatorsById, node.position));
        return;
      }
      commitGraphResult(updateTopologyGraphNodePosition(latestGraphRef.current, node.id, node.position));
    },
    [canEdit, commitGraphResult, findInsertEdge, operatorsById],
  );

  const handleNodeDrag = useCallback<OnNodeDrag<TopologyNode>>(
    (_, node) => {
      if (!canEdit) return;
      const edge = findInsertEdge({ x: node.position.x + NODE_WIDTH / 2, y: node.position.y + NODE_HEIGHT / 2 }, node.id);
      setInsertEdgeId(edge?.id ?? null);
    },
    [canEdit, findInsertEdge],
  );

  const handleConnect = useCallback(
    (connection: Connection) => {
      if (!canEdit) return;
      commitGraphResult(connectTopologyGraphEdge(latestGraphRef.current, connection, operatorsById));
    },
    [canEdit, commitGraphResult, operatorsById],
  );

  const handleInspectorConnect = useCallback(
    (connection: Connection): string | null => {
      if (!canEdit) return t("core.ui.pipelines.topology.read_only", {}, "Read-only graph view");
      const result = connectTopologyGraphEdge(latestGraphRef.current, connection, operatorsById);
      if (!result.ok) return editResultMessage(result, t);
      // Keep the node inspector mounted so keyboard focus stays on Connect.
      commitGraphResult({ ok: true, graph: result.graph });
      return null;
    },
    [canEdit, commitGraphResult, operatorsById, t],
  );

  const handleUpdateNodeConfig = useCallback(
    (nodeId: string, config: Record<string, unknown>) => {
      if (!canEdit) return;
      commitGraphResult(updateTopologyGraphNodeConfig(latestGraphRef.current, nodeId, config));
    },
    [canEdit, commitGraphResult],
  );

  const handleUpdateEdgePolicy = useCallback(
    (edgeId: string, patch: TopologyEdgePolicyPatch) => {
      if (!canEdit) return;
      commitGraphResult(updateTopologyGraphEdgePolicy(latestGraphRef.current, edgeId, patch));
    },
    [canEdit, commitGraphResult],
  );

  const deleteGraphIds = useCallback(
    (ids: string[], deleteOne: TopologyDeleteGraphItem) => {
      if (!canEdit || ids.length === 0) return;
      let currentGraph = latestGraphRef.current;
      for (const id of ids) {
        const result = deleteOne(currentGraph, id);
        if (!result.ok) {
          setActionError(editResultMessage(result, t));
          return;
        }
        currentGraph = result.graph;
      }
      commitGraphResult({ ok: true, graph: currentGraph as Record<string, unknown> });
      setSelection({ kind: "summary" });
    },
    [canEdit, commitGraphResult, t],
  );

  const deleteNodeIds = useCallback((nodeIds: string[]) => deleteGraphIds(nodeIds, deleteTopologyGraphNode), [deleteGraphIds]);
  const deleteEdgeIds = useCallback((edgeIds: string[]) => deleteGraphIds(edgeIds, deleteTopologyGraphEdge), [deleteGraphIds]);

  const handleOperatorDragStart = useCallback((event: React.DragEvent<HTMLButtonElement>, operator: PipelineOperatorDefinition) => {
    event.dataTransfer.setData("application/toposync-operator", operator.id);
    event.dataTransfer.effectAllowed = "copy";
  }, []);

  const handleDragOver = useCallback(
    (event: React.DragEvent) => {
      if (!canEdit) return;
      event.preventDefault();
      event.dataTransfer.dropEffect = "copy";
      const position = flowInstance?.screenToFlowPosition({ x: event.clientX, y: event.clientY });
      setInsertEdgeId(position ? findInsertEdge(position)?.id ?? null : null);
    },
    [canEdit, findInsertEdge, flowInstance],
  );

  const handleDrop = useCallback(
    (event: React.DragEvent) => {
      if (!canEdit) return;
      event.preventDefault();
      const operatorId = event.dataTransfer.getData("application/toposync-operator");
      const operator = operatorsById[operatorId];
      if (!operator) return;
      const position = flowInstance?.screenToFlowPosition({ x: event.clientX, y: event.clientY });
      const edge = position ? findInsertEdge(position) : null;
      addOperator(operator, position, edge ? edge.id : null);
    },
    [addOperator, canEdit, findInsertEdge, flowInstance, operatorsById],
  );

  useEffect(() => {
    if (!pendingFocusNodeId || !flowInstance) return;
    const node = sourceNodes.find((item) => item.id === pendingFocusNodeId);
    if (!node) return;
    void flowInstance.setCenter(node.position.x + 116, node.position.y + 56, { duration: 180, zoom: 0.9 });
    setPendingFocusNodeId(null);
  }, [flowInstance, pendingFocusNodeId, sourceNodes]);

  useEffect(() => {
    if (!paletteOpen) return;
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key !== "Escape" || event.defaultPrevented) return;
      event.preventDefault();
      setPaletteOpen(false);
      setOperatorQuery("");
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [paletteOpen]);

  useEffect(() => {
    const updateFullscreenState = () => {
      const active = document.fullscreenElement === graphPaneRef.current;
      setFullscreenActive(active);
      window.setTimeout(() => fitTopologyView(), 80);
    };
    document.addEventListener("fullscreenchange", updateFullscreenState);
    updateFullscreenState();
    return () => document.removeEventListener("fullscreenchange", updateFullscreenState);
  }, [fitTopologyView]);

  if (!built.ok) {
    return (
      <div className="pipelineTopologyFallback">
        <div className="pipelineTopologyFallbackHeader">
          <div>
            <div className="pipelineTopologyFallbackTitle">{built.titleKey ? t(built.titleKey, {}, built.title) : built.title}</div>
            <div className="pipelineTopologyFallbackDetail">{built.detailKey ? t(built.detailKey, {}, built.detail) : built.detail}</div>
          </div>
        </div>
        <pre className="pipelineTopologyJsonFallback">{graphText}</pre>
      </div>
    );
  }

  const model = built.model;
  const nodes = sourceNodes.map((node) => ({
    ...node,
    selected: selection.kind === "node" && selection.id === node.id,
  }));
  const edges = model.edges.map((edge) => ({
    ...edge,
    selected: (selection.kind === "edge" && selection.id === edge.id) || insertEdgeId === edge.id,
  }));
  const flowKey = `${model.summary.graphUid}:${model.edges.map((edge) => edge.id).join("|")}`;
  const validationState = validationLoading
    ? { tone: "checking", icon: "fa-spinner", label: t("core.ui.pipelines.topology.validating", {}, "Validating") }
    : validationError
      ? { tone: "error", icon: "fa-circle-exclamation", label: t("core.ui.pipelines.topology.validation_error", {}, "Validation error") }
      : validationSuccessAt
        ? { tone: "ok", icon: "fa-circle-check", label: t("core.ui.pipelines.topology.valid", {}, "Valid") }
        : dirty
          ? { tone: "pending", icon: "fa-circle-dot", label: t("core.ui.pipelines.topology.not_validated", {}, "Not validated") }
          : null;

  return (
    <div className="pipelineTopologyRoot">
      <div className="pipelineTopologyGraphPane" data-fullscreen={fullscreenActive ? "true" : undefined} ref={graphPaneRef}>
        <div className="pipelineTopologyToolbar">
          {!canEdit ? (
            <span className="pipelineTopologyStatusChip" data-mode="read">
              <i className="fa-solid fa-lock" aria-hidden="true" />
              {t("core.ui.pipelines.topology.read_only_short", {}, "Read-only")}
            </span>
          ) : null}
          {dirty ? <span className="pipelineTopologyStatusChip">{t("core.ui.pipelines.topology.unsaved", {}, "Unsaved")}</span> : null}
          <span
            aria-hidden={validationState ? undefined : "true"}
            className="pipelineTopologyStatusChip pipelineTopologyValidationStatus"
            data-empty={validationState ? undefined : "true"}
            data-mode={validationState?.tone}
          >
            {validationState ? (
              <>
                <i
                  className={`fa-solid ${validationState.icon} ${validationState.tone === "checking" ? "fa-spin" : ""}`}
                  aria-hidden="true"
                />
                {validationState.label}
              </>
            ) : (
              t("core.ui.pipelines.topology.not_validated", {}, "Not validated")
            )}
          </span>
          {suggestHumanMotion && canEdit && nodes.length === 1 && <button type="button" className="pillButton" disabled={preparingHumanMotion}
            onClick={() => { setOperatorQuery(t("core.ui.pipelines.recipe_name.vision.observe_human_motion")); setPaletteOpen(true); }}>{t("core.ui.pipelines.recipe_name.vision.observe_human_motion")}</button>}
          <button className="pillButton" type="button" disabled={!canEdit} onClick={() => setPaletteOpen((prev) => !prev)}>
            <i className="fa-solid fa-plus" aria-hidden="true" />
            {t("core.ui.pipelines.topology.add_node", {}, "Add node")}
          </button>
          <button className="pillButton" type="button" disabled={!canEdit || undoGraphStack.length === 0} onClick={undoLastEdit}>
            <i className="fa-solid fa-rotate-left" aria-hidden="true" />
            {t("core.actions.undo", {}, "Undo")}
          </button>
          <button className="pillButton" type="button" disabled={!canEdit || model.summary.nodeCount < 2} onClick={arrangeTopology}>
            <i className="fa-solid fa-sitemap" aria-hidden="true" />
            {t("core.ui.pipelines.topology.arrange", {}, "Arrange")}
          </button>
          <button className="pillButton" type="button" onClick={() => void toggleFullscreen()}>
            <i className={`fa-solid ${fullscreenActive ? "fa-compress" : "fa-expand"}`} aria-hidden="true" />
            {fullscreenActive
              ? t("core.ui.pipelines.topology.exit_fullscreen", {}, "Exit fullscreen")
              : t("core.ui.pipelines.topology.fullscreen", {}, "Fullscreen")}
          </button>
          <button
            className="pillButton pipelineTopologyValidateButton"
            type="button"
            disabled={!canEdit || validationLoading}
            onClick={onValidate}
          >
            <i className="fa-solid fa-shield-halved" aria-hidden="true" />
            {validationLoading
              ? t("core.ui.pipelines.topology.validating", {}, "Validating")
              : t("core.ui.pipelines.topology.validate", {}, "Validate")}
          </button>
          <button className="pillButton" type="button" disabled={!canEdit || !dirty} onClick={onDiscard}>
            <i className="fa-solid fa-rotate-left" aria-hidden="true" />
            {t("core.ui.pipelines.topology.discard", {}, "Discard")}
          </button>
        </div>
        <div className="pipelineTopologyCanvas" aria-label={t("core.ui.pipelines.topology.canvas", {}, "Pipeline topology")}>
          {paletteOpen && canEdit ? (
            <div className="pipelineTopologyPalette">
              <div className="pipelineTopologyPaletteHeader">
                <strong>{t("core.ui.pipelines.topology.add_node", {}, "Add node")}</strong>
                <button
                  aria-label={t("core.actions.close", {}, "Close")}
                  className="pipelineTopologyPaletteClose"
                  type="button"
                  onClick={() => {
                    setPaletteOpen(false);
                    setOperatorQuery("");
                  }}
                >
                  <i className="fa-solid fa-xmark" aria-hidden="true" />
                </button>
              </div>
              <input
                autoFocus
                id="pipeline-topology-operator-search"
                name="operator_search"
                value={operatorQuery}
                placeholder={t("core.ui.pipelines.topology.search_operator", {}, "Search operator")}
                onChange={(event) => setOperatorQuery(event.target.value)}
              />
              <div className="pipelineTopologyPaletteList">
                {showHumanRecipe && <fieldset className="pipelineHumanRecipe" aria-label={t("core.ui.pipelines.recipe_name.vision.observe_human_motion")}>
                  <label><input type="checkbox" checked={estimateHands}
                  onChange={event => setEstimateHands(event.target.checked)} />{t("core.ui.pipelines.panels.pose.estimate_hands")}</label>
                {operatorsById["camera.person_ground_estimate"] && operatorsById["camera.pointing_target"] &&
                  <label><input type="checkbox" checked={spatialObservation} onChange={event => setSpatialObservation(event.target.checked)} />
                    {t("core.ui.pipelines.human_motion.include_map")}</label>}
                {spatialObservation && operatorPanels["camera.person_ground_estimate"]?.renderRecipePreparation?.({
                  cameraId: interactiveCameraId, compositionId: cameraCompositionId, onSelectCamera: setSpatialCameraId,
                })}
                <button type="button" disabled={preparingHumanMotion} onClick={() => void prepareHumanMotion()}>
                  <strong>{t("core.ui.pipelines.recipe_name.vision.observe_human_motion")}</strong>
                  <span>{t(preparingHumanMotion ? "core.ui.pipelines.human_motion.checking" : "core.ui.pipelines.recipe_description.vision.observe_human_motion")}</span>
                </button></fieldset>}
                {filteredOperatorOptions.map((operator) => {
                  const label = prettyOperatorName(operator.id) || operator.id;
                  const description = prettyOperatorDescription(operator) || operator.id;
                  const ariaLabel = description && description !== operator.id ? `${label}. ${description}` : label;
                  return (
                    <button
                      aria-label={ariaLabel}
                      draggable
                      key={operator.id}
                      type="button"
                      onClick={() => addOperator(operator)}
                      onDragStart={(event) => handleOperatorDragStart(event, operator)}
                    >
                      <strong>{label}</strong>
                      <span title={description || operator.id}>{description || operator.id}</span>
                    </button>
                  );
                })}
                {filteredOperatorOptions.length === 0 && !showHumanRecipe ? (
                  <div className="pipelineTopologyPaletteEmpty">
                    {t("core.ui.pipelines.topology.no_operators", {}, "No operators found.")}
                  </div>
                ) : null}
              </div>
            </div>
          ) : null}
          {actionError || validationError ? (
            <div className="pipelineTopologyActionError" role="status" ref={palmStatus} tabIndex={visiblePalmSetup ? -1 : undefined}>{actionError || validationError}
              {visiblePalmSetup && <>
                <PalmModelControls models={visiblePalmSetup.models} busy={installingPalm}
                  onInstall={item => void installPalm(item)} />
                <button type="button" className="pillButton" disabled={installingPalm} onClick={() => void prepareHumanMotion(true)}>
                  {t("core.ui.pipelines.human_motion.check_apply")}</button>
                <button type="button" className="pillButton" disabled={installingPalm} onClick={() => void prepareHumanMotion(false)}>
                  {t("core.ui.pipelines.human_motion.body_only")}</button>
              </>}
              {catalogRetry?.server === processingServerId && actionError === t("core.ui.pipelines.human_motion.catalog_failed", { server: processingServerId })
                && <button type="button" className="pillButton" onClick={() => void prepareHumanMotion(catalogRetry.hands)}>{t("core.ui.pipelines.human_motion.retry")}</button>}
              {humanMotionNeedsModels && onOpenProcessingServers ? <button type="button" className="pillButton" onClick={onOpenProcessingServers}>{t("core.ui.pipelines.human_motion.prepare_models")}</button> : null}
            </div>
          ) : null}
          <ReactFlow<TopologyNode, TopologyEdge>
            key={flowKey}
            nodes={nodes}
            edges={edges}
            nodeTypes={NODE_TYPES}
            edgeTypes={EDGE_TYPES}
            fitView
            fitViewOptions={{ padding: 0.24 }}
            nodesDraggable={canEdit}
            nodesConnectable={canEdit}
            edgesReconnectable={false}
            connectOnClick={false}
            elementsSelectable
            nodesFocusable
            edgesFocusable
            minZoom={0.2}
            maxZoom={1.5}
            deleteKeyCode={canEdit ? ["Backspace", "Delete"] : null}
            onInit={setFlowInstance}
            onNodesChange={handleNodesChange}
            onEdgesChange={handleEdgesChange}
            onNodesDelete={(deletedNodes) => deleteNodeIds(deletedNodes.map((node) => node.id))}
            onEdgesDelete={(deletedEdges) => {
              if (selection.kind === "node") return;
              deleteEdgeIds(deletedEdges.map((edge) => edge.id));
            }}
            onNodeDrag={handleNodeDrag}
            onNodeDragStop={handleNodeDragStop}
            onConnect={handleConnect}
            onDragOver={handleDragOver}
            onDragLeave={() => setInsertEdgeId(null)}
            onDrop={handleDrop}
            onNodeClick={(_, node) => setSelection({ kind: "node", id: node.id })}
            onEdgeClick={(_, edge) => setSelection({ kind: "edge", id: edge.id })}
            onPaneClick={() => setSelection({ kind: "summary" })}
          >
            <TopologyInternalsUpdater nodes={nodes} />
            <Background gap={24} size={1} />
            <MiniMap
              className="pipelineTopologyMiniMap"
              pannable
              zoomable
              nodeBorderRadius={6}
              nodeColor={(node) => (node as TopologyNode).data.color}
              nodeStrokeColor={(node) => minimapStrokeColor(node as TopologyNode)}
            />
            <Controls showFitView={false} showInteractive={false} />
          </ReactFlow>
          {model.summary.nodeCount === 0 ? (
            <div className="pipelineTopologyEmpty">
              {t("core.ui.pipelines.topology.empty", {}, "This graph has no nodes yet.")}
            </div>
          ) : null}
        </div>
      </div>
      <TopologyInspector
        model={model}
        selection={selection}
        runtimeStatus={runtimeStatus}
        runtimeGeneratedAt={runtimeInfo?.generated_at ?? null}
        editable={canEdit}
        pipelineName={pipelineName}
        processingServerId={processingServerId}
        onOpenProcessingServers={onOpenProcessingServers}
        operatorsById={operatorsById}
        interactiveCameraId={interactiveCameraId}
        camerasIndex={camerasIndex}
        cameraSelectOptions={cameraSelectOptions}
        cameraSelectOptionById={cameraSelectOptionById}
        activeCameraContexts={activeCameraContexts}
        activeCameraContextsError={activeCameraContextsError}
        cameraAreaOptions={cameraAreaOptions}
        operatorPanels={operatorPanels}
        onOpenTelemetryField={onOpenTelemetryField}
        onUpdateNodeConfig={handleUpdateNodeConfig}
        onConnect={handleInspectorConnect}
        onUpdateEdgePolicy={handleUpdateEdgePolicy}
        onDeleteNode={(nodeId) => deleteNodeIds([nodeId])}
        onDeleteEdge={(edgeId) => deleteEdgeIds([edgeId])}
        collapsed={inspectorCollapsed}
        onToggleCollapsed={() => setInspectorCollapsed((prev) => !prev)}
      />
    </div>
  );
}
