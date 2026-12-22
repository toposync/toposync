import { fetchToposync } from "@toposync/plugin-api";
import React, { useEffect, useMemo, useRef, useState } from "react";
import { activityError, activityUrl, getActivityImages, type ActivityImage, type ActivityImagePage } from "../../util/activity";
import { i18n } from "../../util/i18n";
import { imageAt, imageAvailable, publishPlayback, sameImageSource } from "./activityPlayback";
import { activityDate, activityMeasure, activityNumber, activitySourceLabel, type RecordedSource } from "./activityLabels";

function photoError(error: unknown) {
  const reason = activityError(error);
  if (reason === "deleted" || reason === "timeExpired") return reason;
  return reason === "unavailable" ? "photoUnavailable" : reason === "expired" ? "photoExpired" : "photoError";
}

export function ActivitySequence({ identifier, participant, observedEnd, clockDomain, expectPhoto, sources, evidence }: {
  identifier: string; participant: string; observedEnd?: number; clockDomain?: string; expectPhoto?: boolean;
  sources?: RecordedSource[]; evidence?: Record<string, RecordedSource>;
}) {
  const { t, locale } = i18n.useI18n();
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
        // Continue checking access while a retained image is displayed.
        if (waiting || value.images.length) timer = setTimeout(load, waiting ? 1500 : 5000);
      }).catch(error => { if (!controller.signal.aborted) { setPage(null); setError(photoError(error)); publishPlayback(null); } });
    };
    const hide = () => { if (document.hidden) { setPlaying(false); setPage(null); publishPlayback(null); } else load(); };
    load(); document.addEventListener("visibilitychange", hide);
    return () => { controller.abort(); clearTimeout(timer); publishPlayback(null); document.removeEventListener("visibilitychange", hide); };
  }, [identifier, after, participant, refresh, expectPhoto]);
  const images = useMemo(() => (page?.images || []).filter(item => !participant || item.participant_id === participant), [page, participant]);
  const scopes = useMemo(() => images.filter((item, index) => !images.slice(0, index).some(other => sameImageSource(item, other))), [images]);
  const selectedScope = scopes.find(item => item.id === scope) || scopes[0];
  const frames = useMemo(() => images.filter(item => selectedScope && sameImageSource(item, selectedScope)).sort((a, b) => a.observed_at - b.observed_at), [images, selectedScope]);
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
  const current = imageAt(frames, time);
  const currentImages = current ? frames.filter(item => item.frame_sequence === current.frame_sequence && item.observed_at === current.observed_at && imageAvailable(item)) : [];
  const selectionKey = currentImages.map(item => `${item.id}:${item.expires_at}`).join(",");
  useEffect(() => {
    setUrls([]); publishPlayback(null);
    if (!current?.image_href) return;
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
      return { image: item, url, trail: frames.filter(frame => frame.participant_id === item.participant_id && frame.observed_at <= item.observed_at) };
    }))).then(samples => {
      if (controller.signal.aborted) return;
      const valid = samples.filter((sample): sample is NonNullable<typeof sample> => !!sample);
      setUrls(valid.map(({image, url}) => ({image, url})));
      if (valid.length) publishPlayback({ occurrence: identifier, ...valid[0], companions: valid.slice(1) });
    }).catch(error => { if (!controller.signal.aborted) { setError(photoError(error)); setUrls([]); publishPlayback(null); } });
    const expiry = setTimeout(() => { setExpired(true); setUrls([]); publishPlayback(null); }, Math.max(0, Math.min(...currentImages.map(item => item.expires_at)) * 1000 - Date.now()));
    return () => { controller.abort(); clearTimeout(expiry); objectUrls.forEach(url => URL.revokeObjectURL(url)); publishPlayback(null); };
  }, [identifier, selectionKey]);
  if (!page && !error) return <p role="status">{t("activity.photoLoading")}</p>;
  const retry = <button className="chipButton" type="button" onClick={() => setRefresh(value => value + 1)}>{t("activity.refresh")}</button>;
  if (error) return <p role="alert">{t(`activity.${error}`)} {retry}</p>;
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
    <div className="activitySequenceFrame">{urls.length ? urls.map(({ image, url }, index) =>
      <img key={image.id} src={url} data-image-id={image.id} alt={t("activity.photoDescription", { number: index + 1, source: sourceLabel(image) })} />
    ) : <span role="status">{t(expired ? "activity.photoExpired" : current?.image_href ? "activity.photoLoading" : "activity.gap")}</span>}</div>
    {current && urls.length > 0 && <p>{t("activity.photoExpiry", { date: activityDate(locale, current.expires_at) })}</p>}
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
