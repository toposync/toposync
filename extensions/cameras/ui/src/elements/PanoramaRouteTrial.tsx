import React, { useState } from "react";
import { resolveToposyncUrl } from "@toposync/plugin-api";
import type { HostI18n } from "@toposync/plugin-api";

import type { AttentionRoute, AttentionRouteStage } from "../types";
import type { RouteTrialState } from "./useAttentionRouteTrial";

type Props = { state: RouteTrialState; i18n: HostI18n };

// Fit the projected floor sector in the wide photo only. Keep the original
// framing accessible: the sector alone cannot locate a person's head.
function sectorCrop(bounds: AttentionRouteStage["sector_bounds"], aspect: number) {
  if (!bounds || !aspect) return;
  const { x, y, width, height } = bounds;
  if (![x, y, width, height].every(Number.isFinite) || x < 0 || y < 0 || width <= 0 || height <= 0
    || x + width > 1 || y + height > 1) return;
  const relative = aspect / (16 / 9);
  const w = Math.min(1, relative), h = Math.min(1, 1 / relative);
  const scale = Math.max(1, .8 / Math.max(width * w, height * h));
  function offset(center: number, size: number) {
    const available = Math.max(0, (size * scale - 1) / 2);
    return Math.max(-available, Math.min(available, (.5 - center) * scale * size)) * 100;
  }
  return { transform: `translate(${offset(x + width / 2, w)}%, ${offset(y + height / 2, h)}%) scale(${scale})` };
}

function RoutePhoto({ url, label, unavailable, bounds, report }: {
  url?: string; label: string; unavailable: string; bounds?: AttentionRouteStage["sector_bounds"];
  report: RouteTrialState["reportPhoto"];
}) {
  const [aspect, setAspect] = useState(0);
  if (!url || aspect < 0) return <div className="cameraRouteMissing">{unavailable}</div>;
  const src = resolveToposyncUrl(url);
  return <a className="cameraRoutePhoto" href={src} target="_blank" rel="noopener noreferrer">
    <img src={src} alt={label} style={sectorCrop(bounds, aspect)}
      onLoad={event => { setAspect(event.currentTarget.naturalWidth / event.currentTarget.naturalHeight); report(url, true); }}
      onError={() => { setAspect(-1); report(url, false); }} />
  </a>;
}

