import React, { useEffect, useRef, useState } from "react";
import { requestJson, type CompositionElement, type HostI18n } from "@toposync/plugin-api";
import { LoadStatus, PlaceSelect, usePassageResource, type NamedPlace, type Translate } from "./PassagePanelFields";

export type GeometrySuggestion = { barrier_id: string; opening_id: string; scope_id: string; days: number; passages: number };
type Point = { x: number; z: number };
type Bin = { start_m: number; end_m: number; kind: "situated" | "ambiguous"; passages: number };
type Review = {
  barrier_id: string; opening_id: string; scope_id: string; geometry_revision: string;
  barrier_name: string; opening_name: string; start_m: number; end_m: number; drawing_tolerance_m: number;
  drawing_source: unknown[]; length_m: number; vertices: [Point, Point]; bins: Bin[]; days: number; passages: number; can_test: boolean;
  category: string; view_id: string; source_id: string;
};
type ReviewProps = { wall?: CompositionElement; camera: string; composition: string; item: GeometrySuggestion; t: Translate; locale: string };

function ReviewPlot({ review, locale, t }: { review: Review; locale: string; t: Translate }) {
  const label = (key: string, data?: Record<string, unknown>) => t("ext.cameras.passageReview." + key, data);
  const metres = (value: number) => new Intl.NumberFormat(locale, { maximumFractionDigits: 2 }).format(value);
  const [a, b] = review.vertices;
  // Orient the selected wall in the ground plane. Zoom around the opening on long walls.
  const padding = Math.max(2, review.end_m - review.start_m, 2 * review.drawing_tolerance_m);
  const from = Math.max(0, review.start_m - padding), to = Math.min(review.length_m, review.end_m + padding);
  const center = (from + to) / 2, span = to - from;
  const dx = (b.x - a.x) / review.length_m, dz = (b.z - a.z) / review.length_m;
  const scale = Math.min(324 / Math.max(0.01, span * Math.abs(dx)), 130 / Math.max(0.01, span * Math.abs(dz)));
  const coordinate = (distance: number, offset = 0) => ({
    x: 180 + (distance - center) * scale * dx - offset * dz,
    y: 85 + (distance - center) * scale * dz + offset * dx,
  });
  const segment = (start: number, end: number, color: string, width: number, offset = 0, dash?: string) => {
    const left = Math.max(start, from), right = Math.min(end, to);
    if (right <= left) return null;
    const p = coordinate(left, offset), q = coordinate(right, offset);
    return <line x1={p.x} y1={p.y} x2={q.x} y2={q.y} stroke={color} strokeWidth={width} strokeDasharray={dash} />;
  };
  const margin = review.drawing_tolerance_m;
  const displayed = review.bins.filter(bin => bin.end_m > from && bin.start_m < to);
  return <figure style={{ margin: "0.5em 0" }}>
    <svg role="img" aria-label={label("overlay", { opening: review.opening_name || review.opening_id, wall: review.barrier_name || review.barrier_id })}
      viewBox="0 0 360 170" style={{ width: "100%", maxWidth: 520, background: "rgba(128,128,128,.1)" }}>
      {segment(from, to, "currentColor", 5)}
      {segment(review.start_m, review.end_m, "#25984b", 8)}
      {[review.start_m, review.end_m].map(edge => <g key={edge}>{segment(edge - margin, edge + margin, "#d89322", 12)}</g>)}
      {displayed.map(bin => <g key={JSON.stringify([bin.kind, bin.start_m, bin.end_m])}>
        <title>{label(bin.kind)} · {bin.passages}</title>
        {segment(bin.start_m, bin.end_m, bin.kind === "ambiguous" ? "#c15b32" : "#3080c0",
          Math.min(12, 2 + Math.sqrt(bin.passages)), bin.kind === "ambiguous" ? -13 : 13, bin.kind === "ambiguous" ? "3 2" : undefined)}
      </g>)}
    </svg>
    <figcaption>{label("legend", { start: metres(review.start_m), end: metres(review.end_m), margin: metres(margin) })}</figcaption>
    {displayed.length ? <details><summary>{label("distribution")}</summary>
      <ul>{displayed.map(bin => <li key={JSON.stringify([bin.kind, bin.start_m, bin.end_m])}>
        {metres(bin.start_m)}–{metres(bin.end_m)} m · {label(bin.kind)} · {label("passages", { count: bin.passages })}
      </li>)}</ul>
    </details> : <p>{label("smallSample")}</p>}
  </figure>;
}

