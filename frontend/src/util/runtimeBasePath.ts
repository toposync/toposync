// Import the helper directly from package source so this file can run before
// webpack module sharing is initialized in development.
import { resolveToposyncUrl } from "../../packages/plugin-api/basePath";

export const CONFIGURATION_DIAGNOSTICS_PATH = "/api/settings/diagnostics";
export const CONFIGURATION_UNAVAILABLE_EVENT = "toposync:configuration-unavailable";

declare global {
  interface Window {
    __toposyncNetworkShimsInstalled?: boolean;
  }
}

function resolveRequestInput(input: RequestInfo | URL): string | null {
  if (typeof input === "string") return resolveToposyncUrl(input);
  if (input instanceof URL) return resolveToposyncUrl(input.toString());
  if (typeof Request !== "undefined" && input instanceof Request) return resolveToposyncUrl(input.url);
  return null;
}

export function installRuntimeNetworkShims(): void {
  if (typeof window === "undefined") return;
  if (window.__toposyncNetworkShimsInstalled) return;
  window.__toposyncNetworkShimsInstalled = true;

  const originalFetch = window.fetch.bind(window);
  window.fetch = ((input: RequestInfo | URL, init?: RequestInit) => {
    const resolved = resolveRequestInput(input);
    if (!resolved) return originalFetch(input as any, init);
    const request = typeof Request !== "undefined" && input instanceof Request ? new Request(resolved, input) : resolved;
    return originalFetch(request, init).then(response => {
      // The header signals a blocked operation without consuming a caller's response body.
      if (response.status === 503 && response.headers.get("X-Toposync-Configuration") === "degraded") {
        const url = new URL(resolved, window.location.href);
        if (!response.redirected && url.origin === window.location.origin &&
            url.pathname.startsWith(resolveToposyncUrl("/api/")) &&
            url.pathname !== resolveToposyncUrl(CONFIGURATION_DIAGNOSTICS_PATH)) {
          window.dispatchEvent(new Event(CONFIGURATION_UNAVAILABLE_EVENT));
        }
      }
      return response;
    });
  }) as typeof window.fetch;

  const OriginalEventSource = window.EventSource;
  if (typeof OriginalEventSource === "function") {
    class PatchedEventSource extends OriginalEventSource {
      constructor(url: string | URL, eventSourceInitDict?: EventSourceInit) {
        super(resolveToposyncUrl(String(url)), eventSourceInitDict);
      }
    }
    Object.defineProperty(PatchedEventSource, "CONNECTING", { value: OriginalEventSource.CONNECTING });
    Object.defineProperty(PatchedEventSource, "OPEN", { value: OriginalEventSource.OPEN });
    Object.defineProperty(PatchedEventSource, "CLOSED", { value: OriginalEventSource.CLOSED });
    window.EventSource = PatchedEventSource as typeof window.EventSource;
  }
}
