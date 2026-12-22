import type { Connection, XYPosition } from "@xyflow/react";

import type { PipelineOperatorDefinition } from "../../../../util/api";
import { edgeTrafficFor, isRecord } from "../utils";

type JsonRecord = Record<string, unknown>;

export type TopologyGraphEditResult =
  | { ok: true; graph: JsonRecord; nodeId?: string; edgeId?: string }
  | { ok: false; message: string; messageKey?: string; messageParams?: Record<string, unknown> };

export type TopologyEdgePolicyPatch = {
  maxItems?: number;
  dropPolicy?: string;
  pressureMode?: string;
  continuous?: boolean;
  modality?: string;
  semanticClass?: string;
};

export type TopologyAddNodeContext =
  | { kind: "edge"; edgeId: string }
  | { kind: "node"; nodeId: string }
  | { kind: "none" };

const NODE_ID_RE = /^[A-Za-z_][A-Za-z0-9_]*$/;
const SCHEMA_V2_ERROR = {
  ok: false,
  message: "Topology editing requires graph schema v2.",
  messageKey: "core.ui.pipelines.topology.error.requires_v2",
} satisfies TopologyGraphEditResult;

function cloneGraph(graph: JsonRecord): JsonRecord {
  return structuredClone(graph) as JsonRecord;
}

function cloneRecord(value: unknown): JsonRecord {
  return isRecord(value) ? (structuredClone(value) as JsonRecord) : {};
}

function rawNodes(graph: JsonRecord): JsonRecord[] {
  return Array.isArray(graph.nodes) ? (graph.nodes.filter(isRecord) as JsonRecord[]) : [];
}

function rawEdges(graph: JsonRecord): JsonRecord[] {
  return Array.isArray(graph.edges) ? (graph.edges.filter(isRecord) as JsonRecord[]) : [];
}

function text(value: unknown, fallback = ""): string {
  const out = String(value ?? "").trim();
  return out || fallback;
}

function positiveInt(value: unknown, fallback: number): number {
  const parsed = Number(value);
  if (!Number.isFinite(parsed)) return fallback;
  return Math.max(1, Math.round(parsed));
}

function uniqueSuffix(): string {
  const cryptoValue = typeof crypto !== "undefined" && "randomUUID" in crypto ? crypto.randomUUID() : "";
  return (cryptoValue || `${Date.now()}_${Math.random().toString(16).slice(2)}`).replace(/[^A-Za-z0-9_]/g, "_").slice(0, 12);
}

function sanitizeNodeId(value: string): string {
  const normalized = value
    .replace(/[^A-Za-z0-9_]+/g, "_")
    .replace(/^\d/, "_")
    .replace(/^_+|_+$/g, "");
  return NODE_ID_RE.test(normalized) ? normalized : "node";
}

function uniqueValue(base: string, used: Set<string>): string {
  if (!used.has(base)) return base;
  let index = 2;
  while (used.has(`${base}_${index}`)) index += 1;
  return `${base}_${index}`;
}

function portName(definition: PipelineOperatorDefinition | null, direction: "inputs" | "outputs", fallback: string): string {
  const ports = Array.isArray(definition?.[direction]) ? definition[direction] : [];
  const required = ports.find((port) => port.required);
  return text(required?.name ?? ports[0]?.name, fallback);
}

function policySection(record: unknown, key: string): JsonRecord {
  return isRecord(record) && isRecord(record[key]) ? cloneRecord(record[key]) : {};
}

const EDGE_POLICY_SECTIONS = ["traffic", "queue", "backpressure", "lifecycle", "debug"] as const;

function defaultEdgePolicy(
  source: PipelineOperatorDefinition | null,
  target: PipelineOperatorDefinition | null,
  targetPort: string,
): JsonRecord {
  const outputPolicy = cloneRecord(source?.default_output_policy);
  const inputPolicy = cloneRecord(target?.default_input_policy);
  const policy: JsonRecord = {};

  for (const section of EDGE_POLICY_SECTIONS) {
    const value = {
      ...policySection(outputPolicy, section),
      ...policySection(inputPolicy, section),
    };
    if (Object.keys(value).length > 0) policy[section] = value;
  }

  const traffic = policySection(policy, "traffic");
  if (!text(traffic.modality)) {
    policy.traffic = { ...edgeTrafficFor(source, target, targetPort), ...traffic };
  }

  return policy;
}

