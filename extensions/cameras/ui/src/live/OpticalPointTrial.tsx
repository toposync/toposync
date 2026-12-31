import React, { useEffect, useRef, useState } from "react";
import type { HostI18n } from "@toposync/plugin-api";
import { createUniqueId } from "../parsing";

type Translate = ReturnType<HostI18n["useI18n"]>["t"];
type Choice = { id: string; name: string };
type Landmark = { u: number; v: number; passes: number };
type TemporaryGuard = { status: "ready" | "settling"; seconds: number; origin: "external" | "manual" | "unknown" };
type Binding = {
  binding_id: string;
  revision: number;
  zoom_source_id: string;
  home_name?: string;
  recovery_required: boolean;
  qualified: boolean;
  trials: number;
  reason?: string;
  marks?: Landmark[];
  temporary_guard?: TemporaryGuard | null;
};
type Catalog = {
  reference: { artifact_id: string; revision: number; geometry_digest: string };
  zoom_sources: Choice[];
  pipelines?: Choice[];
  recovery_required: boolean;
  running: boolean;
  bindings: Binding[];
};
type Receipt = {
  status: string; reason?: string; commands: number; physical_state: string;
  acknowledged_commands?: number; movement_observed?: boolean; return_reason?: string;
  arrival_verified: boolean; return_verified: boolean; photo_verified: boolean; recovery_required: boolean;
};
type Point = { x: number; y: number; marker: { x: number; y: number } };
type Props = {
  t: Translate;
  request: (path: string, method?: string, body?: unknown, signal?: AbortSignal) => Promise<unknown>;
  cameraId: string;
  sourceId: string;
  artifact: { id: string; revision: number };
  secondary: Choice[];
  authorized: boolean;
  stationary: boolean;
  showLandmark: (u: number, v: number) => Point["marker"];
};

function bindingKey(item: Binding) {
  return JSON.stringify([item.binding_id, item.revision, item.zoom_source_id]);
}

function readCatalog(data: unknown, artifact: Props["artifact"]): Catalog | null {
  const catalog = data as Catalog;
  if (!catalog?.reference || catalog.reference.artifact_id !== artifact.id ||
      catalog.reference.revision !== artifact.revision || !catalog.reference.geometry_digest ||
      typeof catalog.running !== "boolean" || typeof catalog.recovery_required !== "boolean" ||
      !Array.isArray(catalog.zoom_sources) || !Array.isArray(catalog.bindings) ||
      (catalog.pipelines != null && !Array.isArray(catalog.pipelines))) return null;
  return catalog;
}

