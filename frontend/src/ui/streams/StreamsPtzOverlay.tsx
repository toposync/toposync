import React, { useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";
import { createPortal } from "react-dom";

import {
  getStreamingTransmissionCameraPresets,
  getStreamingTransmissionCameraStatus,
  gotoStreamingTransmissionCameraPreset,
  isAbortError,
  moveStreamingTransmissionCamera,
  stopStreamingTransmissionCamera,
  type StreamingTransmissionCameraPreset,
  type StreamingTransmissionCameraStatus,
} from "../../util/api";
import { i18n } from "../../util/i18n";
import { Icon } from "../Icon";

type Props = {
  open: boolean;
  transmissionId: string;
  cameraId?: string | null;
  label: string;
  onClose: () => void;
};

type MoveVector = { pan: number; tilt: number; zoom: number };

const MOVE_REPEAT_MS = 260;
const MOVE_TIMEOUT_S = 0.8;
const DEFAULT_PAN_SPEED = 0.55;
const DEFAULT_TILT_SPEED = 0.55;
const DEFAULT_ZOOM_SPEED = 0.65;
const PRESET_MATCH_PAN_TILT_EPS = 0.02;
const PRESET_MATCH_ZOOM_EPS = 0.03;

// Closing a tile unmounts its overlay. A pending or rejected stop must still
// interlock all variants of the same camera when the user opens it again.
type StopState = { phase: "stopping" | "failed"; repeat: boolean };
const stops = new Map<string, StopState>();
const stopListeners = new Set<() => void>();
function subscribeStops(listener: () => void) {
  stopListeners.add(listener);
  return () => { stopListeners.delete(listener); };
}

async function requestStop(stopKey: string, transmission: string, axes: { pan_tilt: boolean; zoom: boolean }) {
  const current = stops.get(stopKey);
  if (current?.phase === "stopping") {
    // An explicit Stop during a pending request must still cover both axes.
    current.repeat = true;
    return;
  }
  const state: StopState = { phase: "stopping", repeat: false };
  stops.set(stopKey, state);
  stopListeners.forEach(listener => listener());
  do {
    state.repeat = false;
    const acknowledged = await stopStreamingTransmissionCamera(transmission, axes)
      .then(response => response?.ok === true, () => false);
    if (!state.repeat) {
      if (acknowledged) stops.delete(stopKey);
      else state.phase = "failed";
    }
    axes = { pan_tilt: true, zoom: true };
  } while (state.repeat);
  stopListeners.forEach(listener => listener());
}

function clamp(value: number, min: number, max: number): number {
  return Math.max(min, Math.min(max, value));
}

function getFullscreenElement(): Element | null {
  if (typeof document === "undefined") return null;
  const anyDoc = document as any;
  return anyDoc.fullscreenElement || anyDoc.webkitFullscreenElement || anyDoc.mozFullScreenElement || anyDoc.msFullscreenElement || null;
}

function resolvePortalRoot(): HTMLElement | null {
  if (typeof document === "undefined") return null;
  const fullscreen = getFullscreenElement();
  return fullscreen instanceof HTMLElement ? fullscreen : document.body;
}

function isEditableTarget(target: EventTarget | null): boolean {
  if (!target || !(target instanceof Element)) return false;
  const el = target as Element;
  const tag = el.tagName.toLowerCase();
  if (tag === "input" || tag === "textarea" || tag === "select") return true;
  return Boolean((el as any).isContentEditable);
}

function asErrorMessage(error: unknown): string {
  if (error instanceof Error) return error.message;
  return String(error || i18n.t("core.ui.streams.error_unknown", {}, "Unknown error"));
}

function pickMatchingPresetToken(
  presets: StreamingTransmissionCameraPreset[],
  status: StreamingTransmissionCameraStatus | null,
): string | null {
  if (!status) return null;
  const pan = typeof status.pan === "number" ? status.pan : null;
  const tilt = typeof status.tilt === "number" ? status.tilt : null;
  const zoom = typeof status.zoom === "number" ? status.zoom : null;
  if (pan === null || tilt === null) return null;

  let best: { token: string; dist: number } | null = null;
  for (const preset of presets) {
    const pPan = typeof preset.pan === "number" ? preset.pan : null;
    const pTilt = typeof preset.tilt === "number" ? preset.tilt : null;
    if (pPan === null || pTilt === null) continue;
    const pZoom = typeof preset.zoom === "number" ? preset.zoom : null;
    const dz = zoom !== null && pZoom !== null ? (zoom - pZoom) ** 2 : 0;
    const dist = (pan - pPan) ** 2 + (tilt - pTilt) ** 2 + dz;
    if (!best || dist < best.dist) best = { token: String(preset.token || "").trim(), dist };
  }
  const token = best?.token || "";
  if (!token) return null;

  const matchedPreset = presets.find((p) => String(p.token || "").trim() === token) ?? null;
  if (!matchedPreset) return null;
  const pPan = typeof matchedPreset.pan === "number" ? matchedPreset.pan : null;
  const pTilt = typeof matchedPreset.tilt === "number" ? matchedPreset.tilt : null;
  if (pPan === null || pTilt === null) return null;

  const dp = Math.abs(pan - pPan);
  const dt = Math.abs(tilt - pTilt);
  if (dp > PRESET_MATCH_PAN_TILT_EPS || dt > PRESET_MATCH_PAN_TILT_EPS) return null;

  const pZoom = typeof matchedPreset.zoom === "number" ? matchedPreset.zoom : null;
  if (zoom !== null && pZoom !== null) {
    const dz = Math.abs(zoom - pZoom);
    if (dz > PRESET_MATCH_ZOOM_EPS) return null;
  }

  return token;
}

export function StreamsPtzOverlay({ open, cameraId, transmissionId, label, onClose }: Props): React.ReactElement | null {
  const { t } = i18n.useI18n();
  const rootRef = useRef<HTMLDivElement | null>(null);
  const lastTransmissionIdRef = useRef<string>("");
  const [portalRoot, setPortalRoot] = useState(resolvePortalRoot);

  const [position, setPosition] = useState<{ x: number; y: number } | null>(null);
  const [dragging, setDragging] = useState(false);
  const dragRef = useRef<{
    pointerId: number;
    offsetX: number;
    offsetY: number;
    width: number;
    height: number;
  } | null>(null);

  const [presets, setPresets] = useState<StreamingTransmissionCameraPreset[]>([]);
  const [presetsLoading, setPresetsLoading] = useState(false);
  const [presetsError, setPresetsError] = useState<string | null>(null);

  const [status, setStatus] = useState<StreamingTransmissionCameraStatus | null>(null);
  const [statusLoading, setStatusLoading] = useState(false);
  const [statusError, setStatusError] = useState<string | null>(null);

  const [selectedPresetToken, setSelectedPresetToken] = useState("");
  const [commandBusy, setCommandBusy] = useState(false);
  const [commandError, setCommandError] = useState<string | null>(null);
  const [activeMoveId, setActiveMoveId] = useState<string | null>(null);

  const moveVectorRef = useRef<MoveVector | null>(null);
  const moveHeldRef = useRef(false);
  const moveTimerRef = useRef<number | null>(null);
  const moveInFlightRef = useRef(false);
  const stopKey = cameraId?.trim() ? `camera:${cameraId.trim()}` : `transmission:${transmissionId.trim()}`;
  const stopPhase = useSyncExternalStore(subscribeStops, () => stops.get(stopKey)?.phase);
  const statusRefreshTimerRef = useRef<number | null>(null);
  const statusRefreshInFlightRef = useRef(false);
  const statusRefreshAbortControllerRef = useRef<AbortController | null>(null);
  const presetsRef = useRef<StreamingTransmissionCameraPreset[]>([]);
  const ptzEnabledRef = useRef(false);

  const ptzEnabled = open && Boolean(transmissionId.trim());
  useLayoutEffect(() => {
    ptzEnabledRef.current = ptzEnabled;
    return () => {
      ptzEnabledRef.current = false;
      if (statusRefreshTimerRef.current !== null) window.clearTimeout(statusRefreshTimerRef.current);
      statusRefreshAbortControllerRef.current?.abort();
    };
  }, [ptzEnabled, transmissionId]);

  useEffect(() => {
    presetsRef.current = presets;
  }, [presets]);

  useEffect(() => {
    if (typeof document === "undefined") return;

    const update = () => setPortalRoot(resolvePortalRoot());

    document.addEventListener("fullscreenchange", update);
    // Safari legacy.
    document.addEventListener("webkitfullscreenchange" as any, update);
    return () => {
      document.removeEventListener("fullscreenchange", update);
      document.removeEventListener("webkitfullscreenchange" as any, update);
    };
  }, []);

  useEffect(() => {
    if (!open) return;
    const tid = transmissionId.trim();
    if (tid) lastTransmissionIdRef.current = tid;
  }, [open, transmissionId]);

  const overlayStyle = useMemo(() => {
    if (!position) return undefined;
    return { left: `${position.x}px`, top: `${position.y}px`, transform: "none" as const };
  }, [position]);

  const scheduleStatusRefresh = (delayMs: number) => {
    if (!ptzEnabledRef.current) return;
    if (statusRefreshTimerRef.current !== null) {
      window.clearTimeout(statusRefreshTimerRef.current);
      statusRefreshTimerRef.current = null;
    }
    statusRefreshTimerRef.current = window.setTimeout(() => {
      statusRefreshTimerRef.current = null;
      if (!ptzEnabledRef.current) return;
      if (statusRefreshInFlightRef.current) return;
      statusRefreshInFlightRef.current = true;
      void (async () => {
        statusRefreshAbortControllerRef.current?.abort();
        const controller = new AbortController();
        statusRefreshAbortControllerRef.current = controller;
        try {
          const tid = lastTransmissionIdRef.current || transmissionId.trim();
          if (!tid) return;
          const refreshed = await getStreamingTransmissionCameraStatus(tid, { signal: controller.signal });
          if (controller.signal.aborted) return;
          const nextStatus = refreshed.status ?? null;
          setStatus(nextStatus);
          const matched = pickMatchingPresetToken(presetsRef.current, nextStatus);
          setSelectedPresetToken(matched || "");
        } catch (error) {
          if (isAbortError(error)) return;
          // ignore
        } finally {
          if (statusRefreshAbortControllerRef.current === controller) statusRefreshAbortControllerRef.current = null;
          statusRefreshInFlightRef.current = false;
        }
      })();
    }, Math.max(0, delayMs));
  };

  const stopMove = async (options?: { force?: boolean }): Promise<void> => {
    const force = options?.force === true;
    const shouldStop =
      force ||
      moveHeldRef.current ||
      moveVectorRef.current !== null ||
      moveTimerRef.current !== null;

    const vec = moveVectorRef.current;
    const inferredPanTilt = Boolean(vec && (Math.abs(vec.pan) > 1e-6 || Math.abs(vec.tilt) > 1e-6));
    const inferredZoom = Boolean(vec && Math.abs(vec.zoom) > 1e-6);
    const panTiltToStop = force ? true : inferredPanTilt || (vec === null && shouldStop);
    const zoomToStop = force ? true : inferredZoom;

    setActiveMoveId(null);
    moveHeldRef.current = false;
    moveVectorRef.current = null;
    if (moveTimerRef.current !== null) {
      window.clearInterval(moveTimerRef.current);
      moveTimerRef.current = null;
    }
    if (!shouldStop) return;
    if (!panTiltToStop && !zoomToStop) return;
    const tid = lastTransmissionIdRef.current || transmissionId.trim();
    if (!tid) return;
    await requestStop(stopKey, tid, { pan_tilt: panTiltToStop, zoom: zoomToStop });

    // After a stop, refresh status once (debounced) to keep preset selection accurate.
    scheduleStatusRefresh(350);
  };

  const sendMove = async (): Promise<void> => {
    if (!ptzEnabled) return;
    const tid = transmissionId.trim();
    if (!tid || stops.has(stopKey) || document.visibilityState !== "visible") return;
    const vec = moveVectorRef.current;
    if (!vec || !moveHeldRef.current) return;
    if (moveInFlightRef.current) return;

    moveInFlightRef.current = true;
    try {
      await moveStreamingTransmissionCamera(tid, {
        pan: clamp(vec.pan, -1, 1),
        tilt: clamp(vec.tilt, -1, 1),
        zoom: clamp(vec.zoom, -1, 1),
        timeout_s: MOVE_TIMEOUT_S,
      });
      setCommandError(null);
    } catch (error) {
      setCommandError(asErrorMessage(error));
      // If we can't move, stop repeating to avoid flooding the backend/device.
      void stopMove();
    } finally {
      moveInFlightRef.current = false;
    }
  };

  const startMove = (vec: MoveVector, moveId: string, pulse = false): void => {
    if (!ptzEnabled || document.visibilityState !== "visible" || stops.has(stopKey)) return;
    if (moveHeldRef.current || moveInFlightRef.current || commandBusy) return;
    // Manual moves put the camera in a custom position, so do not keep a preset selected.
    setSelectedPresetToken("");
    setActiveMoveId(moveId);
    moveHeldRef.current = true;
    moveVectorRef.current = vec;
    void sendMove();
    if (pulse) {
      // A keyboard/assistive click has no pointer-up to stop the motor.
      moveTimerRef.current = window.setTimeout(() => void stopMove(), 150);
    } else if (moveTimerRef.current === null) {
      moveTimerRef.current = window.setInterval(() => {
        if (!moveHeldRef.current || !moveVectorRef.current) return;
        void sendMove();
      }, MOVE_REPEAT_MS);
    }
  };

  useEffect(() => {
    if (!open) {
      if (statusRefreshTimerRef.current !== null) {
        window.clearTimeout(statusRefreshTimerRef.current);
        statusRefreshTimerRef.current = null;
      }
      statusRefreshAbortControllerRef.current?.abort();
      return;
    }
    setPosition(null);
    setDragging(false);
    setCommandError(null);
    setSelectedPresetToken("");
    rootRef.current?.focus?.();
    if (statusRefreshTimerRef.current !== null) {
      window.clearTimeout(statusRefreshTimerRef.current);
      statusRefreshTimerRef.current = null;
    }
    statusRefreshAbortControllerRef.current?.abort();
  }, [open, transmissionId]);

  useEffect(() => {
    if (!open || !transmissionId.trim()) return;
    let cancelled = false;
    const controller = new AbortController();

    setPresetsLoading(true);
    setPresetsError(null);
    setPresets([]);
    setStatusLoading(true);
    setStatusError(null);
    setStatus(null);

    void (async () => {
      try {
        const [presetsRes, statusRes] = await Promise.allSettled([
          getStreamingTransmissionCameraPresets(transmissionId, { signal: controller.signal }),
          getStreamingTransmissionCameraStatus(transmissionId, { signal: controller.signal }),
        ]);

        if (cancelled || controller.signal.aborted) return;

        const nextPresets =
          presetsRes.status === "fulfilled" && Array.isArray(presetsRes.value.presets) ? presetsRes.value.presets : [];
        setPresets(nextPresets);
        if (presetsRes.status === "rejected" && !isAbortError(presetsRes.reason)) setPresetsError(asErrorMessage(presetsRes.reason));

        const nextStatus =
          statusRes.status === "fulfilled" && statusRes.value && typeof statusRes.value.status === "object"
            ? statusRes.value.status
            : null;
        setStatus(nextStatus);
        if (statusRes.status === "rejected" && !isAbortError(statusRes.reason)) setStatusError(asErrorMessage(statusRes.reason));

        const selected = pickMatchingPresetToken(nextPresets, nextStatus);
        setSelectedPresetToken(selected || "");
      } finally {
        if (!cancelled) {
          setPresetsLoading(false);
          setStatusLoading(false);
        }
      }
    })();

    return () => {
      cancelled = true;
      controller.abort();
    };
  }, [open, transmissionId]);

  useEffect(() => {
    if (open) return;
    void stopMove();
  }, [open]);

  useLayoutEffect(() => {
    if (!open) return;

    const onKeyDown = (event: KeyboardEvent) => {
      if (!ptzEnabled) return;
      if (event.defaultPrevented) return;
      if (!(event.target instanceof Node) || !rootRef.current?.contains(event.target)) return;
      if (isEditableTarget(event.target)) return;

      if (event.key === "Escape") {
        event.preventDefault();
        onClose();
        return;
      }

      const key = event.key;
      if (key !== "ArrowUp" && key !== "ArrowDown" && key !== "ArrowLeft" && key !== "ArrowRight") return;
      if (event.repeat) return;

      event.preventDefault();
      if (key === "ArrowUp") startMove({ pan: 0, tilt: DEFAULT_TILT_SPEED, zoom: 0 }, "up");
      if (key === "ArrowDown") startMove({ pan: 0, tilt: -DEFAULT_TILT_SPEED, zoom: 0 }, "down");
      if (key === "ArrowLeft") startMove({ pan: -DEFAULT_PAN_SPEED, tilt: 0, zoom: 0 }, "left");
      if (key === "ArrowRight") startMove({ pan: DEFAULT_PAN_SPEED, tilt: 0, zoom: 0 }, "right");
    };

    const onKeyUp = (event: KeyboardEvent) => {
      if (!ptzEnabled || !moveHeldRef.current) return;
      const key = event.key;
      if (key !== "ArrowUp" && key !== "ArrowDown" && key !== "ArrowLeft" && key !== "ArrowRight") return;
      event.preventDefault();
      void stopMove();
    };

    const onOutsideClick = (event: MouseEvent) => {
      if (event.target instanceof Node && !rootRef.current?.contains(event.target)) onClose();
    };

    const onWindowBlur = () => {
      void stopMove();
    };

    const onVisibility = () => {
      if (document.visibilityState !== "visible") void stopMove();
    };

    window.addEventListener("click", onOutsideClick, true);
    window.addEventListener("keydown", onKeyDown, true);
    window.addEventListener("keyup", onKeyUp, true);
    window.addEventListener("blur", onWindowBlur);
    window.addEventListener("pagehide", onWindowBlur);
    document.addEventListener("visibilitychange", onVisibility);
    return () => {
      window.removeEventListener("click", onOutsideClick, true);
      window.removeEventListener("keydown", onKeyDown, true);
      window.removeEventListener("keyup", onKeyUp, true);
      window.removeEventListener("blur", onWindowBlur);
      window.removeEventListener("pagehide", onWindowBlur);
      document.removeEventListener("visibilitychange", onVisibility);
      void stopMove();
    };
  }, [open, onClose, ptzEnabled, transmissionId, commandBusy, stopKey]);

  if (!open) return null;

  const headerTitle = label || transmissionId;
  const presetOptions = presets.filter((p) => String(p.token || "").trim());

  const handlePresetChange = async (token: string) => {
    const next = String(token || "").trim();
    setSelectedPresetToken(next);
    if (!ptzEnabled || !next || document.visibilityState !== "visible" || commandBusy || stops.has(stopKey) || moveHeldRef.current) return;

    setCommandBusy(true);
    setCommandError(null);
    try {
      await gotoStreamingTransmissionCameraPreset(transmissionId, next);
      setCommandError(null);
      statusRefreshAbortControllerRef.current?.abort();
      const controller = new AbortController();
      statusRefreshAbortControllerRef.current = controller;
      try {
        const refreshed = await getStreamingTransmissionCameraStatus(transmissionId, { signal: controller.signal });
        if (controller.signal.aborted) return;
        setStatus(refreshed.status ?? null);
      } catch (error) {
        if (isAbortError(error)) return;
        // ignore
      } finally {
        if (statusRefreshAbortControllerRef.current === controller) statusRefreshAbortControllerRef.current = null;
      }
    } catch (error) {
      setCommandError(asErrorMessage(error));
    } finally {
      setCommandBusy(false);
    }
  };

  const handleDragStart = (event: React.PointerEvent<HTMLDivElement>) => {
    if (!rootRef.current) return;
    if (event.button !== 0) return;
    if (isEditableTarget(event.target)) return;
    const target = event.target as Element | null;
    if (target && target.closest("button, a, select, input, textarea")) return;
    const rect = rootRef.current.getBoundingClientRect();
    const pointerId = event.pointerId;
    try {
      event.currentTarget.setPointerCapture(pointerId);
    } catch {
      // ignore
    }

    dragRef.current = {
      pointerId,
      offsetX: event.clientX - rect.left,
      offsetY: event.clientY - rect.top,
      width: rect.width,
      height: rect.height,
    };
    setDragging(true);
    setPosition({ x: rect.left, y: rect.top });
  };

  const handleDragMove = (event: React.PointerEvent<HTMLDivElement>) => {
    const drag = dragRef.current;
    if (!drag) return;
    if (event.pointerId !== drag.pointerId) return;

    const margin = 10;
    const maxX = Math.max(margin, window.innerWidth - margin - drag.width);
    const maxY = Math.max(margin, window.innerHeight - margin - drag.height);
    const x = clamp(event.clientX - drag.offsetX, margin, maxX);
    const y = clamp(event.clientY - drag.offsetY, margin, maxY);
    setPosition({ x, y });
  };

  const handleDragEnd = (event: React.PointerEvent<HTMLDivElement>) => {
    const drag = dragRef.current;
    if (!drag) return;
    if (event.pointerId !== drag.pointerId) return;
    dragRef.current = null;
    setDragging(false);
    try {
      event.currentTarget.releasePointerCapture(event.pointerId);
    } catch {
      // ignore
    }
  };

  const makeMoveHandlers = (vec: MoveVector, moveId: string) => ({
    "aria-disabled": Boolean(stopPhase || commandBusy),
    onClick: (event: React.MouseEvent<HTMLButtonElement>) => {
      if (event.detail === 0) startMove(vec, moveId, true);
    },
    onKeyDown: (event: React.KeyboardEvent<HTMLButtonElement>) => {
      if (event.repeat && (event.key === "Enter" || event.key === " ")) event.preventDefault();
    },
    onPointerDown: (event: React.PointerEvent<HTMLButtonElement>) => {
      if (!ptzEnabled || !event.isPrimary || event.button !== 0 || stopPhase || commandBusy) return;
      event.preventDefault();
      try {
        event.currentTarget.setPointerCapture(event.pointerId);
      } catch {
        // ignore
      }
      startMove(vec, moveId);
    },
    onPointerUp: (event: React.PointerEvent<HTMLButtonElement>) => {
      event.preventDefault();
      void stopMove();
      try {
        event.currentTarget.releasePointerCapture(event.pointerId);
      } catch {
        // ignore
      }
    },
    onPointerCancel: () => {
      void stopMove();
    },
    onLostPointerCapture: () => {
      void stopMove();
    },
  });

  const padButtons = [
    { id: "up", label: t("core.ui.streams.ptz.up", {}, "Up"), icon: "chevron-up", vec: { pan: 0, tilt: DEFAULT_TILT_SPEED, zoom: 0 } },
    { id: "left", label: t("core.ui.streams.ptz.left", {}, "Left"), icon: "chevron-left", vec: { pan: -DEFAULT_PAN_SPEED, tilt: 0, zoom: 0 } },
    { id: "right", label: t("core.ui.streams.ptz.right", {}, "Right"), icon: "chevron-right", vec: { pan: DEFAULT_PAN_SPEED, tilt: 0, zoom: 0 } },
    { id: "down", label: t("core.ui.streams.ptz.down", {}, "Down"), icon: "chevron-down", vec: { pan: 0, tilt: -DEFAULT_TILT_SPEED, zoom: 0 } },
    { id: "zoom_in", label: t("core.ui.streams.ptz.zoom_in", {}, "Zoom in"), icon: "plus", vec: { pan: 0, tilt: 0, zoom: DEFAULT_ZOOM_SPEED } },
    { id: "zoom_out", label: t("core.ui.streams.ptz.zoom_out", {}, "Zoom out"), icon: "minus", vec: { pan: 0, tilt: 0, zoom: -DEFAULT_ZOOM_SPEED } },
  ];

  const content = (
    <div
      ref={rootRef}
      className={["streamsPtzOverlay", dragging ? "isDragging" : ""].filter(Boolean).join(" ")}
      role="dialog"
      aria-label={t("core.ui.streams.ptz.title", {}, "Camera controls")}
      tabIndex={-1}
      style={overlayStyle as any}
    >
      <div
        className="streamsPtzHeader"
        onPointerDown={handleDragStart}
        onPointerMove={handleDragMove}
        onPointerUp={handleDragEnd}
        onPointerCancel={handleDragEnd}
      >
        <div className="streamsPtzTitle">{headerTitle}</div>
        <button
          type="button"
          className="iconButton streamsPtzCloseButton"
          aria-label={t("core.actions.close", {}, "Close")}
          title={t("core.actions.close", {}, "Close")}
          onClick={() => onClose()}
        >
          <Icon name="xmark" />
        </button>
      </div>

      <div className="streamsPtzBody">
        <div className="streamsPtzPad">
          <div />
          <button
            type="button"
            className={["iconButton", "streamsPtzPadButton", activeMoveId === "up" ? "isActive" : ""].filter(Boolean).join(" ")}
            aria-label={padButtons[0].label}
            title={padButtons[0].label}
            {...makeMoveHandlers(padButtons[0].vec, "up")}
          >
            <Icon name={padButtons[0].icon} />
          </button>
          <div />

          <button
            type="button"
            className={["iconButton", "streamsPtzPadButton", activeMoveId === "left" ? "isActive" : ""].filter(Boolean).join(" ")}
            aria-label={padButtons[1].label}
            title={padButtons[1].label}
            {...makeMoveHandlers(padButtons[1].vec, "left")}
          >
            <Icon name={padButtons[1].icon} />
          </button>

          <button
            type="button"
            className="iconButton streamsPtzPadButton streamsPtzPadCenter"
            aria-label={t("core.ui.streams.ptz.stop", {}, "Stop")}
            title={t("core.ui.streams.ptz.stop", {}, "Stop")}
            onClick={() => void stopMove({ force: true })}
          >
            <Icon name="hand" />
          </button>

          <button
            type="button"
            className={["iconButton", "streamsPtzPadButton", activeMoveId === "right" ? "isActive" : ""].filter(Boolean).join(" ")}
            aria-label={padButtons[2].label}
            title={padButtons[2].label}
            {...makeMoveHandlers(padButtons[2].vec, "right")}
          >
            <Icon name={padButtons[2].icon} />
          </button>

          <div />
          <button
            type="button"
            className={["iconButton", "streamsPtzPadButton", activeMoveId === "down" ? "isActive" : ""].filter(Boolean).join(" ")}
            aria-label={padButtons[3].label}
            title={padButtons[3].label}
            {...makeMoveHandlers(padButtons[3].vec, "down")}
          >
            <Icon name={padButtons[3].icon} />
          </button>
          <div />
        </div>

        <div className="streamsPtzSide">
          <div className="streamsPtzFieldLabel">{t("core.ui.streams.ptz.preset", {}, "Preset")}</div>
          <select
            className="input streamsPtzSelect"
            value={selectedPresetToken}
            disabled={presetsLoading || commandBusy || !!stopPhase || !!activeMoveId || presetOptions.length === 0}
            onChange={(event) => void handlePresetChange(event.target.value)}
          >
            {presetOptions.length > 0 ? (
              <option value="">
                {t("core.ui.streams.ptz.custom_position", {}, "Current position (custom)")}
              </option>
            ) : null}
            {presetOptions.length === 0 ? (
              <option value="">
                {presetsLoading
                  ? t("core.ui.streams.ptz.loading", {}, "Loading…")
                  : t("core.ui.streams.ptz.no_presets", {}, "No presets")}
              </option>
            ) : null}
            {presetOptions.map((preset) => {
              const token = String(preset.token || "").trim();
              const name = String(preset.name || "").trim();
              return (
                <option key={token} value={token}>
                  {name || token}
                </option>
              );
            })}
          </select>

          <div className="streamsPtzZoomRow">
            <button
              type="button"
              className={["iconButton", "streamsPtzZoomButton", activeMoveId === "zoom_in" ? "isActive" : ""].filter(Boolean).join(" ")}
              aria-label={padButtons[4].label}
              title={padButtons[4].label}
              {...makeMoveHandlers(padButtons[4].vec, "zoom_in")}
            >
              <Icon name={padButtons[4].icon} />
            </button>
            <button
              type="button"
              className={["iconButton", "streamsPtzZoomButton", activeMoveId === "zoom_out" ? "isActive" : ""].filter(Boolean).join(" ")}
              aria-label={padButtons[5].label}
              title={padButtons[5].label}
              {...makeMoveHandlers(padButtons[5].vec, "zoom_out")}
            >
              <Icon name={padButtons[5].icon} />
            </button>
          </div>

          <div className="streamsPtzMeta">
            {stopPhase === "stopping" && <span role="status">{t("core.ui.streams.ptz.stopping")}</span>}
            {stopPhase === "failed" && <span className="streamsPtzError" role="alert">{t("core.ui.streams.ptz.stop_failed")}</span>}
            {!stopPhase && statusLoading ? t("core.ui.streams.ptz.status_loading", {}, "Loading camera status…") : null}
            {!stopPhase && !statusLoading && (presetsError || statusError || commandError) ? (
              <span className="streamsPtzError">{presetsError || statusError || commandError}</span>
            ) : null}
          </div>
        </div>
      </div>
    </div>
  );

  // When a tile is fullscreen, only that element's subtree is visible. Render within it.
  return portalRoot ? createPortal(content, portalRoot) : content;
}