function edgeUid(sourceNodeId: string, sourcePort: string, targetNodeId: string, targetPort: string, used: Set<string>): string {
  return uniqueValue(sanitizeNodeId(`edge_${sourceNodeId}_${sourcePort}_${targetNodeId}_${targetPort}`), used);
}

function graphNodeOperator(nodes: JsonRecord[], nodeId: string): string {
  return text(nodes.find((node) => text(node.id) === nodeId)?.operator);
}

export function isTopologyGraphV2(graph: unknown): graph is JsonRecord {
  return isRecord(graph) && Number(graph.schema_version) === 2 && Array.isArray(graph.nodes) && Array.isArray(graph.edges);
}

function readEndpoint(edge: JsonRecord, side: "from" | "to", fallbackPort: string): { node: string; port: string } | null {
  const endpoint = isRecord(edge[side]) ? edge[side] : null;
  const node = text(endpoint?.node);
  if (!node) return null;
  return { node, port: text(endpoint?.port, fallbackPort) };
}

function pathExists(edges: JsonRecord[], startNodeId: string, targetNodeId: string): boolean {
  const outgoing = new Map<string, string[]>();
  for (const edge of edges) {
    const source = readEndpoint(edge, "from", "out");
    const target = readEndpoint(edge, "to", "in");
    if (!source || !target) continue;
    outgoing.set(source.node, [...(outgoing.get(source.node) ?? []), target.node]);
  }
  const pending = [startNodeId];
  const seen = new Set<string>();
  while (pending.length) {
    const current = pending.pop() as string;
    if (current === targetNodeId) return true;
    if (seen.has(current)) continue;
    seen.add(current);
    pending.push(...(outgoing.get(current) ?? []));
  }
  return false;
}

export function addTopologyGraphNode(
  graph: unknown,
  operatorId: string,
  operator: PipelineOperatorDefinition | null,
  position?: XYPosition,
): TopologyGraphEditResult {
  if (!isTopologyGraphV2(graph)) return SCHEMA_V2_ERROR;
  const next = cloneGraph(graph);
  const nodes = rawNodes(next);
  const usedIds = new Set(nodes.map((node) => text(node.id)).filter(Boolean));
  const baseId = sanitizeNodeId(operatorId.split(".").pop() || operatorId);
  const nodeId = uniqueValue(baseId, usedIds);
  const node = {
    uid: uniqueValue(`node_${nodeId}_${uniqueSuffix()}`, new Set(nodes.map((item) => text(item.uid)).filter(Boolean))),
    id: nodeId,
    operator: operatorId,
    config: cloneRecord(operator?.defaults),
  };
  next.nodes = [...nodes, node];
  if (position) next.layout = writeNodePosition(next.layout, nodeId, position);
  return { ok: true, graph: next, nodeId };
}

export function addTopologyGraphNodeContextual(
  graph: unknown,
  operatorId: string,
  operator: PipelineOperatorDefinition | null,
  operatorsById: Record<string, PipelineOperatorDefinition>,
  context: TopologyAddNodeContext,
  position?: XYPosition,
): TopologyGraphEditResult {
  const added = addTopologyGraphNode(graph, operatorId, operator, position);
  if (!added.ok || !added.nodeId) return added;
  if (context.kind === "edge") {
    return insertTopologyGraphNodeOnEdge(added.graph, added.nodeId, context.edgeId, operatorsById, position);
  }
  if (context.kind === "node") {
    const connected = connectTopologyGraphEdge(
      added.graph,
      { source: context.nodeId, target: added.nodeId, sourceHandle: null, targetHandle: null },
      operatorsById,
    );
    return connected.ok ? { ...connected, nodeId: added.nodeId } : connected;
  }
  return added;
}

function writeNodePosition(layoutValue: unknown, nodeId: string, position: XYPosition): JsonRecord {
  const layout = cloneRecord(layoutValue);
  const nodes = cloneRecord(layout.nodes);
  nodes[nodeId] = { x: Math.round(position.x), y: Math.round(position.y) };
  layout.nodes = nodes;
  return layout;
}