/** A trial owns clicks only while its panel is open. Selecting a point never submits a live intent. */
export function useOpticalPointTrial({ t, request, cameraId, sourceId, artifact, secondary, authorized, stationary,
  showLandmark }: Props) {
  const path = `/api/cameras/cameras/${encodeURIComponent(cameraId)}/sources/${encodeURIComponent(sourceId)}/optical-points`;
  const [catalog, setCatalog] = useState<Catalog | null>(null);
  const [open, setOpen] = useState(false);
  const [selection, setSelection] = useState("");
  const [zoom, setZoom] = useState("");
  const [pipeline, setPipeline] = useState("");
  const [point, setPoint] = useState<Point | null>(null);
  const [confirmed, setConfirmed] = useState(false);
  const [guardConfirmed, setGuardConfirmed] = useState(false);
  const [notice, setNotice] = useState("");
  const [receipt, setReceipt] = useState<Receipt | null>(null);
  const [busy, setBusy] = useState(false);
  const operation = useRef(false);
  const lifetime = useRef<AbortSignal | null>(null);
  const enabled = authorized && secondary.length > 0;
  const stopped = useRef(stationary);
  stopped.current = stationary;
  const label = (key: string) => t(`ext.cameras.live_panorama.optical.${key}`);

  useEffect(() => {
    setCatalog(null);
    setConfirmed(false);
    setGuardConfirmed(false);
    setPoint(null);
    setSelection("");
    setReceipt(null);
    setPipeline("");
    setZoom("");
    if (!enabled) { setOpen(false); return; }
    const controller = new AbortController();
    const signal = lifetime.current = controller.signal;
    request(path, "GET", undefined, signal).then(data => {
      if (!signal.aborted) setCatalog(readCatalog(data, artifact));
    }).catch(() => { if (!signal.aborted) setCatalog(null); });
    return () => controller.abort();
  }, [enabled, path, artifact.id, artifact.revision, request]);

  useEffect(() => {
    if (!stationary) {
      setConfirmed(false);
      setGuardConfirmed(false);
    }
  }, [stationary]);

  const zooms = catalog?.zoom_sources.filter(source => secondary.some(item => item.id === source.id)) ?? [];
  const bindings = catalog?.bindings.filter(item => zooms.some(source => source.id === item.zoom_source_id)) ?? [];
  const selected = bindings.find(item => bindingKey(item) === selection);
  const guard = selected?.temporary_guard;
  const zoomId = selected?.zoom_source_id || zoom || zooms[0]?.id;
  const permitted = enabled && catalog && zooms.length > 0;
  const locked = !permitted || busy || !stationary || catalog.running;
  const recovering = catalog?.recovery_required || selected?.recovery_required || receipt?.recovery_required;

  function reset() {
    setPoint(null);
    setConfirmed(false);
    setGuardConfirmed(false);
    setNotice("");
    setReceipt(null);
  }

  async function submit(action: "create" | "replace" | "trials" | "recover" | "refresh") {
    const signal = lifetime.current;
    if (!signal || signal.aborted || !catalog || operation.current) return;
    if (action !== "refresh" && locked) return;
    if (action === "trials" && (!confirmed || !point || recovering || guard)) return;
    if (action === "replace" && (recovering || !guardConfirmed || guard?.status !== "ready")) return;
    if (action === "create" && (recovering || !zoomId || selection)) return;
    operation.current = true;
    setBusy(true);
    setConfirmed(false);
    setGuardConfirmed(false);
    setNotice("");
    let submitted = false;
    try {
      // Refresh permissions, the active artifact and the exact binding before submitting.
      const current = readCatalog(await request(path, "GET", undefined, signal), artifact);
      if (signal.aborted) return;
      setCatalog(current);
      if (!current || current.reference.geometry_digest !== catalog.reference.geometry_digest) {
        reset();
        setSelection("");
        return;
      }
      const binding = current.bindings.find(item => bindingKey(item) === selection);
      if (action === "refresh") {
        reset();
        if (!binding) setSelection("");
        return;
      }
      if (current.running || !stopped.current || !current.zoom_sources.some(source => source.id === zoomId))
        throw new Error("unavailable");
      if (action === "replace" && (binding?.temporary_guard?.status !== "ready" ||
          binding.temporary_guard.origin !== guard?.origin || binding.temporary_guard.seconds < guard.seconds)) {
        reset();
        setNotice("guard_changed");
        if (!binding) setSelection("");
        return;
      }
      if (action === "create" || action === "replace") {
        if (current.recovery_required || binding?.recovery_required ||
            (action === "create" && pipeline && !current.pipelines?.some(item => item.id === pipeline)))
          throw new Error("unavailable");
        // A new home refers to the original policy on the server. Never send the draft pipeline or copy its trials.
        const created = await request(path, "POST", {
          zoom_source_id: zoomId, reference: current.reference,
          ...(action === "replace" && binding
            ? { replace_binding_id: binding.binding_id, replace_revision: binding.revision }
            : pipeline && { pipeline_id: pipeline }),
        }, signal) as Binding;
        if (signal.aborted) return;
        if (!created?.binding_id || created.zoom_source_id !== zoomId || !Number.isSafeInteger(created.revision) ||
            (action === "replace" && (created.binding_id === binding?.binding_id || created.qualified || created.trials > 0)))
          throw new Error("unavailable");
        setCatalog({ ...current, bindings: [...current.bindings.filter(item => item.binding_id !== created.binding_id), created] });
        reset();
        setSelection(bindingKey(created));
        setNotice(action === "replace" ? "guard_saved" : "saved");
        return;
      }
      if (action === "trials" && binding?.temporary_guard) {
        reset();
        setNotice("guard_changed");
        return;
      }
      if (!binding || (action === "trials" && (current.recovery_required || binding.recovery_required)) ||
          (action === "recover" && !binding.recovery_required)) throw new Error("unavailable");
      submitted = true;
      const result = await request(`${path}/${encodeURIComponent(binding.binding_id)}/${action}`, "POST", {
        revision: binding.revision,
        ...(action === "trials" && point && { request_id: createUniqueId(), u: point.x, v: point.y }),
      }, signal) as Receipt;
      if (signal.aborted) return;
      if (!result || typeof result.recovery_required !== "boolean") throw new Error("unknown");
      setReceipt(result);
      const updated = await request(path, "GET", undefined, signal);
      if (!signal.aborted) setCatalog(readCatalog(updated, artifact));
    } catch {
      if (signal.aborted) return;
      // Losing a response never issues a second request or restores the click as a live target.
      setPoint(null);
      setCatalog(null);
      setReceipt(null);
      setNotice(submitted ? "unknown" : "unavailable");
    } finally {
      operation.current = false;
      setBusy(false);
    }
  }

  const choose = open ? (target: Point) => {
    if (!selected || locked || recovering || guard) return;
    reset();
    setPoint(target);
  } : undefined;
  const trigger = permitted && !open ? <button type="button" className="iconButton" disabled={!stationary}
    title={label("title")} aria-label={label("title")} onClick={() => { reset(); setOpen(true); void submit("refresh"); }}>
    <i aria-hidden="true" className="fa-solid fa-crosshairs" />
  </button> : null;
  const panel = open ? <section className="liveOpticalTrial" aria-label={label("title")} aria-busy={busy}>
    <header><strong>{label("title")}</strong>
      <button type="button" className="chipButton" disabled={busy}
        onClick={() => { setOpen(false); reset(); }}>{label("close")}</button>
    </header>
    {permitted ? <>
      <label>{label("binding")}
        <select className="input" disabled={busy} value={selection} onChange={event => { reset(); setSelection(event.target.value); }}>
          <option value="">{label("new")}</option>
          {bindings.map(item => <option key={bindingKey(item)} value={bindingKey(item)}>
            {item.home_name || item.binding_id} · {item.zoom_source_id} · {item.revision}
          </option>)}
        </select>
      </label>
      {catalog.running ? <p>{label("running")}</p> : recovering ? <>
        <p>{label("recovery")}</p>
        <button className="chipButton" type="button" disabled={locked || !selected?.recovery_required}
          onClick={() => void submit("recover")}>{label("recover")}</button>
      </> : !selection ? <>
        <label>{label("zoom")}
          <select className="input" value={zoomId} disabled={busy} onChange={event => setZoom(event.target.value)}>
            {zooms.map(source => <option key={source.id} value={source.id}>{source.name || source.id}</option>)}
          </select>
        </label>
        <label>{label("pipeline")}
          <select className="input" value={pipeline} disabled={busy} onChange={event => setPipeline(event.target.value)}>
            <option value="">{label("landmarks")}</option>
            {catalog.pipelines?.map(item => <option key={item.id} value={item.id}>{item.name || item.id}</option>)}
          </select>
        </label>
        <button type="button" className="chipButton" disabled={locked} onClick={() => void submit("create")}>{label("create")}</button>
      </> : guard ? <>
        <p>{t("ext.cameras.live_panorama.optical.guard", {
          origin: label(`origin_${guard.origin}`), seconds: Math.floor(guard.seconds),
        })}</p>
        {guard.status === "ready" ? <>
          <label className="liveOpticalConsent"><input type="checkbox" checked={guardConfirmed} disabled={locked}
            onChange={event => setGuardConfirmed(event.target.checked)} />{label("guard_confirm")}</label>
          <button className="chipButton" type="button" disabled={locked || !guardConfirmed}
            onClick={() => void submit("replace")}>{label("guard_create")}</button>
        </> : <p>{label("guard_settling")}</p>}
      </> : <>
        <p>{label("select")}</p>
        {selected && <p>{t("ext.cameras.live_panorama.optical.trials", { count: selected.trials })}
          {selected.qualified ? ` · ${label("qualified")}` :
            selected.reason === "optical_parking_pipeline_required" ? ` · ${label("no_pipeline")}` : null}
        </p>}
        {selected?.marks && <LandmarkPicker t={t} marks={selected.marks} point={point} disabled={locked}
          onSelect={mark => {
            reset();
            if (mark) setPoint({ x: mark.u, y: mark.v, marker: showLandmark(mark.u, mark.v) });
          }} />}
        <label className="liveOpticalConsent"><input type="checkbox" checked={confirmed} disabled={locked || !point}
          onChange={event => setConfirmed(event.target.checked)} />{label("confirm")}</label>
        <button type="button" className="primaryButton" disabled={locked || !selected || !point || !confirmed}
          onClick={() => void submit("trials")}>{label("run")}</button>
      </>}
      <button type="button" className="chipButton" disabled={busy} onClick={() => void submit("refresh")}>{label("refresh")}</button>
      {receipt && <TrialResult receipt={receipt} t={t} />}
    </> : null}
    <div role="status">{busy ? label("pending") : !permitted ? label(notice === "unknown" ? "unknown" : "unavailable")
      : notice ? label(notice) : !stationary ? label("wait") : null}</div>
  </section> : null;
  return { trigger, panel, choose, open, marker: !guard && !recovering ? point?.marker : undefined,
    zoomId: open && permitted ? zoomId : undefined };
}

