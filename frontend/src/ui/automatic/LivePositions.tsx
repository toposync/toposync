import React, { createContext, useContext, useEffect, useState } from "react";
import { fetchLivePositions } from "../../util/api";
import { i18n } from "../../util/i18n";

type Position = { x: number; z: number };
const empty: Position[] = [];
const LivePositions = createContext({ compositionId: "", positions: empty });

export function LivePositionsProvider({ compositionId, children }: React.PropsWithChildren<{ compositionId: string }>) {
  const [state, setState] = useState({ compositionId: "", positions: empty });

  useEffect(() => {
    if (!compositionId) return;
    let timer: ReturnType<typeof setTimeout>;
    let expiry: ReturnType<typeof setTimeout>;
    let pending: AbortController | undefined;
    const clear = () => setState(previous => previous.positions.length ? { compositionId, positions: empty } : previous);

    async function refresh() {
      if (document.hidden) return;
      const controller = new AbortController();
      pending = controller;
      let delay = 5000;
      const started = performance.now();
      const timeout = setTimeout(() => controller.abort(), 3000);
      try {
        const result = await fetchLivePositions(compositionId, controller.signal);
        if (controller.signal.aborted) return;
        if (result.observing) delay = 500;
        const lifetime = 1000 - (performance.now() - started);
        if (lifetime > 0 && result.positions.length) {
          clearTimeout(expiry);
          setState({ compositionId, positions: result.positions });
          expiry = setTimeout(clear, lifetime);
        } else clear();
      } catch {
        if (pending === controller) clear();
      } finally {
        clearTimeout(timeout);
        if (pending === controller) timer = setTimeout(refresh, delay);
      }
    }
    function stop() {
      clearTimeout(timer);
      clearTimeout(expiry);
      pending?.abort();
      pending = undefined;
    }
    function visibilityChanged() {
      stop();
      clear();
      if (!document.hidden) void refresh();
    }
    visibilityChanged();
    document.addEventListener("visibilitychange", visibilityChanged);
    return () => {
      stop();
      document.removeEventListener("visibilitychange", visibilityChanged);
    };
  }, [compositionId]);

  return <LivePositions.Provider value={state}>{children}</LivePositions.Provider>;
}

export function useLivePositions(compositionId?: string) {
  const state = useContext(LivePositions);
  return compositionId && state.compositionId === compositionId ? state.positions : empty;
}

export function LivePositionMarkers({ compositionId, project }: {
  compositionId: string;
  project: (point: Position) => { x: number; y: number };
}) {
  const positions = useLivePositions(compositionId);
  const { locale } = i18n.useI18n();
  return <>{positions.map((point, index) => {
    const screen = project(point);
    return <span key={index} role="img" aria-label={locale === "pt-BR" ? "Pessoa detectada" : "Person detected"}
      style={{ position: "absolute", left: screen.x, top: screen.y, transform: "translate(-50%, -50%)",
        width: 12, height: 12, borderRadius: "50%", background: "#087bca", border: "2px solid white",
        boxShadow: "0 0 0 1px #143d5e, 0 1px 5px #0005", pointerEvents: "none" }} />;
  })}</>;
}