export function updateTopologyGraphNodePosition(
  graph: unknown,
  nodeId: string,
  position: XYPosition,
): TopologyGraphEditResult {
  if (!isTopologyGraphV2(graph)) return SCHEMA_V2_ERROR;
  const next = cloneGraph(graph);
  if (!rawNodes(next).some((node) => text(node.id) === nodeId)) {
    return {
      ok: false,
      message: `Node '${nodeId}' was not found.`,
      messageKey: "core.ui.pipelines.topology.error.node_not_found",
      messageParams: { nodeId },
    };
  }
  next.layout = writeNodePosition(next.layout, nodeId, position);
  return { ok: true, graph: next, nodeId };
}

export function updateTopologyGraphNodePositions(
  graph: unknown,
  positions: Record<string, XYPosition>,
): TopologyGraphEditResult {
  if (!isTopologyGraphV2(graph)) return SCHEMA_V2_ERROR;
  const next = cloneGraph(graph);
  const nodeIds = new Set(rawNodes(next).map((node) => text(node.id)).filter(Boolean));
  const layout = cloneRecord(next.layout);
  const layoutNodes = cloneRecord(layout.nodes);
  for (const [nodeId, position] of Object.entries(positions)) {
    if (!nodeIds.has(nodeId)) continue;
    layoutNodes[nodeId] = { x: Math.round(position.x), y: Math.round(position.y) };
  }
  layout.nodes = layoutNodes;
  next.layout = layout;
  return { ok: true, graph: next };
}

export function insertTopologyGraphNodeOnEdge(
  graph: unknown,
  nodeId: string,
  edgeId: string,
  operatorsById: Record<string, PipelineOperatorDefinition>,
  position?: XYPosition,
): TopologyGraphEditResult {
  if (!isTopologyGraphV2(graph)) return SCHEMA_V2_ERROR;
  const next = cloneGraph(graph);
  const edges = rawEdges(next);
  const edge = edges.find((item) => text(item.uid) === edgeId) ?? null;
  if (!edge) {
    return {
      ok: false,
      message: `Edge '${edgeId}' was not found.`,
      messageKey: "core.ui.pipelines.topology.error.edge_not_found",
      messageParams: { edgeId },
    };
  }
  const source = readEndpoint(edge, "from", "out");
  const target = readEndpoint(edge, "to", "in");
  if (!source || !target) {
    return {
      ok: false,
      message: `Edge '${edgeId}' is incomplete.`,
      messageKey: "core.ui.pipelines.topology.error.edge_not_found",
      messageParams: { edgeId },
    };
  }
  if (source.node === nodeId || target.node === nodeId) {
    return {
      ok: false,
      message: "A node cannot be inserted into one of its own edges.",
      messageKey: "core.ui.pipelines.topology.error.self_connection",
    };
  }
  next.edges = edges.filter((item) => text(item.uid) !== edgeId);
  const first = connectTopologyGraphEdge(
    next,
    { source: source.node, target: nodeId, sourceHandle: source.port, targetHandle: null },
    operatorsById,
  );
  if (!first.ok) return first;
  const second = connectTopologyGraphEdge(
    first.graph,
    { source: nodeId, target: target.node, sourceHandle: null, targetHandle: target.port },
    operatorsById,
  );
  if (!second.ok) return second;
  if (position) second.graph.layout = writeNodePosition(second.graph.layout, nodeId, position);
  return { ok: true, graph: second.graph, nodeId, edgeId: second.edgeId };
}

