import { useCallback, useEffect, useRef, useState } from "react";

import { applyEngineRevision, fetchEngineStatus, fetchTransmissions, reconcileStreams } from "../api/streamingApi";
import { normalizeServerId } from "./reconcileCreation";
import type { EngineStatusResponse, StreamingDestinationStatus, Transmission } from "../types";

type Failure = "denied" | "conflict" | "invalid" | "unavailable" | "unknown";
type Change = { kind: "saved" | "deleted" | "settings"; remote: boolean };

export function streamFailure(error: unknown): Failure {
  const { status, code, message } = (error || {}) as { status?: number; code?: string; message?: string };
  if (status === 401 || status === 403) return "denied";
  if (status === 409) return "conflict";
  if (status === 400 || status === 422) return "invalid";
  if (status === 503 && (code ?? message) === "config_unavailable") return "unavailable";
  return "unknown";
}

function isConfirmed(destination: StreamingDestinationStatus): boolean {
  return !!destination.desired_revision && destination.applied_revision === destination.desired_revision
    && (destination.application_state === "applied" || destination.application_state === "stopped");
}

async function readTransmissions(signal: AbortSignal): Promise<Transmission[]> {
  const list = await fetchTransmissions(signal);
  if (!Array.isArray(list) || !list.every(item => item?.id && Array.isArray(item.outputs))) throw new Error();
  return list;
}

// An older read must never undo a confirmed write, even if it finishes after the new read.
function useCurrentRead<T>(load: (signal: AbortSignal) => Promise<T>, initial: T, interval?: number) {
  const [value, setValue] = useState(initial);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<Failure | null>(null);
  const request = useRef<AbortController | null>(null);
  const disposed = useRef(false);

  const refresh = useCallback(async (background = false) => {
    if (disposed.current || (background && request.current)) return null;
    request.current?.abort();
    const controller = new AbortController();
    request.current = controller;
    if (!background) setLoading(true);
    try {
      const payload = await load(controller.signal);
      if (controller.signal.aborted) return null;
      setValue(payload);
      setError(null);
      return payload;
    } catch (error) {
      if (!controller.signal.aborted) setError(streamFailure(error));
      return null;
    } finally {
      if (request.current === controller) {
        request.current = null;
        setLoading(false);
      }
    }
  }, [load]);

  useEffect(() => {
    disposed.current = false;
    void refresh();
    return () => {
      disposed.current = true;
      request.current?.abort();
    };
  }, [refresh]);

  useEffect(() => {
    if (!interval || error === "denied") return;
    const timer = window.setInterval(() => {
      if (document.visibilityState !== "hidden") void refresh(true);
    }, interval);
    return () => window.clearInterval(timer);
  }, [interval, refresh, error]);

  const replace = (payload: T) => {
    request.current?.abort();
    request.current = null;
    setValue(payload);
    setLoading(false);
    setError(null);
  };
  return { value, setValue, replace, refresh, loading, error };
}

export function useStreamApplication() {
  const engine = useCurrentRead<EngineStatusResponse | null>(fetchEngineStatus, null, 5000);
  const list = useCurrentRead<Transmission[]>(readTransmissions, []);
  const [change, setChange] = useState<Change | null>(null);
  const [action, setAction] = useState<"apply" | "reconcile" | null>(null);
  const applying = action !== null;
  const [requested, setRequested] = useState(false);
  const [applyError, setApplyError] = useState<Failure | null>(null);
  const [writeDenied, setWriteDenied] = useState(false);

  function saved(kind: Change["kind"], host = "local", refreshList = true) {
    setChange({ kind, remote: host !== normalizeServerId(engine.value?.host_server_id) });
    setApplyError(null);
    if (refreshList) void list.refresh();
    engine.replace(null);
    void engine.refresh();
  }

  const status = engine.error ? null : engine.value;
  const denied = writeDenied || engine.error === "denied" || list.error === "denied";
  const canWrite = !denied && status?.can_write_settings !== false;
  const canApply = canWrite && !change?.remote && !!status?.desired_revision
    && (status.application_state === "failed" || status.application_state === "pending")
    && status.application_reason !== "applying";

  const canReconcile = canWrite && !!status?.pipeline_reconciliation_pending;

  async function retry(operation: "apply" | "reconcile", afterReconcile?: () => void) {
    if (!status || applying || !(operation === "apply" ? canApply : canReconcile)) return;
    setRequested(true);
    setAction(operation);
    setApplyError(null);
    try {
      if (operation === "apply") await applyEngineRevision(status.desired_revision);
      else await reconcileStreams();
    } catch (error) {
      const failure = streamFailure(error);
      setApplyError(failure);
      if (failure === "denied") {
        setWriteDenied(true);
        return;
      }
      if (failure === "conflict" && operation === "apply") void list.refresh();
    } finally {
      setAction(null);
    }
    if (operation === "reconcile") {
      void list.refresh();
      afterReconcile?.();
    }
    // The revision may already have changed. Confirm the current state even on a lost response.
    engine.replace(null);
    void engine.refresh();
  }

  function writeFailure(error: unknown) {
    const failure = streamFailure(error);
    if (failure === "denied") setWriteDenied(true);
    return "ext.streaming.application." + failure;
  }

  return { list, engine, status, change, saved, requested, action, applying, applyError, retry, canApply, canReconcile, denied, writeFailure };
}