function LandmarkPicker({ t, marks, point, disabled, onSelect }: {
  t: Translate; marks: Landmark[]; point: Point | null; disabled: boolean;
  onSelect: (mark: Landmark | undefined) => void;
}) {
  const usable = Array.isArray(marks) ? marks.filter(mark => mark &&
    Number.isFinite(mark.u) && mark.u >= 0 && mark.u <= 1 && Number.isFinite(mark.v) && mark.v >= 0 && mark.v <= 1 &&
    Number.isSafeInteger(mark.passes) && mark.passes >= 0) : [];
  if (!usable.length) return null;
  const index = usable.findIndex(mark => mark.u === point?.x && mark.v === point?.y);
  return <label>{t("ext.cameras.live_panorama.optical.marks")}
    <select className="input" disabled={disabled} value={index}
      onChange={event => onSelect(usable[Number(event.target.value)])}>
      <option value={-1}>{t("ext.cameras.live_panorama.optical.pick")}</option>
      {usable.map(({ u, v, passes }, i) => <option value={i} key={`${u},${v}`}>
        {t("ext.cameras.live_panorama.optical.mark", { index: i + 1, passes,
          x: (u * 100).toFixed(1), y: (v * 100).toFixed(1) })}
      </option>)}
    </select>
  </label>;
}