export function insertAfterPanelStep(
  graph: unknown, uid: string, operatorId: string, initial: JsonRecord,
  operatorsById: Record<string, PipelineOperatorDefinition>,
): TopologyGraphEditResult {
  if (!isTopologyGraphV2(graph)) return SCHEMA_V2_ERROR;
  const matches = rawNodes(graph).filter(node => text(node.uid, text(node.id)) === uid);
  const operator = operatorsById[operatorId];
  if (matches.length !== 1 || !operator) {
    return { ok: false, message: "The step or operator is no longer available.",
      messageKey: "core.ui.pipelines.topology.error.stale_step" };
  }
  const nodeId = text(matches[0].id);
  const outgoing = rawEdges(graph).filter(edge => readEndpoint(edge, "from", "out")?.node === nodeId);
  if (outgoing.length > 1 || !operator.inputs.length || (outgoing.length && !operator.outputs.length)) {
    return { ok: false, message: "Choose a connection in the graph to insert this step.",
      messageKey: "core.ui.pipelines.topology.insert_unavailable" };
  }
  const configured = { ...operator, defaults: { ...operator.defaults, ...initial } };
  if (!outgoing.length) {
    return addTopologyGraphNodeContextual(graph, operatorId, configured, operatorsById, { kind: "node", nodeId });
  }
  const edge = outgoing[0];
  // Legacy drafts can omit the edge uid. Identify only this edge in the cloned graph.
  const edges = rawEdges(graph);
  const edgeId = uniqueValue("panel_input", new Set(edges.map(item => text(item.uid))));
  const draft = { ...graph, edges: edges.map(item => item === edge ? { ...edge, uid: edgeId } : item) };
  const added = addTopologyGraphNodeContextual(draft, operatorId, configured, operatorsById, { kind: "edge", edgeId });
  if (!added.ok) return added;
  // Preserve the original delivery policy and unknown fields at the existing destination.
  added.graph.edges = rawEdges(added.graph).map(item => text(item.uid) === added.edgeId
    ? { ...item, ...cloneRecord(edge), from: item.from } : item);
  return added;
}

export function updateTopologyGraphNodeConfig(
  graph: unknown,
  nodeId: string,
  config: JsonRecord | ((current: JsonRecord) => JsonRecord),
): TopologyGraphEditResult {
  if (!isTopologyGraphV2(graph)) return SCHEMA_V2_ERROR;
  const next = cloneGraph(graph);
  const nodes = rawNodes(next);
  let found = false;
  next.nodes = nodes.map((node) => {
    if (text(node.id) !== nodeId) return node;
    found = true;
    const value = typeof config === "function" ? config(cloneRecord(node.config)) : config;
    return { ...node, config: cloneRecord(value) };
  });
  return found
    ? { ok: true, graph: next, nodeId }
    : {
        ok: false,
        message: `Node '${nodeId}' was not found.`,
        messageKey: "core.ui.pipelines.topology.error.node_not_found",
        messageParams: { nodeId },
      };
}

export function deleteTopologyGraphNode(graph: unknown, nodeId: string): TopologyGraphEditResult {
  if (!isTopologyGraphV2(graph)) return SCHEMA_V2_ERROR;
  const next = cloneGraph(graph);
  const nodes = rawNodes(next);
  if (!nodes.some((node) => text(node.id) === nodeId)) {
    return {
      ok: false,
      message: `Node '${nodeId}' was not found.`,
      messageKey: "core.ui.pipelines.topology.error.node_not_found",
      messageParams: { nodeId },
    };
  }
  next.nodes = nodes.filter((node) => text(node.id) !== nodeId);
  next.edges = rawEdges(next).filter((edge) => {
    const source = readEndpoint(edge, "from", "out");
    const target = readEndpoint(edge, "to", "in");
    return source?.node !== nodeId && target?.node !== nodeId;
  });
  const layout = cloneRecord(next.layout);
  const layoutNodes = cloneRecord(layout.nodes);
  delete layoutNodes[nodeId];
  if (Object.keys(layoutNodes).length > 0) layout.nodes = layoutNodes;
  else delete layout.nodes;
  next.layout = layout;
  return { ok: true, graph: next };
}

export function updateTopologyGraphEdgePolicy(
  graph: unknown,
  edgeId: string,
  patch: TopologyEdgePolicyPatch,
): TopologyGraphEditResult {
  if (!isTopologyGraphV2(graph)) return SCHEMA_V2_ERROR;
  const next = cloneGraph(graph);
  let found = false;
  next.edges = rawEdges(next).map((edge) => {
    if (text(edge.uid) !== edgeId) return edge;
    found = true;
    const traffic = { ...cloneRecord(edge.traffic) };
    const queue = { ...cloneRecord(edge.queue) };
    const backpressure = { ...cloneRecord(edge.backpressure) };
    if (patch.maxItems !== undefined) queue.max_items = positiveInt(patch.maxItems, 1);
    if (patch.dropPolicy !== undefined) queue.drop_policy = patch.dropPolicy;
    if (patch.pressureMode !== undefined) backpressure.mode = patch.pressureMode;
    if (patch.continuous !== undefined) traffic.continuous = patch.continuous;
    if (patch.modality !== undefined) traffic.modality = patch.modality;
    if (patch.semanticClass !== undefined) traffic.semantic_class = patch.semanticClass;
    return { ...edge, traffic, queue, backpressure };
  });
  return found
    ? { ok: true, graph: next, edgeId }
    : {
        ok: false,
        message: `Edge '${edgeId}' was not found.`,
        messageKey: "core.ui.pipelines.topology.error.edge_not_found",
        messageParams: { edgeId },
      };
}