function RouteImages({ route, state, i18n }: Props & { route: AttentionRoute }) {
  const { t, locale } = i18n.useI18n();
  const [selected, setSelected] = useState("");
  const [crop, setCrop] = useState(true);
  const trial = route.trials.find(item => item.id === selected) ?? route.trials.at(-1);
  if (!trial) return null;
  const sourceId = route.zoom_source_id;
  const missing = t("ext.cameras.panorama.route_photo_unavailable");
  const format = new Intl.NumberFormat(locale, { maximumFractionDigits: 2 }).format;
  const times = route.trials.flatMap(item => item.status === "passed" && item.outbound_seconds != null
    ? [item.outbound_seconds] : []).sort((a, b) => a - b);
  const middle = Math.floor(times.length / 2);
  return <>
    {route.consecutive_passes >= route.required_passes && times.length === route.required_passes ? <p>
      {t("ext.cameras.panorama.route_outbound_summary", {
        median: format((times[middle] + times[times.length - 1 - middle]) / 2),
        worst: format(times[times.length - 1]),
      })}
    </p> : null}
    <label className="field">
      <span className="label">{t("ext.cameras.panorama.route_images")}</span>
      <select className="input" value={trial.id} onChange={event => {
        if (state.referenceId) state.reviewReference("");
        setSelected(event.target.value);
      }}>
        {route.trials.map((item, index) => <option key={item.id} value={item.id}>
          {index + 1} · {t(`ext.cameras.panorama.route_${item.status}`)}
        </option>)}
      </select>
    </label>
    {trial.outbound_seconds != null ? <p className="cardMeta">
      {t("ext.cameras.panorama.route_outbound", { seconds: format(trial.outbound_seconds) })}
    </p> : null}
    {trial.reason && trial.status !== "passed" ? <p role="status">
      {t(`ext.cameras.panorama.error_${trial.reason}`, {}, t("ext.cameras.panorama.request_failed"))}
    </p> : null}
    {sourceId ? <>
      <p className="cardMeta">{t(route.status === "approved" && route.zoom_gain_confirmed
        ? "ext.cameras.panorama.route_zoom_gain_confirmed"
        : trial.mechanical_passed ? "ext.cameras.panorama.route_mechanical_pass"
        : "ext.cameras.panorama.route_zoom_person_unknown")}</p>
      {trial.stages.some(stage => stage.sector_bounds) ? <label className="cameraRouteCheck">
        <input type="checkbox" checked={crop} onChange={event => setCrop(event.target.checked)} />
        {t("ext.cameras.panorama.route_zoom_crop")}
      </label> : null}
    </> : null}
    <div className="cameraRouteImages">
      {trial.stages.map(stage => {
        const title = t(`ext.cameras.panorama.route_stage_${stage.stage}`);
        const zoom = sourceId && stage.zoom?.source_id === sourceId ? stage.zoom : null;
        const photo = zoom?.status === "captured" && zoom.image_url ? zoom.image_url : undefined;
        const telephoto = t("ext.cameras.panorama.route_zoom_photo", { stage: title });
        return <figure key={stage.stage}>
          <strong>{title}</strong>
          {sourceId ? <span className="cardMeta">{t("ext.cameras.panorama.route_wide_photo")}</span> : null}
          <RoutePhoto key={stage.image_url} url={stage.image_url} label={title} unavailable={missing} report={state.reportPhoto}
            bounds={sourceId && crop ? stage.sector_bounds : undefined} />
          {sourceId ? <>
            <span className="cardMeta">{t("ext.cameras.panorama.route_zoom_lens")}</span>
            <RoutePhoto key={photo} url={photo} label={telephoto} report={state.reportPhoto} unavailable={zoom?.reason
              ? t(`ext.cameras.panorama.error_${zoom.reason}`, {}, missing) : missing} />
          </> : null}
          <figcaption><p className="cardMeta">
            {t("ext.cameras.panorama.route_metrics", { seconds: format(stage.elapsed_seconds), pixels: format(stage.center_error_pixels), commands: stage.commands })}
          </p>
            {photo && zoom?.elapsed_seconds != null ? <p className="cardMeta">
              {t("ext.cameras.panorama.route_zoom_elapsed", { seconds: format(zoom.elapsed_seconds) })}
            </p> : null}
            {photo && zoom?.candidate_confirmed && zoom.candidate_image_url && zoom.candidate_seconds != null && zoom.usable_seconds != null
              ? <a href={resolveToposyncUrl(zoom.candidate_image_url)} target="_blank" rel="noopener noreferrer">
                {t("ext.cameras.panorama.route_zoom_early", {
                  observed: format(zoom.candidate_seconds), usable: format(zoom.usable_seconds),
                })}
              </a> : null}
          </figcaption>
        </figure>;
      })}
    </div>
    {sourceId && !state.ready && state.usable && state.completeZoomCycle(trial) ? (
      route.zoom_reference?.trial_id === trial.id
        ? <p className="cardMeta">{t("ext.cameras.panorama.route_zoom_reference_active")}</p>
        : <label className="cameraRouteCheck">
          <input type="checkbox" checked={state.referenceId === trial.id}
            onChange={event => state.reviewReference(event.target.checked ? trial.id : "")} />
          {t(route.zoom_reference ? "ext.cameras.panorama.route_zoom_replace_reference" : "ext.cameras.panorama.route_zoom_reference")}
        </label>
    ) : null}
  </>;
}