function TrialResult({ receipt, t }: { receipt: Receipt; t: Translate }) {
  const key = "ext.cameras.live_panorama.optical.";
  const attempted = Number.isSafeInteger(receipt.commands) && receipt.commands > 0;
  const acknowledged = receipt.acknowledged_commands;
  const reason = (code?: string) => code && /^[a-z][a-z_0-9]{1,96}$/.test(code) &&
    t("ext.cameras.live_panorama.reason." + code, {}, code.replace(/_/g, " "));
  return <div role="status">
    {Array.from(new Set([
      t(key + (receipt.status === "completed" ? "completed" : "failed")),
      Number.isSafeInteger(receipt.commands) && t(key + "reserved", { count: receipt.commands }),
      typeof acknowledged === "number" && Number.isSafeInteger(acknowledged) && acknowledged >= 0 &&
        t(key + "commands", { count: acknowledged }),
      attempted && t(key + (receipt.movement_observed === true ? "moved" : "motion_unknown")),
      receipt.physical_state === "stopped" ? t(key + "stopped") : t(key + "uncertain"),
      attempted && t(key + (receipt.arrival_verified === true ? "arrived" : "arrival_unknown")),
      attempted && t(key + (receipt.photo_verified === true ? "photo" : "photo_unknown")),
      (attempted || receipt.return_verified === true) && t(key + (receipt.return_verified === true ? "returned" : "return_unknown")),
      reason(receipt.reason),
      receipt.return_reason !== receipt.reason && reason(receipt.return_reason),
    ].filter(Boolean))).join(" · ")}
  </div>;
}