export function deleteTopologyGraphEdge(graph: unknown, edgeId: string): TopologyGraphEditResult {
  if (!isTopologyGraphV2(graph)) return SCHEMA_V2_ERROR;
  const next = cloneGraph(graph);
  const edges = rawEdges(next);
  if (!edges.some((edge) => text(edge.uid) === edgeId)) {
    return {
      ok: false,
      message: `Edge '${edgeId}' was not found.`,
      messageKey: "core.ui.pipelines.topology.error.edge_not_found",
      messageParams: { edgeId },
    };
  }
  next.edges = edges.filter((edge) => text(edge.uid) !== edgeId);
  return { ok: true, graph: next };
}

export function connectTopologyGraphEdge(
  graph: unknown,
  connection: Connection,
  operatorsById: Record<string, PipelineOperatorDefinition>,
): TopologyGraphEditResult {
  if (!isTopologyGraphV2(graph)) return SCHEMA_V2_ERROR;
  const sourceNodeId = text(connection.source);
  const targetNodeId = text(connection.target);
  if (!sourceNodeId || !targetNodeId) {
    return {
      ok: false,
      message: "Connection must have source and target nodes.",
      messageKey: "core.ui.pipelines.topology.error.connection_needs_nodes",
    };
  }
  if (sourceNodeId === targetNodeId) {
    return {
      ok: false,
      message: "A node cannot connect to itself in a DAG.",
      messageKey: "core.ui.pipelines.topology.error.self_connection",
    };
  }

  const next = cloneGraph(graph);
  const nodes = rawNodes(next);
  const edges = rawEdges(next);
  const sourceNode = nodes.find((node) => text(node.id) === sourceNodeId) ?? null;
  const targetNode = nodes.find((node) => text(node.id) === targetNodeId) ?? null;
  if (!sourceNode || !targetNode) {
    return {
      ok: false,
      message: "Connection references a node that no longer exists.",
      messageKey: "core.ui.pipelines.topology.error.connection_missing_node",
    };
  }

  const sourceDefinition = operatorsById[text(sourceNode.operator)] ?? null;
  const targetDefinition = operatorsById[text(targetNode.operator)] ?? null;
  const sourcePort = text(connection.sourceHandle, portName(sourceDefinition, "outputs", "out"));
  const targetPort = text(connection.targetHandle, portName(targetDefinition, "inputs", "in"));

  for (const edge of edges) {
    const source = readEndpoint(edge, "from", "out");
    const target = readEndpoint(edge, "to", "in");
    if (!source || !target) continue;
    if (target.node === targetNodeId && target.port === targetPort) {
      return {
        ok: false,
        message: `${targetNodeId}.${targetPort} already has an incoming edge.`,
        messageKey: "core.ui.pipelines.topology.error.input_taken",
        messageParams: { target: `${targetNodeId}.${targetPort}` },
      };
    }
    if (
      source.node === sourceNodeId &&
      source.port === sourcePort &&
      target.node === targetNodeId &&
      target.port === targetPort
    ) {
      return {
        ok: false,
        message: "This connection already exists.",
        messageKey: "core.ui.pipelines.topology.error.connection_exists",
      };
    }
  }

  if (pathExists(edges, targetNodeId, sourceNodeId)) {
    return {
      ok: false,
      message: "This connection would create a cycle.",
      messageKey: "core.ui.pipelines.topology.error.cycle",
    };
  }

  const newEdgeUid = edgeUid(sourceNodeId, sourcePort, targetNodeId, targetPort, new Set(edges.map((edge) => text(edge.uid)).filter(Boolean)));
  const edge = {
    uid: newEdgeUid,
    from: { node: sourceNodeId, port: sourcePort },
    to: { node: targetNodeId, port: targetPort },
    ...defaultEdgePolicy(sourceDefinition, targetDefinition, targetPort),
  };
  next.edges = [...edges, edge];
  return { ok: true, graph: next, edgeId: newEdgeUid };
}
