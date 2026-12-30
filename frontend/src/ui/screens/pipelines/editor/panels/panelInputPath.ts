import type { PipelineOperatorDefinition } from "../../../../../util/api";
import type { TopologyEdge } from "../../topology/topologyTypes";
import type { InteractiveStep } from "../../types";
import { isRecord, safeJsonParse } from "../../utils";

type PanelInput = {
  operatorId: string;
  capabilities: readonly string[];
  emitMode?: string;
};

// Topology order is arbitrary. Only follow an unambiguous primary input.
// In the linear editor sinks branch off without replacing the current input.
export function panelInputPath(
  steps: InteractiveStep[],
  index: number,
  operators: Record<string, PipelineOperatorDefinition>,
  edges?: readonly TopologyEdge[],
): PanelInput[] {
  const incoming = new Map<string, TopologyEdge["data"]>();
  for (const { data } of edges ?? []) {
    if (!data || data.targetPort !== "in") continue;
    incoming.set(data.targetNodeId, incoming.has(data.targetNodeId) ? undefined : data);
  }
  const byId = new Map(steps.map(step => [step.nodeId, step]));
  const seen = new Set<string>();
  const path: PanelInput[] = [];
  let current: InteractiveStep | undefined = steps[index];
  while (current && !seen.has(current.nodeId)) {
    seen.add(current.nodeId);
    const edge = incoming.get(current.nodeId);
    current = edges ? edge && byId.get(edge.sourceNodeId) : steps[--index];
    if (!current || seen.has(current.nodeId)) break;
    const { operatorId, configText } = current;
    const definition = operators[operatorId];
    if (!definition) break;
    const capabilities = definition.capabilities ?? [];
    if (!edges && capabilities.includes("sink")) continue;
    const output = definition.outputs?.find(port => port.name === (edge?.sourcePort ?? "out"));
    const field = output?.payload_keys_allowlist_field;
    const properties = definition.config_schema?.properties;
    const mode = isRecord(properties) ? properties.emit_mode : null;
    // Skip unrelated settings and expose only values declared in the public enum.
    let emitMode: string | undefined;
    let restricted = false;
    if (field || isRecord(mode)) {
      const parsed = safeJsonParse(configText || "{}");
      if (!parsed.ok || !isRecord(parsed.data)) break;
      const value = parsed.data.emit_mode ?? definition.defaults?.emit_mode;
      if (typeof value === "string" && isRecord(mode) && Array.isArray(mode.enum) && mode.enum.includes(value)) {
        emitMode = value;
      }
      const keys = field && (parsed.data[field] ?? definition.defaults?.[field]);
      restricted = Array.isArray(keys) && keys.length > 0;
    }
    path.push({ operatorId, capabilities: [...capabilities], emitMode });
    if (!output?.preserves_input_contract || capabilities.includes("source") || restricted) break;
  }
  return path;
}
