import { useCallback, useEffect, useState } from "react";

import { fetchProcessingServerStatus } from "../api/camerasApi";
import { isActiveDetectionModelInstall, readDetectionModelCatalog } from "./visionModelCatalog";

type ModelStatus = { serverId: string; payload: unknown; error: "readDenied" | "unavailable" | null; loading: boolean };

export function useDetectionModelStatus(serverId: string | null, modelId?: string) {
  const [slow, setSlow] = useState(false);
  const [status, setStatus] = useState<ModelStatus | null>(null);
  const [revision, setRevision] = useState(0);
  const refresh = useCallback(() => setRevision((previous) => previous + 1), []);

  useEffect(() => {
    if (!serverId) {
      setStatus(null);
      return;
    }
    const server = serverId;
    const controller = new AbortController();
    let timer: number;
    let failures = 0;

    async function load() {
      const watch = window.setTimeout(() => { if (!controller.signal.aborted) setSlow(true); }, 10000);
      try {
        const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(30000)]);
        const payload = await fetchProcessingServerStatus(server, signal, modelId);
        if (controller.signal.aborted) return;
        failures = 0;
        setStatus({ serverId: server, payload, error: null, loading: false });
        if (readDetectionModelCatalog(payload).some(isActiveDetectionModelInstall)) {
          timer = window.setTimeout(load, 1500);
        }
      } catch (error) {
        if (controller.signal.aborted) return;
        const code = Number((error as { status?: number } | null)?.status);
        setStatus({ serverId: server, payload: null, error: [401, 403].includes(code) ? "readDenied" : "unavailable", loading: false });
        if (error instanceof TypeError || [502, 503, 504].includes(code)) {
          timer = window.setTimeout(load, Math.min(30000, 2000 * 2 ** failures++));
        }
      } finally {
        window.clearTimeout(watch);
        if (!controller.signal.aborted) setSlow(false);
      }
    }

    setSlow(false);
    setStatus({ serverId: server, payload: null, error: null, loading: true });
    void load();
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [serverId, modelId, revision]);

  const current = status?.serverId === serverId ? status : null;
  return { slow, payload: current?.payload ?? null, error: current?.error ?? null, loading: current?.loading ?? Boolean(serverId), refresh };
}
