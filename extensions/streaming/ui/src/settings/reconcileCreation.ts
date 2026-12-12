import type { CreateTransmissionRequest } from "../api/streamingApi";
import type { Transmission } from "../types";

export function normalizeServerId(value: string | undefined): string {
  return String(value || "").trim().toLowerCase() || "local";
}

export type CreateAttempt = CreateTransmissionRequest & {
  outputs: [{ id: string } & NonNullable<CreateTransmissionRequest["outputs"]>[number]];
};

// The panel supplies one output with a unique id. A matching path alone can belong to another writer.
export function reconcileCreation(attempt: CreateAttempt, list: Transmission[]): Transmission | "conflict" | "missing" {
  const output = attempt.outputs[0];
  const candidates = list.filter(item =>
    item.outputs.some(candidate => candidate.id === output.id)
    || (normalizeServerId(item.host_server_id) === attempt.host_server_id && item.path === attempt.path),
  );
  if (candidates.length === 0) return "missing";
  const [item] = candidates;
  const [saved] = item.outputs;
  if (candidates.length !== 1
    || item.outputs.length !== 1
    || saved.id !== output.id
    || item.path !== attempt.path
    || normalizeServerId(item.host_server_id) !== attempt.host_server_id
    || item.name !== attempt.name
    || item.enabled !== attempt.enabled
    || (item.camera_controls?.enabled ?? false) !== (attempt.camera_controls?.enabled ?? false)
    || (item.camera_controls?.camera_id ?? null) !== (attempt.camera_controls?.camera_id ?? null)
    || (item.camera_controls?.camera_source_id ?? null) !== (attempt.camera_controls?.camera_source_id ?? null)
    || saved.protocol !== output.protocol
    || saved.enabled !== output.enabled
    || saved.fps_limit !== output.fps_limit
    || saved.resolution?.width !== output.resolution?.width
    || saved.resolution?.height !== output.resolution?.height) return "conflict";
  return item;
}