export function StreamApplicationNotice({
  application, busy, afterReconcile, t,
}: {
  application: ReturnType<typeof useStreamApplication>;
  busy: boolean;
  afterReconcile: () => void;
  t: (key: string) => string;
}) {
  const { status, change, engine, list, requested, applying, action, applyError, denied, canApply, canReconcile, retry } = application;
  const notice = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (change) notice.current?.focus();
  }, [change]);

  const text = (key: string) => t("ext.streaming.application." + key);
  const state = status?.application_state;
  const reason = status?.application_reason;
  const pending = state === "pending" || state === "failed";
  const confirmed = status && isConfirmed(status);
  const otherPending = status?.remote_destinations?.some(item => !isConfirmed(item));
  const needsReconciliation = status?.pipeline_reconciliation_pending;
  if (!change && !requested && !denied && !list.error && !otherPending && !needsReconciliation && (confirmed || engine.loading)) return null;

  const messages: string[] = [];
  if (change) messages.push(text(change.kind));
  if (change?.remote) messages.push(text("remote"));
  else if (action === "apply" || (engine.loading && !status)) messages.push(text("checking"));
  else if (confirmed) messages.push(text(status.application_state));
  else if (pending) messages.push(text(state), ...(reason ? [text(reason)] : []));
  else if (engine.error !== "denied") messages.push(text("unconfirmed"));
  if (otherPending && !change?.remote) messages.push(text("remote"));
  if (needsReconciliation) messages.push(text(canReconcile ? "reconciliation" : "reconciliation_denied"));
  if (denied) messages.push(text("denied"));
  else if (!confirmed && applyError === "conflict") messages.push(text("changed"));
  else if (!confirmed && applyError) messages.push(text("retry_failed"));
  else if (needsReconciliation && applyError) messages.push(text("reconciliation_failed"));
  if (list.error && list.error !== "denied") messages.push(text("list_error"));

  const check = !denied && (list.error || needsReconciliation || (!change?.remote && !confirmed && !applying));
  const attention = denied || list.error || needsReconciliation || (!change?.remote && !confirmed && (engine.error || applyError || state === "failed"));
  return (
    <div className="card streamingApplication" tabIndex={-1} ref={notice}>
      <div className="cardBody rowWrap" style={{ flexDirection: "row", gap: 10 }}>
        <div style={{ flex: "1 1 20rem" }} role={attention ? "alert" : "status"} aria-live={attention ? "assertive" : "polite"}>
          {messages.join(" ")}
        </div>
        {check && (
          <button type="button" className="chipButton" disabled={engine.loading || list.loading || applying} onClick={() => {
            if (list.error) void list.refresh();
            if (!change?.remote || needsReconciliation) void engine.refresh();
          }}>{text("check")}</button>
        )}
        {canReconcile && (
          <button type="button" className="primaryButton" disabled={busy || engine.loading || applying}
            onClick={() => void retry("reconcile", afterReconcile)}>
            {t(action === "reconcile" ? "ext.streaming.live.generating" : "ext.streaming.live.reconcile_all")}
          </button>
        )}
        {canApply && (
          <button type="button" className="primaryButton" disabled={busy || engine.loading || applying}
            onClick={() => void retry("apply")}>{text("apply")}</button>
        )}
      </div>
    </div>
  );
}
