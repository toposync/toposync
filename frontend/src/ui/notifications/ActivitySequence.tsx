import { fetchToposync } from "@toposync/plugin-api";
import React, { useEffect, useMemo, useRef, useState } from "react";
import { activityError, activityUrl, getActivityImages, type ActivityEvidence, type ActivityImage, type ActivityImagePage } from "../../util/activity";
import { i18n } from "../../util/i18n";
import { hasPosition, imageAt, imageAvailable, publishPlayback, sameImageSource, selectionSamples } from "./activityPlayback";
import { activityDate, activityMeasure, activityNumber, activitySourceLabel, type RecordedSource } from "./activityLabels";

function photoError(error: unknown) {
  const reason = activityError(error);
  if (reason === "deleted" || reason === "timeExpired") return reason;
  return reason === "unavailable" ? "photoUnavailable" : reason === "expired" ? "photoExpired" : "photoError";
}

export function ActivitySequence({ identifier, participant, observedEnd, clockDomain, expectPhoto, sources, evidence, expiresAt, detailsOpen, onAccessLost }: {
  identifier: string; participant: string; observedEnd?: number; clockDomain?: string; expectPhoto?: boolean;
  sources?: RecordedSource[]; evidence: Record<string, ActivityEvidence>; expiresAt: number; detailsOpen: boolean;
  onAccessLost: (reason: ReturnType<typeof activityError>) => void;
}) {
  const { t, locale } = i18n.useI18n();
  const hasObservations = Object.keys(evidence).length > 0;
  const [pending, setPending] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const [expired, setExpired] = useState(false);
  const [after, setAfter] = useState(0);
  const [previous, setPrevious] = useState<number[]>([]);
  const [page, setPage] = useState<ActivityImagePage | null>(null);
  const [error, setError] = useState("");
  const [playing, setPlayingState] = useState(false);
  const playingNow = useRef(false);
  const setPlaying = (value: boolean) => { playingNow.current = value; setPlayingState(value); };
  const [time, setTime] = useState(0);
  const [urls, setUrls] = useState<Array<{ image: ActivityImage; url: string }>>([]);
  const [scope, setScope] = useState("");
  useEffect(() => { if (!detailsOpen) setPlaying(false); }, [detailsOpen]);
  useEffect(() => { setAfter(0); setPrevious([]); setPage(null); setPlaying(false); }, [identifier, participant]);
  useEffect(() => {
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    setPage(null); setError(""); setPlaying(false); setExpired(false); publishPlayback(null);
    const deadline = performance.now() + 30_000;
    const load = () => {
      clearTimeout(timer);
      if (document.hidden) return;
      void getActivityImages(identifier, after, controller.signal).then(value => {
        if (controller.signal.aborted || document.hidden) return;
        const state = value.capture?.state;
        const waiting = !value.images.length && performance.now() < deadline &&
          (state === "pending" || ((!state || state === "unknown") && expectPhoto === true));
        setPending(waiting);
        setPage(value);
        // This endpoint checks the occurrence permissions even for text-only events.
        if (waiting || value.images.length || hasObservations) timer = setTimeout(load, waiting ? 1500 : 5000);
      }).catch(error => {
        if (controller.signal.aborted) return;
        setPage(null); setPlaying(false); publishPlayback(null);
        const failure = activityError(error);
        if (failure === "unavailable" || failure === "expired" || failure === "timeExpired" || failure === "deleted") onAccessLost(failure);
        else setError(photoError(error));
      });
    };
    const hide = () => { if (document.hidden) { setPlaying(false); setPage(null); publishPlayback(null); } else load(); };
    load(); document.addEventListener("visibilitychange", hide);
    return () => { controller.abort(); clearTimeout(timer); publishPlayback(null); document.removeEventListener("visibilitychange", hide); };
  }, [identifier, after, participant, refresh, expectPhoto, hasObservations, onAccessLost]);
  const images = useMemo(() => (page?.images || []).filter(item => !participant || item.participant_id === participant)
    .sort((a, b) => a.observed_at - b.observed_at), [page, participant]);
  const scopes = useMemo(() => images.filter((item, index) => !images.slice(0, index).some(other => sameImageSource(item, other))), [images]);
  const selectedScope = scopes.find(item => item.id === scope) || scopes[0];
  const frames = useMemo(() => images.filter(item => selectedScope && sameImageSource(item, selectedScope)), [images, selectedScope]);
  const start = frames[0]?.observed_at || 0, captureEnd = frames.at(-1)?.observed_at || start;
  const end = observedEnd !== undefined && clockDomain === selectedScope?.clock_domain
    ? Math.max(captureEnd, Math.min(observedEnd, captureEnd + 1 / (frames.at(-1)?.rate || 1))) : captureEnd;
  const frameCount = new Set(frames.map(item => item.frame_sequence)).size;
  useEffect(() => { setTime(start); setPlaying(false); }, [start, after, scope]);
  useEffect(() => {
    if (!playing) return;
    let previousTime = performance.now();
    const timer = setInterval(() => {
      if (!playingNow.current) return;
      const now = performance.now(), elapsed = (now - previousTime) / 1000;
      previousTime = now;
      setTime(value => { if (!playingNow.current) return value; if (value + elapsed >= end) { setPlaying(false); return end; } return value + elapsed; });
    }, 50);
    return () => clearInterval(timer);
  }, [playing, end]);
  // Recompute the whole trail at its earliest expiry, including previous frames.
  // A clock near the end of retention must not wait for the next access check.
  useEffect(() => {
    const now = Date.now();
    const next = Math.min(...images.map(item => item.expires_at * 1000).filter(expiry => expiry > now));
    if (!Number.isFinite(next)) return;
    const timer = setTimeout(() => {
      setExpired(true);
      setPage(previousPage => previousPage ? { ...previousPage } : null);
    }, Math.min(Math.ceil(next - now), 2147483647));
    return () => clearTimeout(timer);
  }, [images]);
  const current = imageAt(frames, time);
  const currentImages = useMemo(() => current ? frames.filter(item => item.frame_sequence === current.frame_sequence
    && item.observed_at === current.observed_at && imageAvailable(item)) : [], [current, frames]);
  const selectionKey = detailsOpen ? currentImages.map(item => `${item.id}:${item.expires_at}`).join(",") : "";
  useEffect(() => {
    setUrls([]);
    if (!detailsOpen || !current?.image_href || error) return;
    setExpired(false);
    const controller = new AbortController();
    const objectUrls: string[] = [];
    void Promise.all(currentImages.map(item => fetchToposync(activityUrl(identifier, `/images/${encodeURIComponent(item.id)}`), { signal: controller.signal, cache: "no-store" }).then(response => {
      if (!response.ok) throw Object.assign(new Error("Image unavailable"), { status: response.status });
      return response.blob();
    }).then(async blob => {
      if (controller.signal.aborted) return;
      const url = URL.createObjectURL(blob); objectUrls.push(url);
      const decoded = new Image();
      decoded.src = url;
      await decoded.decode();
      if (!decoded.naturalWidth || !imageAvailable(item)) return;
      return { image: item, url };
    }))).then(samples => {
      if (controller.signal.aborted) return;
      setUrls(samples.filter((sample): sample is NonNullable<typeof sample> => !!sample));
    }).catch(error => {
      if (controller.signal.aborted) return;
      setPlaying(false); setError(photoError(error)); setUrls([]);
      if (error?.status === 401 || error?.status === 403) onAccessLost("unavailable");
    });
    return () => { controller.abort(); objectUrls.forEach(url => URL.revokeObjectURL(url)); };
  }, [identifier, selectionKey, error, onAccessLost]);

  // Geometry belongs to the selected event. Photos only decorate a visible
  // playhead, and can be released immediately when the player closes.
  const photos = useMemo(() => detailsOpen ? urls.filter(({ image }) => imageAvailable(image)
    && currentImages.some(item => item.id === image.id && item.expires_at === image.expires_at)) : [],
    [detailsOpen, urls, currentImages]);
  // Choose one authorized record for the entire selection. A sparse page of
  // retained photos must not replace the route when opening the player.
  const timeline = useMemo(() => {
    const observations = Object.values(evidence)
      .filter(item => !participant || item.participant_id === participant)
      .map(item => ({ ...item, available: true, expires_at: expiresAt }));
    return observations.filter(hasPosition).length > images.filter(hasPosition).length
      ? observations.sort((a, b) => a.observed_at - b.observed_at) : images;
  }, [evidence, participant, expiresAt, images]);
  // At rest on the first frame the whole route is visible, including on mobile.
  // While playing, keep the elapsed segments through gaps without holding a photo.
  const replayClock = detailsOpen && (playing || time > start) ? selectedScope?.clock_domain : undefined;
  const nextPoint = replayClock === undefined ? -1 : timeline.findIndex(point => point.observed_at > time);
  const tracks = useMemo(() => selectionSamples(nextPoint < 0 ? timeline : timeline.slice(0, nextPoint))
    .filter(sample => replayClock === undefined || sample.image.clock_domain === replayClock), [timeline, nextPoint, replayClock]);
  useEffect(() => {
    // A decode error does not invalidate the position already authorized by
    // the metadata request. Access and retention errors still clear it.
    if (!page || (error && error !== "photoError") || document.hidden) { publishPlayback(null); return; }
    // These are independent, positioned playheads. Never graft an image onto
    // another participant's observation or another floor's coordinates.
    const heads = detailsOpen ? currentImages.filter(hasPosition).map(image => ({
      image, url: photos.find(photo => photo.image.id === image.id)?.url, trail: [],
    })) : [];
    const [first, ...companions] = [...heads, ...tracks];
    publishPlayback(first ? { occurrence: identifier, ...first, companions } : null);
  }, [identifier, detailsOpen, page, error, currentImages, photos, tracks]);
  if (!detailsOpen) return null;
  if (!page && !error) return <p role="status">{t("activity.photoLoading")}</p>;
  const retry = <button className="chipButton" type="button" onClick={() => setRefresh(value => value + 1)}>{t("activity.refresh")}</button>;
  if (error) return <p role="alert">{t(`activity.${error}`)} {retry}</p>;
  if (images.length && !after && !page?.next_cursor && !images.some(imageAvailable)) {
    const ended = images.every(item => item.expires_at * 1000 <= Date.now());
    return <p role="status">{t(ended ? "activity.photoExpired" : "activity.photoUnavailable")}</p>;
  }
  if (!images.length && !after && !page?.next_cursor) {
    if (expired) return <p role="status">{t("activity.photoExpired")}</p>;
    const state = page?.capture?.state;
    if (state === "failed") return <p role="alert">{t("activity.captureFailed")} {retry}</p>;
    if (state === "expired") return <p role="status">{t("activity.photoExpired")}</p>;
    if (state === "text_only" || (!state && expectPhoto === false)) return <p>{t("activity.textOnly")}</p>;
    if (pending) return <p role="status">{t("activity.capturePending")}</p>;
    return <p role="status">{t("activity.noPhoto")} {retry}</p>;
  }
  const sourceLabel = (image: ActivityImage) => activitySourceLabel(t, evidence?.[image.evidence_id] ?? image, sources);
  const elapsed = Math.max(0, Math.min(end, time) - start);
  const duration = end - start;
  return <section className="activitySequence" aria-label={t("activity.sequence")}>
    {scopes.length > 1 && <label>{t("activity.source_select")}
      <select className="input" value={selectedScope?.id} onChange={event => setScope(event.target.value)}>
        {scopes.map((item, index) => <option key={item.id} value={item.id}>{sourceLabel(item)} · {t("activity.session", { number: index + 1 })}</option>)}
      </select>
    </label>}
    <div className="activitySequenceFrame">{photos.length ? photos.map(({ image, url }, index) =>
      <img key={image.id} src={url} data-image-id={image.id} alt={t("activity.photoDescription", { number: index + 1, source: sourceLabel(image) })} />
    ) : <span role="status">{t(expired ? "activity.photoExpired" : current?.image_href ? "activity.photoLoading" : "activity.gap")}</span>}</div>
    {current && photos.length > 0 && <p>{t("activity.photoExpiry", { date: activityDate(locale, current.expires_at) })}</p>}
    {frames.length > 1 && <div className="activitySequenceControls"><button className="chipButton" type="button" aria-pressed={playing} onClick={() => { if (time >= end) setTime(start); setPlaying(!playing); }}>{t(playing ? "activity.pause" : "activity.play")}</button>
      <input aria-label={t("activity.sequence_time")} aria-valuetext={t("activity.timelinePosition", {
        elapsed: activityMeasure(t, locale, elapsed, "second"), duration: activityMeasure(t, locale, duration, "second"),
      })} type="range" min={start} max={end || start + 1} step="any" value={Math.max(start, Math.min(end, time))} disabled={frames.length < 2} onChange={event => { setPlaying(false); setTime(Number(event.target.value)); }} />
      <output aria-live="off">{activityNumber(locale, elapsed, 2)} / {activityNumber(locale, duration, 2)} s</output></div>}
    <details><summary>{t("activity.imageDetails")}</summary>
    <p>{frameCount === 1 ? t("activity.frame") : t("activity.image_rate", { count: activityNumber(locale, frameCount),
      rate: captureEnd > start ? activityNumber(locale, (frameCount - 1) / (captureEnd - start), 2) : "—" })}</p>
    <p>{current ? t(current.kind === "segmentation" ? "activity.segmented" : "activity.cropped") : t("activity.gap")}
      {current?.members?.length ? ` · ${t(current.members.length === 1 ? "activity.retainedOne" : "activity.retainedGroup", { count: current.members.length })}` : ""}</p>
    </details>
    {(previous.length > 0 || page?.next_cursor != null) && <div className="activitySequenceControls"><button className="chipButton" type="button" disabled={!previous.length} onClick={() => { setAfter(previous.at(-1)!); setPrevious(previous.slice(0, -1)); }}>{t("activity.previous")}</button><button className="chipButton" type="button" disabled={!page?.next_cursor} onClick={() => { setPrevious([...previous, after]); setAfter(page!.next_cursor!); }}>{t("activity.next")}</button></div>}
  </section>;
}
