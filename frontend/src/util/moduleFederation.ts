import { resolveToposyncUrl, type ToposyncHost } from "@toposync/plugin-api";

declare const __webpack_init_sharing__: (scope: string) => Promise<void>;
declare const __webpack_share_scopes__: { default: object };

export type ActivateExtension = (host: ToposyncHost) => void | Promise<void>;
type Container = {
  init(shareScope: object): Promise<void>;
  get(module: string): Promise<() => { activate?: ActivateExtension }>;
};

export class RemoteTransportError extends Error {}

export function sharedLoad<K, T>(cache: Map<K, Promise<T>>, key: K, load: () => Promise<T>): Promise<T> {
  const existing = cache.get(key);
  if (existing) return existing;
  const attempt = Promise.resolve().then(load);
  cache.set(key, attempt);
  void attempt.catch(() => {
    if (cache.get(key) === attempt) cache.delete(key);
  });
  return attempt;
}

const scripts = new Map<string, Promise<void>>();
const sharing = new Map<string, Promise<void>>();
type Modules = Map<string, Promise<ActivateExtension>>;
const containers = new WeakMap<Container, Map<object, Promise<Modules>>>();

function loadRemoteEntry(url: string): Promise<void> {
  return sharedLoad(scripts, url, () => new Promise<void>((resolve, reject) => {
    const script = document.createElement("script");
    script.src = url;
    script.async = true;
    script.onload = () => resolve();
    script.onerror = () => {
      script.remove();
      reject(new RemoteTransportError("remote_entry_unavailable"));
    };
    document.head.appendChild(script);
  }));
}

export async function loadRemoteActivate(
  remoteEntryUrl: string,
  scope: string,
  module: string,
): Promise<ActivateExtension> {
  await sharedLoad(sharing, "default", () => __webpack_init_sharing__("default"));
  await loadRemoteEntry(resolveToposyncUrl(remoteEntryUrl));

  const container = Reflect.get(window, scope) as Container | undefined;
  if (!container || typeof container.init !== "function" || typeof container.get !== "function") {
    throw new Error("invalid_remote_container");
  }
  const shareScope = __webpack_share_scopes__.default;
  let scopes = containers.get(container);
  if (!scopes) {
    scopes = new Map();
    containers.set(container, scopes);
  }
  const modules = await sharedLoad(scopes, shareScope, async () => {
    await container.init(shareScope);
    return new Map<string, Promise<ActivateExtension>>();
  });
  return sharedLoad(modules, module, async () => {
    let factory;
    try {
      factory = await container.get(module);
    } catch (error) {
      const chunk = error as { name?: string; type?: string };
      if (chunk?.name === "ChunkLoadError" && chunk.type === "error") {
        throw new RemoteTransportError("remote_chunk_unavailable");
      }
      throw error;
    }
    const entry = factory();
    if (typeof entry?.activate !== "function") throw new Error("missing_remote_activate");
    return entry.activate;
  });
}