type TestResult = "unobserved" | "multiple" | "unqualified" | "in_opening" | "at_edge" | "nearby_restricted" | "inconclusive";
function PassageCheck({ query, disabled, t }: { query: string; disabled: boolean; t: Translate }) {
  const label = (key: string, data?: Record<string, unknown>) => t("ext.cameras.passageReview." + key, data);
  const [session, setSession] = useState<{ token: string; seconds: number } | null>(null);
  const [busy, setBusy] = useState(false);
  const [expired, setExpired] = useState(false);
  useEffect(() => {
    setExpired(false);
    if (!session) return;
    const timer = window.setTimeout(() => setExpired(true), 1000 * session.seconds);
    return () => window.clearTimeout(timer);
  }, [session]);
  const [result, setResult] = useState<TestResult | "failed" | null>(null);
  const request = useRef<AbortController>();
  useEffect(() => () => request.current?.abort(), []);
  async function run() {
    if (busy) return;
    const controller = new AbortController();
    request.current = controller;
    setBusy(true);
    try {
      const options = { method: "POST", signal: controller.signal, cache: "no-store" } as const;
      if (session) {
        const data = await requestJson<{ result: TestResult }>("/api/cameras/passage-profile/review/test/finish?" + query, {
          ...options, headers: { "Content-Type": "application/json" }, body: JSON.stringify({ token: session.token }),
        });
        setResult(data.result); setSession(null);
      } else {
        const data = await requestJson<{ token: string; seconds: number }>("/api/cameras/passage-profile/review/test?" + query, options);
        setResult(null); setSession(data);
      }
    } catch (error) {
      if (!controller.signal.aborted) {
        setResult("failed");
        if ([401, 403, 404].includes((error as { status?: number }).status ?? 0)) setSession(null);
      }
    } finally { if (!controller.signal.aborted) setBusy(false); }
  }
  return <div>
    <p>{session ? label(expired ? "elapsed" : "walk", { seconds: session.seconds }) : label("checkHelp")}</p>
    <button type="button" className="chipButton" disabled={busy || disabled} onClick={() => void run()}>{label(session ? "finish" : "start")}</button>
    <div role="status" style={{ minHeight: "1.5em" }}>{result ? label(result) : null}</div>
  </div>;
}

function drawingMatches(wall: CompositionElement, saved: unknown[]) {
  const points = [wall.props.a, wall.props.b] as Array<Partial<Point> | null>;
  const openings = Array.isArray(wall.props.openings) ? wall.props.openings : [];
  const authored = [...points.map(p => [p?.x, p?.z]), wall.props.drawing_tolerance_m ?? null,
    openings.filter(o => o?.kind === "door").map(o => [o?.id, o?.kind, o?.passage_kind, o?.center_m, o?.width_m, o?.drawing_tolerance_m])];
  return JSON.stringify(authored) === JSON.stringify(saved);
}

