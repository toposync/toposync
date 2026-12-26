import React, { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";

import type { HostUi, NavigableViewportController } from "@toposync/plugin-api";
import { fetchToposync, resolveToposyncUrl } from "@toposync/plugin-api";
import type { CameraSourcePanoramaArtifact, CameraSourcePanoramaCrop } from "../types";
import { adjustPanoramaCrop, FULL_PANORAMA_CROP, panoramaCropFromCorners, panoramaCropSeamOffset, panoramaCropSegments, panoramaPreviewCrop, samePanoramaCrop, validPanoramaCrop, wrapPanoramaCoordinate } from "./panoramaCrop";
import type { PanoramaCropHandle, PanoramaPoint } from "./panoramaCrop";
import type { PanoramaCoverageMask } from "../elements/panoramaProjection";
import { canonicalPanoramaPoint, changePanoramaDraft, nearbyPanoramaPoint, pointHasPanoramaCoverage, pointInsidePanoramaCrop, refreshPanoramaEditorPoints, rememberPanoramaGesture, samePanoramaDraft, travelPanoramaHistory } from "./panoramaEditor";
import type { PanoramaEditorDraft, PanoramaEditorHistory, PanoramaEditorPoint } from "./panoramaEditor";
import { PanoramaPointList, panoramaPointLabel, panoramaPointState } from "./PanoramaPointList";
import { usePanoramaEventFocus } from "./usePanoramaEventFocus";

export type PanoramaTranslate = (key: string, parameters?: Record<string, unknown>) => string;

export function PanoramaImage({ ui, text, artifact, crop = FULL_PANORAMA_CROP, label, errorLabel, points, showEventFocus, locale }: {
  ui: HostUi;
  text: PanoramaTranslate;
  artifact: CameraSourcePanoramaArtifact;
  showEventFocus?: boolean;
  locale: string;
  crop?: CameraSourcePanoramaCrop;
  label: string;
  errorLabel: string;
  points?: PanoramaEditorPoint[];
}): React.ReactElement {
  const [failed, setFailed] = useState(false);
  const controller = useRef<NavigableViewportController | null>(null);
  const [zoom, setZoom] = useState(1);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const periodic = artifact.projection !== "image_plane";
  const [showPoints, setShowPoints] = useState(true);
  const selected = points?.find((point) => point.id === selectedId);
  const focus = usePanoramaEventFocus(artifact, Boolean(showEventFocus && !failed));
  const visible = (point: Pick<PanoramaEditorPoint, "u" | "v">) => pointInsidePanoramaCrop(point, crop, periodic);
  const position = (u: number, v: number) => ({
    left: `${(periodic ? wrapPanoramaCoordinate(u - crop.u_start) : u - crop.u_start) / crop.u_width * 100}%`,
    top: `${(v - crop.v_start) / crop.v_height * 100}%`,
  });
  if (failed) return <p className="sourcePanoramaError" role="alert">{errorLabel}</p>;
  const ratio = artifact.width * crop.u_width / (artifact.height * crop.v_height);
  return <div className="sourcePanoramaImageLayout">
    <div className="sourcePanoramaActions" role="toolbar" aria-label={text("image_tools")}>
      <button className="iconButton" type="button" aria-label={text("image_zoom_out")} title={text("image_zoom_out")} disabled={zoom <= 0.5} onClick={() => controller.current?.zoomBy(1 / 1.25)}><i className="fa-solid fa-minus" aria-hidden="true" /></button>
      <button className="iconButton" type="button" aria-label={text("image_zoom_in")} title={text("image_zoom_in")} disabled={zoom >= 16} onClick={() => controller.current?.zoomBy(1.25)}><i className="fa-solid fa-plus" aria-hidden="true" /></button>
      <button className="chipButton" type="button" onClick={() => controller.current?.fit()}><i className="fa-solid fa-expand" aria-hidden="true" /> {text("fit_view")}</button>
      {points?.some(visible) && (
        <button type="button" className="chipButton" aria-pressed={showPoints} onClick={() => setShowPoints(value => !value)}>
          <i className={showPoints ? "fa-solid fa-eye" : "fa-solid fa-eye-slash"} aria-hidden="true" /> {text("show_points")}
        </button>
      )}
    </div>
    <ui.NavigableViewport className="sourcePanoramaPreviewViewport" style={{ aspectRatio: ratio }} label={label} contentKey={`${artifact.image_url}:${crop.u_start}:${crop.u_width}:${crop.v_start}:${crop.v_height}`} contentSize={{ width: artifact.width * crop.u_width, height: artifact.height * crop.v_height }} controllerRef={controller} onViewChange={(state) => setZoom(state.zoom)}>
    <div className="sourcePanoramaImage" role={points || focus ? "group" : "img"} aria-label={label} style={{ aspectRatio: ratio, width: "100%", height: "100%" }}>
    {(artifact.projection === "image_plane" ? [0] : [0, 1]).map((copy) => <img key={copy} src={resolveToposyncUrl(artifact.image_url)} alt="" aria-hidden="true" draggable={false} onError={() => setFailed(true)} style={{ width: `${100 / crop.u_width}%`, height: `${100 / crop.v_height}%`, left: `${(copy - crop.u_start) * 100 / crop.u_width}%`, top: `${-crop.v_start * 100 / crop.v_height}%` }} />)}
    {showPoints && points?.map((point, index) => visible(point) ? <button key={point.id} type="button" className={`sourcePanoramaPointMarker is-${point.estimated ? "estimated" : point.status}`} aria-pressed={point.id === selectedId} aria-label={`${panoramaPointLabel(point, index, text)} · ${panoramaPointState(point, text)}`} title={`${panoramaPointLabel(point, index, text)} · ${panoramaPointState(point, text)}`} style={position(point.u!, point.v!)} onPointerDown={(event) => event.stopPropagation()} onClick={(event) => { event.stopPropagation(); setSelectedId(point.id); }}><span>{index + 1}</span></button> : null)}
    {focus && visible(focus) && <span className="sourcePanoramaEventFocus" aria-hidden="true"
      data-stale={focus.stale} style={position(focus.u, focus.v)} />}
    </div>
    </ui.NavigableViewport>
    {focus && <p className="sourcePanoramaEventCaption" data-stale={focus.stale} role="status">
      <strong>{text(focus.stale ? "focus_last" : "focus_current")}</strong> · {focus.event_id} · {focus.subject_id}
      {" · "}{text("focus_confirmed", { time: new Date(focus.last_confirmed_at * 1000).toLocaleTimeString(locale) })}
      {!visible(focus) && ` · ${text("point_outside_view")}`}
    </p>}
    <p className="cardMeta">{text("navigation_help")}</p>
    {points?.length ? <>
      {showPoints && <p className="cardMeta">{text("points_preview_help")}</p>}
      {selected ? <p role="status"><strong>{panoramaPointLabel(selected, points.indexOf(selected), text)}</strong> · {panoramaPointState(selected, text)}{selected.u !== null && selected.v !== null && !visible(selected) ? ` · ${text("point_outside_view")}` : ""}</p> : null}
      {points.length ? <details className="sourcePanoramaDetails"><summary>{text("points_preview_list", { count: points.length })}</summary><ul className="sourcePanoramaPointList">{points.map((point, index) => <li key={point.id}><button type="button" className="sourcePanoramaPointRow" aria-pressed={point.id === selectedId} onClick={() => { setShowPoints(true); setSelectedId(point.id); }}><span className={`sourcePanoramaPointSymbol is-${point.estimated ? "estimated" : point.status}`} aria-hidden="true">{index + 1}</span><span><strong>{panoramaPointLabel(point, index, text)}</strong><span className="cardMeta">{panoramaPointState(point, text)}</span></span></button></li>)}</ul></details> : null}
    </> : null}
  </div>;
}

export async function exportPanoramaCrop(artifact: CameraSourcePanoramaArtifact, crop: CameraSourcePanoramaCrop): Promise<Blob> {
  const response = await fetchToposync(artifact.image_url);
  if (!response.ok) throw new Error("panorama_image_unavailable");
  const objectUrl = URL.createObjectURL(await response.blob());
  try {
    const image = new Image();
    image.src = objectUrl;
    await image.decode();
    const canvas = document.createElement("canvas");
    canvas.width = Math.max(1, Math.round(image.naturalWidth * crop.u_width));
    canvas.height = Math.max(1, Math.round(image.naturalHeight * crop.v_height));
    const context = canvas.getContext("2d");
    if (!context) throw new Error("panorama_canvas_unavailable");
    let destination = 0;
    for (const segment of panoramaCropSegments(crop, 0, artifact.projection !== "image_plane")) {
      const destinationWidth = segment.width / crop.u_width * canvas.width;
      context.drawImage(image, segment.left * image.naturalWidth, crop.v_start * image.naturalHeight, segment.width * image.naturalWidth, crop.v_height * image.naturalHeight, destination, 0, destinationWidth, canvas.height);
      destination += destinationWidth;
    }
    return await new Promise<Blob>((resolve, reject) => canvas.toBlob((blob) => blob ? resolve(blob) : reject(new Error("panorama_export_failed")), "image/png"));
  } finally { URL.revokeObjectURL(objectUrl); }
}

type EditorMode = "area" | "points" | "navigate";
type Gesture = { pointerId: number; handle: PanoramaCropHandle | "draw" | "point" | "add"; pointId?: string; start: PanoramaPoint; original: PanoramaEditorDraft; moved: boolean };
const HANDLES: Array<{ key: Exclude<PanoramaCropHandle, "move">; horizontal: number; vertical: number }> = [
  { key: "nw", horizontal: 0, vertical: 0 }, { key: "n", horizontal: 0.5, vertical: 0 }, { key: "ne", horizontal: 1, vertical: 0 },
  { key: "w", horizontal: 0, vertical: 0.5 }, { key: "e", horizontal: 1, vertical: 0.5 },
  { key: "sw", horizontal: 0, vertical: 1 }, { key: "s", horizontal: 0.5, vertical: 1 }, { key: "se", horizontal: 1, vertical: 1 },
];

export function PanoramaCropEditor({ ui, artifact, busy, saveDisabled = false, editingLocked = false, contextLabel, feedback, pointInfo, text, locale, points, catalogRevision, coverage,
  persistenceOptions = ["preset"], presetCapacity = null, preparing = false, prepareDisabledReason, onPrepare, onApply, onDeletePoints, onStopPreparation, onSave, onClose }: {
  ui: HostUi;
  artifact: CameraSourcePanoramaArtifact;
  busy: boolean;
  saveDisabled?: boolean;
  editingLocked?: boolean;
  contextLabel: string;
  feedback?: React.ReactNode;
  pointInfo?: React.ReactNode;
  text: PanoramaTranslate;
  locale: string;
  points?: PanoramaEditorPoint[];
  catalogRevision?: number;
  coverage?: PanoramaCoverageMask | null;
  persistenceOptions?: PanoramaEditorPoint["persistence"][];
  presetCapacity?: number | null;
  preparing?: boolean;
  prepareDisabledReason?: string;
  onPrepare?: (crop: CameraSourcePanoramaCrop, points: PanoramaEditorPoint[]) => Promise<boolean | void>;
  onApply?: (crop: CameraSourcePanoramaCrop, points: PanoramaEditorPoint[]) => Promise<boolean>;
  onDeletePoints?: (pointIds: string[], expectedRevision?: number) => Promise<string[] | null>;
  onStopPreparation?: () => void;
  onSave: (crop: CameraSourcePanoramaCrop, points: PanoramaEditorPoint[]) => Promise<boolean>;
  onClose: () => void;
}): React.ReactElement {
  const periodic = artifact.projection !== "image_plane";
  const initialCrop = validPanoramaCrop(artifact.crop) ? artifact.crop : FULL_PANORAMA_CROP;
  const saved = useRef<PanoramaEditorDraft>({ crop: initialCrop, points: points ?? [] });
  const [history, setHistory] = useState<PanoramaEditorHistory>({ past: [], present: saved.current, future: [] });
  const historyRef = useRef(history);
  const { crop, points: draftPoints } = history.present;
  const [seamOffset, setSeamOffset] = useState(() => periodic ? panoramaCropSeamOffset(initialCrop) : 0);
  const previewCrop = panoramaPreviewCrop(artifact);
  const previewSegments = panoramaCropSegments(previewCrop, seamOffset, periodic);
  const previewLeft = Math.min(...previewSegments.map((segment) => segment.left));
  const previewRight = Math.max(...previewSegments.map((segment) => segment.left + segment.width));
  const initialBounds = { x: previewLeft * artifact.width, y: previewCrop.v_start * artifact.height,
    width: (previewRight - previewLeft) * artifact.width, height: previewCrop.v_height * artifact.height };
  const [mode, setMode] = useState<EditorMode>("area");
  const [drawArea, setDrawArea] = useState(true);
  const [firstCorner, setFirstCorner] = useState<PanoramaPoint | null>(null);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [cursor, setCursor] = useState<{ u: number; v: number } | null>(null);
  const [template, setTemplate] = useState<PanoramaEditorPoint | null>(null);
  const [pointNotice, setPointNotice] = useState("");
  const [submitting, setSubmitting] = useState<"save" | "apply" | "prepare" | "delete" | null>(null);
  const [deleting, setDeleting] = useState<PanoramaEditorPoint[] | null>(null);
  const deleteTrigger = useRef<HTMLButtonElement | null>(null);
  const deletionRevision = useRef<number | undefined>(undefined);
  const cancelDelete = useRef<HTMLButtonElement | null>(null);
  const [zoom, setZoom] = useState(1);
  const navigation = useRef<NavigableViewportController | null>(null);
  const [scale, setScale] = useState(1);
  const [imageError, setImageError] = useState(false);
  const [confirmClose, setConfirmClose] = useState(false);
  const dialog = useRef<HTMLDialogElement>(null);
  const continueButton = useRef<HTMLButtonElement>(null);
  const stage = useRef<HTMLDivElement>(null);
  const gesture = useRef<Gesture | null>(null);
  const dirty = !samePanoramaDraft(history.present, saved.current);
  const operationDisabled = busy || preparing || editingLocked || Boolean(submitting) || imageError;
  const editingDisabled = operationDisabled || Boolean(deleting);
  const preparationActive = preparing || submitting === "prepare";
  const visiblePoints = draftPoints;
  const selected = visiblePoints.find((point) => point.id === selectedId);

  useEffect(() => {
    const element = dialog.current;
    if (!element) return;
    element.showModal();
    element.querySelector<HTMLButtonElement>("[data-panorama-initial-focus]")?.focus();
    return () => { if (element.open) element.close(); };
  }, []);
  useEffect(() => { if (confirmClose) continueButton.current?.focus(); }, [confirmClose]);
  useEffect(() => { if (deleting) cancelDelete.current?.focus(); }, [deleting]);
  useEffect(() => {
    if (!points) return;
    const next = refreshPanoramaEditorPoints(historyRef.current, saved.current, points);
    saved.current = next.saved;
    historyRef.current = next.history;
    setHistory(next.history);
  }, [points]);

  function changeHistory(next: PanoramaEditorHistory) { historyRef.current = next; setHistory(next); setConfirmClose(false); }
  function update(next: PanoramaEditorDraft, remember = true) { changeHistory(changePanoramaDraft(historyRef.current, next, remember)); }
  function updateCrop(next: CameraSourcePanoramaCrop, remember = true) { update({ ...historyRef.current.present, crop: next }, remember); }
  function updatePoint(id: string, change: Partial<PanoramaEditorPoint>, remember = true) {
    update({ ...historyRef.current.present, points: historyRef.current.present.points.map((point) => point.id === id ? { ...point, ...change } : point) }, remember);
  }
  function requestClose() {
    if (deleting) { if (!submitting) closeDeletion(); return; }
    if ((busy && !preparing) || submitting === "save") return;
    if (dirty && !preparationActive) setConfirmClose(true);
    else onClose();
  }
  function closeDeletion() {
    setDeleting(null);
    window.requestAnimationFrame(() => { if (deleteTrigger.current?.isConnected) deleteTrigger.current.focus(); else stage.current?.focus(); });
  }
  async function confirmDeletion() {
    if (!deleting || !onDeletePoints || operationDisabled) return;
    setSubmitting("delete");
    try {
      const persisted = deleting.filter((point) => points?.some((existing) => existing.id === point.id)).map((point) => point.id);
      const removed = persisted.length ? await onDeletePoints(persisted, deletionRevision.current) : [];
      if (removed === null) return;
      const identifiers = new Set([...removed, ...deleting.filter((point) => !persisted.includes(point.id)).map((point) => point.id)]);
      const filter = (draft: PanoramaEditorDraft) => ({ ...draft, points: draft.points.filter((point) => !identifiers.has(point.id)) });
      saved.current = filter(saved.current);
      changeHistory({ past: historyRef.current.past.map(filter), present: filter(historyRef.current.present), future: historyRef.current.future.map(filter) });
      if (selectedId && identifiers.has(selectedId)) setSelectedId(null);
      setPointNotice(identifiers.size === deleting.length ? "points_deleted" : "points_delete_partial");
      closeDeletion();
    } catch { setPointNotice("points_delete_failed"); }
    finally { setSubmitting(null); }
  }
  function point(event: React.PointerEvent): PanoramaPoint {
    const rectangle = stage.current!.getBoundingClientRect();
    return { x: Math.max(0, Math.min(1, (event.clientX - rectangle.left) / rectangle.width)), y: Math.max(0, Math.min(1, (event.clientY - rectangle.top) / rectangle.height)) };
  }
  function allowed(target: { u: number | null; v: number | null }): boolean {
    if (!pointInsidePanoramaCrop(target, historyRef.current.present.crop, periodic)) { setPointNotice("point_outside_crop"); return false; }
    if (!pointHasPanoramaCoverage(target, coverage)) { setPointNotice(coverage ? "point_uncovered" : "point_coverage_unavailable"); return false; }
    setPointNotice("");
    return true;
  }
  function selectPoint(id: string) { cancelGesture(); setSelectedId(id); setMode("points"); setCursor(null); setTemplate(null); }
  function addPoint(target: { u: number; v: number }) {
    if (!persistenceOptions.length) { setPointNotice("points_capability_refresh"); return; }
    if (editingDisabled || !allowed(target)) return;
    const rectangle = stage.current?.getBoundingClientRect();
    const nearby = nearbyPanoramaPoint(visiblePoints, target, rectangle?.width ?? artifact.width, rectangle?.height ?? artifact.height, periodic);
    if (nearby) { selectPoint(nearby.id); setPointNotice("point_duplicate"); return; }
    const id = Array.from(crypto.getRandomValues(new Uint8Array(16)), (value) => value.toString(16).padStart(2, "0")).join("");
    const next: PanoramaEditorPoint = { id, name: template?.name ?? null, ...target, persistence: template?.persistence ?? persistenceOptions[0] ?? "visual", status: "draft", origin: null };
    update({ ...historyRef.current.present, points: [...historyRef.current.present.points, next] });
    setSelectedId(id); setCursor(null); setTemplate(null);
  }
  function beginPlacement(from?: PanoramaEditorPoint) {
    if (!persistenceOptions.length) { setPointNotice("points_capability_refresh"); return; }
    cancelGesture(); setMode("points"); setSelectedId(null); setTemplate(from ?? null);
    const current = historyRef.current.present.crop;
    setCursor({ u: from?.u ?? (periodic ? wrapPanoramaCoordinate(current.u_start + current.u_width / 2) : current.u_start + current.u_width / 2), v: from?.v ?? current.v_start + current.v_height / 2 });
    stage.current?.focus();
  }
  function begin(event: React.PointerEvent, handle: Gesture["handle"], pointId?: string) {
    if (handle === "point" && pointId) { setSelectedId(pointId); setCursor(null); setTemplate(null); }
    if (editingDisabled || mode === "navigate" || event.button !== 0 || !stage.current) return;
    if (handle === "point" && visiblePoints.find((item) => item.id === pointId)?.status !== "draft") return;
    event.preventDefault(); event.stopPropagation();
    gesture.current = { pointerId: event.pointerId, handle, pointId, start: point(event), original: historyRef.current.present, moved: false };
    stage.current.setPointerCapture(event.pointerId);
  }
  function move(event: React.PointerEvent) {
    const current = gesture.current;
    if (!current || current.pointerId !== event.pointerId || !stage.current) return;
    if (editingDisabled) { cancelGesture(); return; }
    const target = point(event);
    const deltaX = target.x - current.start.x;
    const deltaY = target.y - current.start.y;
    const rectangle = stage.current.getBoundingClientRect();
    if (Math.hypot(deltaX * rectangle.width, deltaY * rectangle.height) > 4) current.moved = true;
    if (!current.moved || current.handle === "add") return;
    if (current.handle === "point") {
      const position = canonicalPanoramaPoint(target.x, target.y, seamOffset, periodic);
      if (allowed(position)) updatePoint(current.pointId!, position, false);
    } else updateCrop(current.handle === "draw" ? panoramaCropFromCorners(current.start, target, seamOffset)
      : adjustPanoramaCrop(current.original.crop, current.handle, deltaX, deltaY, periodic), false);
  }
  function finish(event: React.PointerEvent, cancelled = false) {
    const current = gesture.current;
    if (!current || current.pointerId !== event.pointerId) return;
    gesture.current = null;
    if (stage.current?.hasPointerCapture(event.pointerId)) stage.current.releasePointerCapture(event.pointerId);
    if (cancelled) { update(current.original, false); return; }
    if (current.handle === "add") {
      if (!current.moved) addPoint(canonicalPanoramaPoint(point(event).x, point(event).y, seamOffset, periodic));
    } else if (current.handle === "draw" && !current.moved) {
      if (!firstCorner) setFirstCorner(current.start);
      else { updateCrop(panoramaCropFromCorners(firstCorner, point(event), seamOffset)); setFirstCorner(null); setDrawArea(false); }
    } else if (current.moved) {
      changeHistory(rememberPanoramaGesture(historyRef.current, current.original)); setFirstCorner(null); setDrawArea(false);
    }
  }
  function cancelGesture() {
    const current = gesture.current;
    gesture.current = null;
    if (current) {
      update(current.original, false);
      if (stage.current?.hasPointerCapture(current.pointerId)) stage.current.releasePointerCapture(current.pointerId);
    }
    setFirstCorner(null);
  }
  function changeMode(next: EditorMode) { cancelGesture(); setMode(next); setCursor(null); setTemplate(null); if (next === "area") setDrawArea(true); }
  function travel(direction: "undo" | "redo") { cancelGesture(); changeHistory(travelPanoramaHistory(historyRef.current, direction)); setCursor(null); }
  function adjust(handle: PanoramaCropHandle, horizontal: number, vertical: number) {
    if (editingDisabled) return;
    updateCrop(adjustPanoramaCrop(historyRef.current.present.crop, handle, horizontal, vertical, periodic)); setDrawArea(false); setFirstCorner(null);
  }
  function key(event: React.KeyboardEvent, handle: PanoramaCropHandle, pointId?: string) {
    if (event.key === "Escape" && (firstCorner || cursor)) { event.preventDefault(); event.stopPropagation(); cancelGesture(); setCursor(null); return; }
    const activeMode = pointId ? "points" : mode;
    const activePoint = pointId ? visiblePoints.find((item) => item.id === pointId) : selected;
    if (editingDisabled || activeMode === "navigate") return;
    if (activeMode === "points" && event.key === "Enter" && cursor && event.target === event.currentTarget) { event.preventDefault(); event.stopPropagation(); addPoint(cursor); return; }
    const delta = event.shiftKey ? 0.025 : 0.005;
    const horizontal = event.key === "ArrowLeft" ? -delta : event.key === "ArrowRight" ? delta : 0;
    const vertical = event.key === "ArrowUp" ? -delta : event.key === "ArrowDown" ? delta : 0;
    if (!horizontal && !vertical) return;
    event.preventDefault(); event.stopPropagation();
    if (activeMode === "area") { adjust(handle, horizontal, vertical); return; }
    const target = cursor ?? (activePoint?.status === "draft" && activePoint.u !== null && activePoint.v !== null ? { u: activePoint.u, v: activePoint.v } : null);
    if (!target) return;
    const next = canonicalPanoramaPoint(target.u + horizontal, target.v + vertical, 0, periodic);
    if (cursor) setCursor(next);
    else if (activePoint && allowed(next)) updatePoint(activePoint.id, next);
  }
  async function submit(action: "save" | "apply" | "prepare") {
    if (editingDisabled || saveDisabled) return;
    const snapshot = { crop: historyRef.current.present.crop, points: visiblePoints };
    setSubmitting(action);
    try {
      const accepted = action === "save" ? await onSave(snapshot.crop, snapshot.points) : action === "apply" ? await onApply?.(snapshot.crop, snapshot.points) : await onPrepare?.(snapshot.crop, snapshot.points);
      if (accepted !== false) { saved.current = snapshot; changeHistory({ past: [], present: snapshot, future: [] }); }
    } catch { setPointNotice("point_save_failed"); }
    finally { setSubmitting(null); }
  }

  const segments = panoramaCropSegments(crop, seamOffset, periodic);
  const displayedStart = periodic ? crop.u_width === 1 ? 0 : wrapPanoramaCoordinate(crop.u_start - seamOffset) : crop.u_start;
  const percentage = new Intl.NumberFormat(locale, { style: "percent", maximumFractionDigits: 0 }).format;
  const linkedPresets = deleting?.filter((point) => point.resource_present === true).length ?? 0;
  const selectionLabel = text("selection_description", { width: percentage(crop.u_width), height: percentage(crop.v_height) });
  const title = text(points ? "editor_title" : "crop_title");
  const pending = visiblePoints.filter((item) => ["draft", "pending"].includes(item.status) && item.persistence !== "visual");
  const insufficientCapacity = presetCapacity !== null && pending.filter((item) => item.persistence === "preset" && item.resource_present !== true).length > presetCapacity;
  const invalidPending = pending.some((item) => !pointInsidePanoramaCrop(item, crop, periodic) || !pointHasPanoramaCoverage(item, coverage));
  const horizontalPosition = (u: number) => periodic ? wrapPanoramaCoordinate(u - seamOffset) : u;
  return createPortal(<dialog ref={dialog} className="sourcePanorama sourcePanoramaDialog" data-testid="panorama-crop-dialog" aria-label={`${contextLabel} · ${title}`} onCancel={(event) => { event.preventDefault(); requestClose(); }} onKeyDown={(event) => {
    if (event.key === "Escape") { event.preventDefault(); event.stopPropagation(); requestClose(); }
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "z" && !editingDisabled && !["INPUT", "TEXTAREA", "SELECT"].includes((event.target as HTMLElement).tagName)) { event.preventDefault(); travel(event.shiftKey ? "redo" : "undo"); }
  }}>
    <section className="sourcePanoramaCrop" data-testid="panorama-crop-editor" aria-label={title}>
    <div className="sourcePanoramaDialogHeader"><strong>{contextLabel}</strong><button type="button" className="iconButton" aria-label={text("close_editor")} disabled={(busy && !preparing) || submitting === "save"} onClick={requestClose}><i className="fa-solid fa-xmark" aria-hidden="true" /></button></div>
    <div className="sourcePanoramaEditorContent">
    {feedback}
    {preparationActive ? <div className="sourcePanoramaNotice" role="status"><p>{text("points_preparing_hint")}</p></div> : null}
    <div className="sourcePanoramaHeading"><div><h3>{title}</h3><p>{text(firstCorner ? "second_corner" : mode === "points" ? cursor ? "point_place_help" : "points_help" : mode === "navigate" ? "navigation_help" : "crop_help")}</p></div></div>
    <div className="sourcePanoramaActions" role="toolbar" aria-label={text("image_tools")}>
      <button className="chipButton" type="button" data-panorama-initial-focus disabled={editingDisabled} aria-pressed={mode === "area"} onClick={() => changeMode("area")}><i className="fa-solid fa-crop-simple" aria-hidden="true" /> {text("draw_area")}</button>
      {points ? <button className="chipButton" type="button" disabled={imageError} aria-pressed={mode === "points"} onClick={() => changeMode("points")}><i className="fa-solid fa-location-dot" aria-hidden="true" /> {text("points_title")}</button> : null}
      <button className="chipButton" type="button" disabled={imageError} aria-pressed={mode === "navigate"} onClick={() => changeMode("navigate")}><i className="fa-solid fa-hand" aria-hidden="true" /> {text("move_view")}</button>
      <button className="chipButton" type="button" disabled={editingDisabled || !history.past.length} aria-label={text("undo")} title={text("undo")} onClick={() => travel("undo")}><i className="fa-solid fa-rotate-left" aria-hidden="true" /><span className="sourcePanoramaHistoryLabel">{text("undo")}</span></button>
      <button className="chipButton" type="button" disabled={editingDisabled || !history.future.length} aria-label={text("redo")} title={text("redo")} onClick={() => travel("redo")}><i className="fa-solid fa-rotate-right" aria-hidden="true" /><span className="sourcePanoramaHistoryLabel">{text("redo")}</span></button>
      <button className="chipButton" type="button" disabled={editingDisabled} onClick={() => { cancelGesture(); updateCrop(FULL_PANORAMA_CROP); setSeamOffset(0); }}>{text("whole_image")}</button>
      <button className="iconButton" type="button" aria-label={text("image_zoom_out")} title={text("image_zoom_out")} disabled={zoom <= 0.5} onClick={() => { cancelGesture(); navigation.current?.zoomBy(1 / 1.25); }}><i className="fa-solid fa-minus" aria-hidden="true" /></button>
      <button className="iconButton" type="button" aria-label={text("image_zoom_in")} title={text("image_zoom_in")} disabled={zoom >= 16} onClick={() => { cancelGesture(); navigation.current?.zoomBy(1.25); }}><i className="fa-solid fa-plus" aria-hidden="true" /></button>
      <button className="chipButton" type="button" onClick={() => { cancelGesture(); navigation.current?.fit(); }}><i className="fa-solid fa-expand" aria-hidden="true" /> {text("fit_view")}</button>
    </div>
    {pointNotice || (points && !coverage) ? <p className="sourcePanoramaNotice" role="status">{text(pointNotice || "point_coverage_unavailable")}</p> : null}
    {imageError ? <p className="sourcePanoramaError" role="alert">{text("image_failed")}</p> : null}
    <div className={points ? "sourcePanoramaEditorWorkspace" : undefined}>
    <div className="sourcePanoramaEditorCanvas">
    <ui.NavigableViewport className="sourcePanoramaCropViewport" label={text("image_tools")} contentSize={{ width: artifact.width, height: artifact.height }}
      initialBounds={initialBounds} controllerRef={navigation} interactionMode={mode === "navigate" ? "navigate" : "interact"} onNavigationStart={cancelGesture}
      onViewChange={(state) => { setZoom(state.zoom); setScale(state.scale); }}>
      <div className={`sourcePanoramaCropStage${(mode === "area" && drawArea) || mode === "points" ? " isDrawing" : ""}`} ref={stage} style={{ width: "100%", height: "100%", aspectRatio: artifact.width / artifact.height }} role="group" aria-label={mode === "points" ? text("point_canvas") : selectionLabel} tabIndex={0} onKeyDown={(event) => key(event, "move")} onPointerDown={(event) => begin(event, mode === "points" ? "add" : "draw")} onPointerMove={move} onPointerUp={(event) => finish(event)} onPointerCancel={(event) => finish(event, true)} onLostPointerCapture={(event) => finish(event, true)}>
        <div className="sourcePanoramaStrip" style={{ width: periodic ? "200%" : "100%", transform: `translateX(${-seamOffset * 50}%)` }}>{(periodic ? [0, 1] : [0]).map((copy) => <img key={copy} style={{ width: periodic ? "50%" : "100%" }} src={resolveToposyncUrl(artifact.image_url)} alt="" aria-hidden="true" draggable={false} onError={() => setImageError(true)} />)}</div>
        <svg className="sourcePanoramaCropMask" viewBox="0 0 1000 1000" preserveAspectRatio="none" aria-hidden="true"><path fillRule="evenodd" d={`M0 0H1000V1000H0Z ${segments.map((segment) => `M${segment.left * 1000} ${crop.v_start * 1000}h${segment.width * 1000}v${crop.v_height * 1000}h${-segment.width * 1000}Z`).join(" ")}`} /></svg>
        {segments.map((segment, index) => <div key={index} className="sourcePanoramaSelection" style={{ left: `${segment.left * 100}%`, top: `${crop.v_start * 100}%`, width: `${segment.width * 100}%`, height: `${crop.v_height * 100}%`, cursor: drawArea ? "crosshair" : "move", pointerEvents: mode === "area" ? "auto" : "none" }} onPointerDown={(event) => begin(event, drawArea ? "draw" : "move")} />)}
        {mode === "area" && !drawArea && HANDLES.map((handle) => {
          const unwrapped = displayedStart + crop.u_width * handle.horizontal;
          const horizontal = periodic && unwrapped > 1 ? wrapPanoramaCoordinate(unwrapped) : unwrapped;
          return <button key={handle.key} type="button" className="sourcePanoramaHandle" style={{ left: `clamp(${22 / scale}px, ${horizontal * 100}%, calc(100% - ${22 / scale}px))`, top: `clamp(${22 / scale}px, ${(crop.v_start + crop.v_height * handle.vertical) * 100}%, calc(100% - ${22 / scale}px))`, cursor: `${handle.key}-resize` }} aria-label={text(`handle_${handle.key}`)} disabled={editingDisabled} onPointerDown={(event) => begin(event, handle.key)} onKeyDown={(event) => key(event, handle.key)} />;
        })}
        {visiblePoints.map((item, index) => item.u !== null && item.v !== null ? <button key={item.id} type="button" className={`sourcePanoramaPointMarker is-${item.estimated ? "estimated" : item.status}`} aria-pressed={item.id === selectedId} aria-label={`${panoramaPointLabel(item, index, text)} · ${panoramaPointState(item, text)}`} title={`${panoramaPointLabel(item, index, text)} · ${panoramaPointState(item, text)}`} style={{ left: `${horizontalPosition(item.u) * 100}%`, top: `${item.v * 100}%` }} onPointerDown={(event) => { event.stopPropagation(); if (mode === "points") begin(event, "point", item.id); }} onClick={() => selectPoint(item.id)} onKeyDown={(event) => { if (event.key.startsWith("Arrow")) { setSelectedId(item.id); setMode("points"); key(event, "move", item.id); } }}><span>{index + 1}</span>{item.status === "failed" || item.status === "interrupted" ? <i className="fa-solid fa-exclamation" aria-hidden="true" /> : null}</button> : null)}
        {firstCorner ? <span className="sourcePanoramaFirstCorner" style={{ left: `${firstCorner.x * 100}%`, top: `${firstCorner.y * 100}%` }} aria-hidden="true" /> : null}
        {cursor ? <span className="sourcePanoramaPointCursor" style={{ left: `${horizontalPosition(cursor.u) * 100}%`, top: `${cursor.v * 100}%` }} aria-hidden="true"><i className="fa-solid fa-crosshairs" /></span> : null}
      </div>
    </ui.NavigableViewport>
    {periodic ? <div className="sourcePanoramaActions"><span className="cardMeta">{text("seam_help")}</span><button type="button" className="iconButton" aria-label={text("seam_left")} onClick={() => { cancelGesture(); setSeamOffset((value) => wrapPanoramaCoordinate(value + 0.125)); }}><i className="fa-solid fa-arrow-left" aria-hidden="true" /></button><button type="button" className="iconButton" aria-label={text("seam_right")} onClick={() => { cancelGesture(); setSeamOffset((value) => wrapPanoramaCoordinate(value - 0.125)); }}><i className="fa-solid fa-arrow-right" aria-hidden="true" /></button></div> : null}
    {mode === "area" ? <details><summary>{text("adjust_selection")}</summary><p className="cardMeta">{text("keyboard_help")}</p><div className="sourcePanoramaActions" role="group" aria-label={text("move_selection")}>
      {([[-0.01, 0, "left"], [0.01, 0, "right"], [0, -0.01, "up"], [0, 0.01, "down"]] as const).map(([horizontal, vertical, direction]) => <button type="button" className="iconButton" key={direction} disabled={editingDisabled} aria-label={text(`move_${direction}`)} onClick={() => adjust("move", horizontal, vertical)}><i className={`fa-solid fa-arrow-${direction}`} aria-hidden="true" /></button>)}
      <button type="button" className="chipButton" disabled={editingDisabled} onClick={() => adjust("e", -0.01, 0)}>{text("narrower")}</button><button type="button" className="chipButton" disabled={editingDisabled} onClick={() => adjust("e", 0.01, 0)}>{text("wider")}</button>
      <button type="button" className="chipButton" disabled={editingDisabled} onClick={() => adjust("s", 0, -0.01)}>{text("shorter")}</button><button type="button" className="chipButton" disabled={editingDisabled} onClick={() => adjust("s", 0, 0.01)}>{text("taller")}</button>
    </div></details> : null}
    </div>
    {points ? <div className="sourcePanoramaPointTools">
      {pointInfo}
      {deleting ? <section className="sourcePanoramaNotice" role="group" aria-label={text("points_delete_confirmation")} aria-busy={submitting === "delete"}>
        <h3>{text("points_delete_confirmation")}</h3>
        <p>{text(deleting.length === 1 ? "point_delete_explanation" : "points_delete_explanation", { count: deleting.length.toLocaleString(locale), camera: contextLabel })}</p>
        <p>{linkedPresets
          ? text(linkedPresets === 1 ? "points_delete_preset" : "points_delete_presets", { count: linkedPresets.toLocaleString(locale) })
          : text(deleting.length === 1 ? "point_delete_no_presets" : "points_delete_no_presets")}</p>
        <p className="cardMeta">{text("points_delete_keep_panorama")}</p>
        <div className="sourcePanoramaActions">
          <button ref={cancelDelete} type="button" className="chipButton" disabled={Boolean(submitting)} onClick={closeDeletion}>{text("points_delete_cancel")}</button>
          <button type="button" className="dangerButton" disabled={operationDisabled} onClick={() => void confirmDeletion()}>{text(submitting === "delete" ? "points_deleting" : "points_delete_confirm")}</button>
        </div>
      </section> : null}
      <PanoramaPointList points={visiblePoints} selectedId={selectedId} editable={!editingDisabled && !deleting} placementEnabled={Boolean(coverage) && persistenceOptions.length > 0} persistenceOptions={persistenceOptions} text={text} select={selectPoint} rename={(id, name) => updatePoint(id, { name: name || null })} remove={(id) => { update({ ...historyRef.current.present, points: historyRef.current.present.points.filter((item) => item.id !== id) }); setSelectedId(null); }} deletePoints={onDeletePoints ? (selected, trigger) => { deleteTrigger.current = trigger; deletionRevision.current = catalogRevision; setDeleting(selected); } : undefined} copy={beginPlacement} changePersistence={(id, persistence) => updatePoint(id, { persistence })} eligible={(item) => pointInsidePanoramaCrop(item, crop, periodic)} add={() => beginPlacement()} />
    </div> : null}
    </div>
    </div>
    <div className="sourcePanoramaFooter sourcePanoramaEditorFooter"><p className="cardMeta">{text(points ? "points_non_destructive" : "crop_non_destructive")}</p><div className="sourcePanoramaActions">
      <button type="button" className="chipButton" disabled={(busy && !preparing) || submitting === "save"} onClick={requestClose}>{text("close_editor")}</button>
      {preparationActive && onStopPreparation ? <button type="button" className="dangerButton" onClick={onStopPreparation}>{text("points_job_stop")}</button> : <>
      <button type="button" className={points && (onPrepare || onApply) ? "chipButton" : "primaryButton"} disabled={editingDisabled || saveDisabled || Boolean(firstCorner)} onClick={() => void submit("save")}>{text(submitting === "save" ? "saving_crop" : points ? "save_draft" : "save_crop")}</button>
      {points && onApply ? <button type="button" className={pending.length && onPrepare ? "chipButton" : "primaryButton"} disabled={editingDisabled || saveDisabled || Boolean(firstCorner)} onClick={() => void submit("apply")}>{text("points_apply_configuration")}</button> : null}
      {points && pending.length && onPrepare ? <button type="button" className="primaryButton" disabled={editingDisabled || saveDisabled || invalidPending || insufficientCapacity || Boolean(prepareDisabledReason) || Boolean(firstCorner)} onClick={() => void submit("prepare")}>{text(pending.length === 1 ? "prepare_point" : "prepare_points", { count: pending.length })}</button> : null}
      </>}
    </div>
    {prepareDisabledReason || insufficientCapacity || (pending.length > 0 && invalidPending) ? <p className="cardMeta" role="status">{prepareDisabledReason || text(insufficientCapacity ? "points_capacity_full" : "points_invalid_targets")}</p> : null}
    </div>
    {confirmClose ? <div className="sourcePanoramaNotice sourcePanoramaCloseNotice" role="status"><p>{text(points ? "unsaved_points" : "unsaved_crop")}</p><button ref={continueButton} type="button" className="chipButton" onClick={() => setConfirmClose(false)}>{text("continue_editing")}</button><button type="button" className="chipButton" onClick={onClose}>{text(points ? "discard_points" : "discard_crop")}</button></div> : null}
    </section>
  </dialog>, document.body);
}
