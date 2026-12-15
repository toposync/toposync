import { useEffect, useMemo, useState } from "react";
import { markToposyncPerformance } from "../../util/performance";

type Load<T> = (signal: AbortSignal, retry: boolean) => Promise<T>;
type Phase = "loading" | "slow" | "ready" | "error";

// The loader identity represents the composition and its render signature.
// Opacity changes alone must not restart a render or detach its images.
export function useRenderManifest<T>(load: Load<T> | null, kind: "image" | "effects") {
  const [retry, setRetry] = useState<{ load: Load<T> | null; attempt: number }>();
  const attempt = retry?.load === load ? retry.attempt : 0;
  const request = useMemo(() => ({ load, attempt }), [load, attempt]);
  const [state, setState] = useState<{ request: typeof request; manifest: T | null; phase: Phase }>();
  const active = state?.request === request ? state : null;
  const phase = active?.phase ?? (load ? "loading" : "ready");

  useEffect(() => {
    setRetry(previous => previous?.load === load ? previous : undefined);
  }, [load]);

  useEffect(() => {
    if (!request.load) {
      setState(undefined);
      return;
    }
    const controller = new AbortController();
    const { signal } = controller;
    let pending = false;
    const run = () => {
      if (signal.aborted || !request.load) return;
      pending = true;
      markToposyncPerformance("render2d-request", { kind, attempt: request.attempt });
      void request.load(signal, request.attempt > 0).then(manifest => {
        pending = false;
        if (signal.aborted) return;
        setState(previous => ({
          request,
          manifest,
          phase: kind === "effects" ? "ready" : previous?.request === request ? previous.phase : "loading",
        }));
      }).catch(() => {
        pending = false;
        // A transport AbortError while the view is still active is a failure.
        if (signal.aborted) return;
        markToposyncPerformance("render2d-request-error", { kind });
        setState({ request, manifest: null, phase: "error" });
      });
    };
    let idle: number | undefined;
    let timeout: number | undefined;
    if (kind === "image") run();
    else if (window.requestIdleCallback) idle = window.requestIdleCallback(run, { timeout: 1000 });
    else timeout = window.setTimeout(run, 250);
    const slow = window.setTimeout(() => {
      setState(previous => {
        if (signal.aborted) return previous;
        if (previous?.request !== request) return { request, manifest: null, phase: "slow" };
        return previous.phase === "loading" ? { ...previous, phase: "slow" } : previous;
      });
    }, 10_000);
    return () => {
      if (pending) markToposyncPerformance("render2d-request-cancelled", { kind });
      controller.abort();
      if (idle !== undefined) window.cancelIdleCallback(idle);
      window.clearTimeout(timeout);
      window.clearTimeout(slow);
    };
  }, [kind, request]);

  function imageFinished(result: "ready" | "error") {
    setState(previous => previous?.request === request && previous.phase !== "error"
      ? { ...previous, phase: result } : previous);
  }

  return {
    manifest: active?.manifest ?? null,
    phase,
    retry: () => setRetry({ load, attempt: attempt + 1 }),
    onError: () => imageFinished("error"),
    onLoad: () => {
      markToposyncPerformance("render2d-base-visible");
      imageFinished("ready");
    },
  };
}
