import React, { useCallback, useEffect, useRef, useState } from "react";
import type { HostI18n, HostUi, LiveViewFrame } from "@toposync/plugin-api";
import type { CameraSourceConfig } from "../types";
import { fetchCameraSnapshot, probeCameraRtsp } from "../api/camerasApi";
import { prepareVideo, presentedVideo, probeOutcome, videoFailure, type VideoAction, type VideoResult } from "./cameraVideoSetup";

type CheckProps = {
  ui: HostUi;
  t: HostI18n["t"];
  cameraId: string;
  source: CameraSourceConfig;
  startOnMount?: boolean;
  onConfirmed?: () => void;
  onStatus?: (status: VideoResult["stage"]) => void;
  publicationFailure?: ReturnType<typeof videoFailure>;
  onPublished: () => void;
};

/** Mounted only for a saved camera and source. A different selection or save starts a new check. */
export function CameraVideoCheck({ ui, t, cameraId, source, startOnMount, onConfirmed, onStatus, publicationFailure, onPublished }: CheckProps) {
  const Player = ui.LiveViewPlayer;
  const [result, setResult] = useState<VideoResult>({ stage: "inspect" });
  const [photo, setPhoto] = useState("");
  const [request, setRequest] = useState<{ action: VideoAction | "photo" | "diagnose" } | null>(
    startOnMount ? { action: source.ingest.mode === "direct" ? "photo" : "check" } : null,
  );
  const frames = useRef(presentedVideo(cameraId, source.id));
  const receive = useCallback((frame: LiveViewFrame | null) => frames.current.accept(frame, performance.now()), []);
  const { stage, liveViewId } = result;
  const [slow, setSlow] = useState(false);
  const check = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (request) onStatus?.(stage);
  }, [stage, request, onStatus]);

  useEffect(() => {
    if (startOnMount) check.current?.scrollIntoView({ block: "nearest" });
  }, [startOnMount]);

  useEffect(() => {
    if (!request) return;
    const { action } = request;
    const controller = new AbortController();
    const signal = controller.signal;
    let objectUrl = "";
    frames.current = presentedVideo(cameraId, source.id);
    setPhoto("");
    setResult({ stage: "inspect" });
    setSlow(false);
    const waiting = window.setTimeout(() => setSlow(true), 8000);
    const deadline = window.setTimeout(() => {
      controller.abort();
      setResult({ stage: "slow" });
    }, 60000);
    async function check() {
      if (action === "photo") {
        const blob = await fetchCameraSnapshot(cameraId, source.id, signal, true, "decoder");
        if (!signal.aborted) {
          objectUrl = URL.createObjectURL(blob);
          setPhoto(objectUrl);
        }
      } else if (action === "diagnose") {
        const probe = await probeCameraRtsp(cameraId, { source_id: source.id, timeout_ms: 5000 }, signal);
        if (!signal.aborted) setResult({ stage: probeOutcome(probe.status) });
      } else {
        const next = await prepareVideo(cameraId, source, action, signal);
        if (signal.aborted) return;
        if (action === "publish" || action === "retry") onPublished();
        setResult(next);
      }
    }
    void check().catch(error => {
      if (!signal.aborted) setResult({ stage: videoFailure(error, action === "photo" ? "connection" : "service") });
    }).finally(() => {
      window.clearTimeout(waiting);
      window.clearTimeout(deadline);
      if (!signal.aborted) setSlow(false);
    });
    return () => {
      controller.abort();
      window.clearTimeout(waiting);
      window.clearTimeout(deadline);
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [cameraId, source, request, onPublished]);

  useEffect(() => {
    if (stage === "photo") {
      const timer = window.setTimeout(() => setResult({ stage: "stale" }), 30000);
      return () => window.clearTimeout(timer);
    }
    if (!liveViewId) return;
    const start = performance.now();
    const timer = window.setInterval(() => {
      const now = performance.now();
      const recent = frames.current.recent(now);
      if (recent && stage !== "active") setResult({ stage: "active", liveViewId });
      else if (!recent && stage !== "stale" && (stage === "active" || now - start >= 18000)) {
        setResult({ stage: "stale", liveViewId });
      }
    }, 300);
    return () => window.clearInterval(timer);
  }, [liveViewId, stage]);

  if (!request) {
    return <button className="chipButton" type="button" onClick={() => setRequest({ action: source.ingest.mode === "direct" ? "photo" : "check" })}>
      {t("ext.cameras.video.test")}
    </button>;
  }
  const direct = source.ingest.mode === "direct";
  const ready = stage === "active" || stage === "photo";
  const action = stage === "enable" ? "start" : stage === "disabled" ? "publish"
    : direct ? "photo" : "retry";
  const status = stage === "missing" && request.action === "check" && publicationFailure
    ? publicationFailure : slow && stage === "inspect" ? "waiting" : stage;
  return (
    <div ref={check} className="sectionDivider" data-testid="camera-video-check" role="group" aria-labelledby="camera-video-name">
      <div className="modalSectionTitle" id="camera-video-name">{t("ext.cameras.video.saved")} · {source.name}</div>
      <div id="camera-video-status" className="settingsDescription" role="status" aria-atomic="true" style={{ minHeight: "3em" }}>
        {t("ext.cameras.video." + status)}
      </div>
      {liveViewId || photo || stage === "inspect" ? (
        <div role="group" aria-label={t("ext.cameras.video.preview", { source: source.name })}
          style={{ width: "100%", height: "clamp(170px, 34vh, 380px)", background: "#101418", overflow: "hidden", borderRadius: 12 }}>
          {liveViewId && Player ? (
            <Player cameraId={cameraId} sourceId={source.id} liveViewId={liveViewId} active
              context="large" controls={false} onFrame={receive} style={{ height: "100%" }} />
          ) : photo && stage !== "stale" ? (
            <img src={photo} alt={t("ext.cameras.video.photoAlt")}
              style={{ width: "100%", height: "100%", objectFit: "contain" }}
              onLoad={() => setResult({ stage: "photo" })} onError={() => setResult({ stage: "connection" })} />
          ) : null}
        </div>
      ) : null}
      <div className="rowWrap" style={{ minHeight: "3rem" }}>
        {onConfirmed && (liveViewId || photo) ? (
          <button className="primaryButton" type="button" disabled={!ready} aria-describedby="camera-video-status" onClick={() => {
            if (stage === "active" && !frames.current.recent(performance.now())) {
              setResult({ stage: "stale", liveViewId });
              return;
            }
            onConfirmed();
          }}>{t("ext.cameras.video.confirm")}</button>
        ) : null}
        {stage !== "inspect" && stage !== "connecting" && stage !== "active" ? (
          <button className={ready ? "chipButton" : "primaryButton"} type="button" aria-describedby="camera-video-status"
            onClick={() => setRequest({ action })}>{t("ext.cameras.video.action." + action)}</button>
        ) : null}
        {stage === "stale" || stage === "connection" ? (
          <button className="chipButton" type="button" onClick={() => setRequest({ action: "diagnose" })}>
            {t("ext.cameras.video.diagnose")}
          </button>
        ) : null}
        <button type="button" className="chipButton" onClick={() => setRequest(null)}>
          {t("ext.cameras.video.close")}
        </button>
      </div>
    </div>
  );
}
