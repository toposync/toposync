import { resolveToposyncUrl } from "../../packages/plugin-api/basePath";

export type Preferences = { enabled: boolean; minimum_priority: "high" | "medium" | "low"; revision: number };
const marker = "toposync.desktop.notifications";
let proof = /^#desktop=(\d+\.bind\.[0-9a-f]{64})$/.exec(location.hash)?.[1];
if (proof) history.replaceState(history.state, "", location.pathname + location.search);

export async function desktopRequest<T>(method = "GET", path = "", body?: unknown): Promise<T> {
  const res = await fetch(resolveToposyncUrl("/api/desktop/notifications" + path), {
    method, headers: { "X-Toposync-Desktop": "1", "Content-Type": "application/json" },
    body: JSON.stringify(body), signal: AbortSignal.timeout(10000), cache: "no-store",
  });
  if (!res.ok) throw new Error(String(res.status));
  return res.json();
}

export function isDesktop() {
  if (proof || binding) return true;
  try { return sessionStorage.getItem(marker) === "1"; } catch { return false; }
}

let binding: Promise<Preferences> | undefined;

export function connectDesktop() {
  if (proof) {
    try { sessionStorage.setItem(marker, "1"); } catch { /* Storage may be blocked. */ }
    binding = desktopRequest<Preferences>("POST", "/bind", { proof }).finally(() => { binding = undefined; });
    proof = undefined;
    void binding.catch(() => {}); // Settings offers a retry if the session expired.
  }
}

export function readPreferences() {
  return binding ?? desktopRequest<Preferences>();
}
