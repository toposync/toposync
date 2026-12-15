import { getToposyncBasePath, resolveToposyncUrl } from "@toposync/plugin-api";

export type AgentMode = "read" | "operate" | "full";
type Permissions = { images: boolean; sensitive: boolean; mode?: AgentMode };

export type AgentAccess = Permissions & {
  id: string;
  label: string;
  created_at: number;
  last_used_at: number | null;
  expires_at: number;
};

export type AgentRequest = Permissions & { label: string; base_url: string; ttl_days: number; request_id: string };

const agentsPath = "/api/access/agents";
const kitIdPattern = /^[a-f0-9]{32}$/;
const requestIdPattern = /^[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$/;

export function createAgentRequestId(): string {
  const secure = globalThis.crypto;
  if (typeof secure?.randomUUID === "function") return secure.randomUUID();
  // Private HTTP origins can provide getRandomValues without randomUUID.
  if (typeof secure?.getRandomValues !== "function") throw new Error("Secure randomness unavailable");
  const bytes = secure.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = Array.from(bytes, value => value.toString(16).padStart(2, "0")).join("");
  return [hex.slice(0, 8), hex.slice(8, 12), hex.slice(12, 16), hex.slice(16, 20), hex.slice(20)].join("-");
}

export function agentKitId(requestId: string): string {
  if (!requestIdPattern.test(requestId)) throw new Error("Invalid agent request identifier");
  return requestId.replaceAll("-", "");
}

export function agentKitFilename(id: string): string {
  if (!kitIdPattern.test(id)) throw new Error("Invalid agent kit identifier");
  return `toposync-agent-${id}.json`;
}

export function agentReferences(agents: readonly { id: string }[]): Map<string, string> {
  // In lexical order a shared prefix must also match an immediate neighbor.
  const ids = [...new Set(agents.map(agent => agent.id))].sort();
  return new Map(ids.map((id, index) => {
    let prefix = id.slice(0, 8);
    while (prefix.length < id.length &&
      (ids[index - 1]?.startsWith(prefix) || ids[index + 1]?.startsWith(prefix))) {
      prefix = id.slice(0, prefix.length + 1);
    }
    return [id, prefix];
  }));
}

// Home Assistant embeds a session identifier in the ingress path.
function isIngress(path: string): boolean {
  return /\/(?:hassio_ingress|ingress)(?:\/|$)/i.test(path);
}

export function agentBaseUrl(mode: string): string | null {
  if (mode !== "enforced" && mode !== "hybrid") return null;
  const base = getToposyncBasePath();
  if (base.includes("%") || isIngress(base) || isIngress(window.location.pathname)) return null;
  return window.location.origin + (base === "/" ? "" : base);
}

function localAgentHost(host: string): boolean {
  if (host === "localhost" || host === "[::1]" || /^\[f[cd][0-9a-f]{2}:/.test(host)) return true;
  if (!/^\d+\.\d+\.\d+\.\d+$/.test(host)) return false;
  const [first, second] = host.split(".").map(Number);
  return first === 127 || first === 10 || (first === 172 && second >= 16 && second <= 31) ||
    (first === 192 && second === 168);
}

export function validAgentAddress(value: string): boolean {
  if (value.length > 1024) return false;
  try {
    // Inspect the original path before URL normalizes dot segments and numeric hosts.
    const match = /^https?:\/\/(\[[a-f\d:]+\]|[a-z\d.-]+)(?::\d+)?((?:\/[\w.~-]+)*\/?)$/i.exec(value);
    if (!match || isIngress(match[2]) || match[2].split("/").some(part => part === "." || part === "..")) return false;
    const url = new URL(value);
    if (url.port === "0" || (!match[1].startsWith("[") && match[1].toLowerCase() !== url.hostname)) return false;
    return url.protocol === "https:" || localAgentHost(url.hostname);
  } catch {
    return false;
  }
}

async function agentResponse(path: string, init: RequestInit): Promise<Response> {
  const response = await fetch(resolveToposyncUrl(path), { ...init, cache: "no-store", redirect: "error" });
  const json = response.headers.get("Content-Type")?.split(";")[0].trim().toLowerCase() === "application/json";
  if (response.ok && json) return response;
  const error = Object.assign(new Error("Agent request failed"), { status: response.status });
  if (json && init.method === "POST" && response.status === 422) {
    // Only forward a known field name. Validation errors can echo submitted values.
    const body = await response.json().catch(() => null);
    if (Array.isArray(body?.detail)) {
      for (const issue of body.detail) {
        const location = issue?.loc;
        if (Array.isArray(location) && location[0] === "body" && ["label", "base_url", "ttl_days"].includes(location[1])) {
          throw Object.assign(error, { field: location[1] });
        }
      }
    }
  }
  throw error;
}

export async function listAgents(signal?: AbortSignal): Promise<AgentAccess[]> {
  const response = await agentResponse(agentsPath, { signal });
  const data = await response.json();
  // A malformed response cannot establish that a particular kit is absent.
  if (!Array.isArray(data?.agents)) throw new Error("Invalid agent list");
  const seen = new Set<string>();
  return data.agents.map((agent: AgentAccess) => {
    if (typeof agent?.id !== "string" || !kitIdPattern.test(agent.id) || seen.has(agent.id) ||
      typeof agent.label !== "string" || !Number.isFinite(agent.created_at) || !Number.isFinite(agent.expires_at) ||
      (agent.last_used_at !== null && !Number.isFinite(agent.last_used_at)) ||
      (agent.mode !== undefined && !["read", "operate", "full"].includes(agent.mode)) ||
      typeof agent.images !== "boolean" || typeof agent.sensitive !== "boolean") {
      throw new Error("Invalid agent list");
    }
    seen.add(agent.id);
    const { id, label, created_at, expires_at, last_used_at, images, sensitive } = agent;
    return { id, label, created_at, expires_at, last_used_at, images, sensitive, ...(agent.mode ? {mode: agent.mode} : {}) };
  });
}

export async function revokeAgent(id: string, signal?: AbortSignal): Promise<void> {
  const response = await agentResponse(`${agentsPath}/${encodeURIComponent(id)}`, { method: "DELETE", signal });
  if ((await response.json())?.ok !== true) throw new Error("Agent revocation unconfirmed");
}

// Check the attachment in a short-lived scope. JSON parse errors can quote
// fragments of the credential, so never propagate them to the caller.
async function matchesAgentKit(blob: Blob, request: AgentRequest, id: string): Promise<boolean> {
  const base = request.base_url.replace(/\/$/, "");
  const scopes = ["read", ...(request.mode === "operate" || request.mode === "full" ? ["operate"] : []),
    ...(request.mode === "full" ? ["full"] : []), ...(request.images ? ["images"] : []), ...(request.sensitive ? ["sensitive"] : [])];
  try {
    const kit = JSON.parse(await blob.text());
    return kit?.format === (request.mode ? "toposync-agent/v2" : "toposync-agent/v1") && kit.mode === request.mode && kit.id === id &&
      kit.base_url === base && kit.catalog_url === base + "/api/catalog" &&
      kit.authentication?.header === "Authorization" && kit.authentication.scheme === "Bearer" &&
      typeof kit.token === "string" && kit.token.trim().length > 0 && Number.isFinite(kit.expires_at) &&
      Array.isArray(kit.instructions) && kit.instructions.length > 0 &&
      Array.isArray(kit.scopes) && kit.scopes.length === scopes.length &&
      scopes.every(scope => kit.scopes.includes(scope));
  } catch {
    return false;
  }
}

export async function downloadAgentKit(request: AgentRequest, signal?: AbortSignal): Promise<void> {
  if (!validAgentAddress(request.base_url)) throw new Error("Invalid agent address");
  const id = agentKitId(request.request_id);
  const response = await agentResponse(agentsPath, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(request),
    signal,
  });
  if (response.headers.get("X-Toposync-Kit-Id") !== id) throw new Error("Unconfirmed agent kit identifier");
  // Keep the one-time credential out of application state and error messages.
  const blob = await response.blob();
  signal?.throwIfAborted();
  if (!(await matchesAgentKit(blob, request, id))) throw new Error("Invalid agent kit attachment");
  signal?.throwIfAborted();
  const url = URL.createObjectURL(blob);
  try {
    const link = document.createElement("a");
    link.href = url;
    link.download = agentKitFilename(id);
    link.click();
  } finally {
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
}