export function PanoramaRoutePanel({ state, i18n, onRecover }: Props & { onRecover: () => void }) {
  const { t } = i18n.useI18n();
  const { catalog, current, route, locked, point, problem, zoomSource, zoomSources } = state;
  const sourceLabel = (id: string) => zoomSources.find(item => item.id === id)?.name || id;
  const status = current?.status;
  const observedStage = state.running?.stages.at(-1)?.stage;
  return <section className="cameraRoutePanel" aria-label={t("ext.cameras.panorama.route_title")}>
    <div role="status" className="cameraRouteStatus">
      {problem ? t(`ext.cameras.panorama.error_${problem}`, {}, t("ext.cameras.panorama.request_failed"))
        : !catalog ? t("ext.cameras.panorama.loading")
        : state.moving && observedStage ? t(`ext.cameras.panorama.route_progress_${observedStage}`)
        : state.moving ? t("ext.cameras.panorama.route_running")
        : catalog.recovery_required ? t("ext.cameras.panorama.recovery_help")
        : status === "approved" || status === "stale" ? t(`ext.cameras.panorama.route_${status}`)
        : catalog.points.length < 2 ? t("ext.cameras.panorama.route_needs_points")
        : state.ready ? t("ext.cameras.panorama.route_review")
        : t("ext.cameras.panorama.route_help")}
    </div>
    {catalog?.recovery_required && !state.moving ? <button type="button" className="chipButton" onClick={onRecover}>
      {t("ext.cameras.panorama.open_recovery")}
    </button> : null}
    {catalog ? <>
      <div className="cameraRouteFields">
        <label className="field">
          <span className="label">{t("ext.cameras.panorama.route_choice")}</span>
          <select className="input" value={current?.id ?? ""} disabled={state.moving || state.approving}
            onChange={event => state.select(event.target.value)}>
            <option value="">{t("ext.cameras.panorama.route_new")}</option>
            {catalog.routes.map((item, index) => <option key={item.id} value={item.id}>
              {index + 1} · {point(item.home)?.name ?? item.home.id} → {point(item.sector)?.name ?? item.sector.id}
              {item.zoom_source_id ? ` · ${sourceLabel(item.zoom_source_id)}` : ""}
              {item.status === "stale" ? ` · ${t("ext.cameras.panorama.route_stale")}` : ""}
            </option>)}
          </select>
        </label>
        {(["home", "sector"] as const).map(side => <label key={side} className="field">
          <span className="label">{t(`ext.cameras.panorama.route_${side}`)}</span>
          <select className="input" value={route[side].id} disabled={locked || Boolean(current)}
            onChange={event => {
              const selected = catalog.points.find(item => item.id === event.target.value);
              if (selected) state.edit({ ...route, [side]: { id: selected.id, revision: selected.revision } });
            }}>
            <option value="" disabled>{t("ext.cameras.panorama.route_select")}</option>
            {catalog.points.map(item => <option key={item.id} value={item.id}
              disabled={route[side === "home" ? "sector" : "home"].id === item.id}>{item.name || item.id}</option>)}
          </select>
        </label>)}
      </div>
      {current?.zoom_source_id ? <p className="cardMeta">
        {t("ext.cameras.panorama.route_zoom_source")} · {sourceLabel(current.zoom_source_id)}
      </p> : null}
      {!current && (zoomSources.length > 0 || state.compareZoom) ? <>
        <label className="cameraRouteCheck">
          <input type="checkbox" checked={state.compareZoom} disabled={locked}
            onChange={event => {
              const initialSource = zoomSources.length === 1 ? zoomSources[0].id : "";
              state.edit({ ...route, zoom_source_id: event.target.checked ? initialSource : undefined });
            }} />
          {t("ext.cameras.panorama.route_compare_zoom")}
        </label>
        {state.compareZoom ? <label className="field">
          <span className="label">{t("ext.cameras.panorama.route_zoom_source")}</span>
          <select className="input" disabled={locked} value={zoomSource?.id ?? ""}
            onChange={event => state.edit({ ...route, zoom_source_id: event.target.value })}>
            <option value="" disabled>{t("ext.cameras.panorama.route_zoom_select")}</option>
            {zoomSources.map(item => <option key={item.id} value={item.id}>{item.name || item.id}</option>)}
          </select>
        </label> : null}
      </> : null}
      {route.zoom_source_id && !zoomSource ? <p role="status">{t("ext.cameras.panorama.error_zoom_source_unavailable")}</p> : null}
      <div className="cameraPanoramaActions">
        <span>{t("ext.cameras.panorama.route_vertices", { count: route.region.length })}</span>
        {!current ? <button className="chipButton" type="button" disabled={locked || !route.region.length}
          onClick={() => state.edit({ ...route, region: route.region.slice(0, -1) })}>{t("ext.cameras.panorama.undo")}</button> : null}
        {current ? <strong>{t("ext.cameras.panorama.route_progress", { count: current.consecutive_passes, total: current.required_passes })}</strong> : null}
      </div>
      {current ? <RouteImages key={`${current.id}:${current.trials.at(-1)?.id}`} state={state} route={current} i18n={i18n} /> : null}
      {status !== "approved" && status !== "stale" ? <label className="cameraRouteCheck">
        <input type="checkbox" checked={state.confirmed} disabled={!state.usable}
          onChange={event => state.confirm(event.target.checked)} />
        {t(state.ready ? "ext.cameras.panorama.route_coverage_check" : "ext.cameras.panorama.route_manual_check")}
      </label> : null}
      {state.ready && state.compareZoom ? state.completeSeries ? <label className="cameraRouteCheck">
        <input type="checkbox" checked={state.gainConfirmed} disabled={!state.usable}
          onChange={event => state.confirmGain(event.target.checked)} />
        {t("ext.cameras.panorama.route_zoom_gain_check")}
      </label> : <p role="status">{t("ext.cameras.panorama.error_zoom_review_required")}</p> : null}
    </> : null}
  </section>;
}

export function PanoramaRouteFooter({ state, i18n, onBack }: Props & { onBack: () => void }) {
  const { t } = i18n.useI18n();
  return <>
    <button type="button" className="chipButton" disabled={state.moving || state.approving} onClick={onBack}>
      {t("ext.cameras.panorama.view_active")}
    </button>
    <button type="button" className="chipButton" onClick={state.refresh}>
      {t("ext.cameras.panorama.reload")}
    </button>
    <button type="button" className="primaryButton" disabled={!state.canSubmit}
      onClick={() => void state.submit()}>
      {t(state.ready ? "ext.cameras.panorama.route_approve" : "ext.cameras.panorama.route_run")}
    </button>
    <button type="button" className="dangerButton" disabled={state.stopping || !state.stopKey}
      onClick={() => void state.stop()}>{t("ext.cameras.panorama.stop_camera")}</button>
  </>;
}