export function PassageGeometryReview({ camera, composition, item, t, locale, wall }: ReviewProps) {
  const [open, setOpen] = useState(false);
  const query = String(new URLSearchParams({ camera_id: camera, composition_id: composition, barrier_id: item.barrier_id,
    opening_id: item.opening_id, scope_id: item.scope_id }));
  const resource = usePassageResource<Review>(open && item.scope_id ? "/api/cameras/passage-profile/review?" + query : "");
  const review = resource.data;
  const staleDrawing = Boolean(wall && review && !drawingMatches(wall, review.drawing_source));
  return <details onToggle={e => setOpen(e.currentTarget.open)}>
    <summary>{t("ext.cameras.passageReview.show")}</summary>
    {open && <><LoadStatus t={t} resource={resource} />
      {staleDrawing && <p role="status">{t("ext.cameras.passageReview.drawingChanged")} <button type="button" className="chipButton" onClick={resource.refresh}>{t("ext.cameras.passage.retry")}</button></p>}
      {!staleDrawing && review?.scope_id === item.scope_id && review.barrier_id === item.barrier_id && review.opening_id === item.opening_id && <>
        <p>{t("ext.cameras.passageReview.source", { camera, source: review.source_id, view: review.view_id, category: review.category })}</p>
        <ReviewPlot review={review} locale={locale} t={t} />
        {review.can_test && <PassageCheck key={query + review.geometry_revision} query={query} disabled={resource.status !== "ready"} t={t} />}
      </>}
    </>}
  </details>;
}

function WallSuggestions({ camera, composition, wall, i18n }: { camera: string; composition: string; wall: CompositionElement; i18n: HostI18n }) {
  const { t, locale } = i18n.useI18n();
  const query = String(new URLSearchParams({ camera_id: camera, composition_id: composition }));
  const profile = usePassageResource<{ geometry_suggestions: GeometrySuggestion[] }>("/api/cameras/passage-profile?" + query);
  const items = profile.data?.geometry_suggestions.filter(item => item.barrier_id === wall.id && item.scope_id);
  const openings = Array.isArray(wall.props.openings) ? wall.props.openings : [];
  return <><LoadStatus t={t} resource={profile} />
    {items?.length === 0 && <p>{t("ext.cameras.passageReview.noSuggestions")}</p>}
    {items?.map(item => <section key={JSON.stringify([item.scope_id, item.opening_id])}>
      <p>{t("ext.cameras.passage.suggestion", { opening: openings.find(o => o?.id === item.opening_id)?.name || item.opening_id, barrier: wall.name || wall.id, days: item.days })}</p>
      <PassageGeometryReview camera={camera} composition={composition} item={item} t={t} locale={locale} wall={wall} />
    </section>)}
  </>;
}

export function WallPassageReviews({ element, elements, compositionId, i18n }: {
  element: CompositionElement; elements: CompositionElement[]; compositionId: string; i18n: HostI18n;
}) {
  const { t } = i18n.useI18n();
  const [open, setOpen] = useState(false), [chosen, setChosen] = useState("");
  const ids = elements.filter(el => el.type === "com.toposync.cameras.camera").map(el => el.props.camera_id);
  const cameras = usePassageResource<{ cameras: NamedPlace[] }>(open ? "/api/cameras/index" : "");
  const choices = cameras.data?.cameras.filter(c => ids.includes(c.id));
  const camera = choices?.find(c => c.id === chosen) || (choices?.length === 1 ? choices[0] : undefined);
  if (!ids.length || !Array.isArray(element.props.openings) || !element.props.openings.some(o => o?.kind === "door")) return null;
  return <details onToggle={e => setOpen(e.currentTarget.open)}><summary>{t("ext.cameras.passageReview.wallHistory")}</summary>
    {open && <><LoadStatus resource={cameras} t={t} />
      {choices && choices.length > 1 && <PlaceSelect value={camera?.id || ""} select={setChosen} choices={choices}
        label={t("ext.cameras.passage.camera")} placeholder={t("ext.cameras.passage.chooseCamera")} t={t} />}
      {choices?.length === 0 && <p>{t("ext.cameras.passageReview.noCamera")}</p>}
      {camera && <WallSuggestions key={JSON.stringify([camera.id, compositionId, element.id])} camera={camera.id} composition={compositionId} wall={element} i18n={i18n} />}
    </>}
  </details>;
}
