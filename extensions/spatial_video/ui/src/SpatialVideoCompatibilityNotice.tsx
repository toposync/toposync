import React from "react";
import type { HostI18n } from "@toposync/plugin-api";
import type { PanoramaProjectionIssue } from "./panoramaGroundLayer";

type Props = {
  loading: boolean;
  error: string | null;
  issues: PanoramaProjectionIssue[];
  unavailable?: { id: string; name?: string }[];
  hasCompatibleProjection: boolean;
  focused: boolean;
  hasLocation: boolean;
  onClearNotification?: () => void;
  i18n: HostI18n;
  onConfigure?: (elementId?: string, initialAction?: string) => void;
};

export function SpatialVideoCompatibilityNotice({
  loading, error, issues: panorama, unavailable = [], hasCompatibleProjection,
  focused, hasLocation, onClearNotification, i18n, onConfigure,
}: Props): React.ReactElement | null {
  const { t } = i18n.useI18n();
  const issues = [
    ...panorama.map(issue => ({ ...issue, action: "panorama-mapping" })),
    ...unavailable.map(element => ({ elementId: element.id, name: element.name || element.id,
      message: t("ext.spatial_video.incompatible_source"), action: undefined })),
  ];
  // A position alone is useful even when its camera has no compatible projection.
  const partial = hasCompatibleProjection || hasLocation;
  if (!loading && !error && !issues.length && partial) return null;
  const affected = issues.length > 0 && <ul>
    {issues.map(issue => <li key={issue.elementId}><strong>{issue.name}</strong><p>{issue.message}</p>
      {onConfigure && <button type="button" className="chipButton" onClick={() => onConfigure(issue.elementId, issue.action)}>{t("ext.spatial_video.review_mapping")}</button>}
    </li>)}
  </ul>;
  const streamError = error && <details><summary>{t("ext.spatial_video.stream_error")}</summary><p>{error}</p></details>;

  // Keep the selected route clear on small screens. Diagnostics expand below the framing controls.
  if (focused && partial && !loading) {
    const title = t(hasCompatibleProjection ? "ext.spatial_video.notice_partial" : "ext.spatial_video.notice_failed");
    return <details className="spatialProjectionNotice" data-viewport-control=""
      style={{ inset: "12px auto 68px 12px", width: "min(440px, calc(100% - 24px))", padding: 0, display: "block" }}
      onPointerDown={event => event.stopPropagation()} onWheel={event => event.stopPropagation()}>
      <summary className="chipButton" title={title} aria-label={title}
        style={{ position: "absolute", left: 0, top: 0, display: "flex", alignItems: "center", gap: 6,
          minHeight: 44, minWidth: 44, pointerEvents: "auto", cursor: "pointer", listStyle: "none" }}>
        <i className="fa-solid fa-triangle-exclamation" aria-hidden="true" />
        {issues.length || null}
        <i className="fa-solid fa-chevron-down" aria-hidden="true" />
      </summary>
      <div className="spatialProjectionNoticeBody" style={{ position: "absolute", top: 52, left: 0, maxHeight: "calc(100% - 52px)" }}>
        <strong>{title}</strong>
        {affected}
        {streamError}
      </div>
    </details>;
  }

  const unlocated = focused && !partial && !loading;
  const state = loading ? "loading" : partial ? "partial" : unlocated ? "unlocated" : error || issues.length ? "failed" : "empty";
  const help = partial ? "partial" : unlocated ? "unlocated" : "empty";
  return <div role={loading || unlocated ? "status" : "alert"} className={`spatialProjectionNotice${partial ? " isPartial" : ""}`}>
    <div className="spatialProjectionNoticeBody" data-viewport-control="" onPointerDown={event => event.stopPropagation()} onWheel={event => event.stopPropagation()}>
      <strong><i className={`fa-solid fa-${loading ? "spinner" : "circle-info"}`} aria-hidden="true" /> {t(`ext.spatial_video.notice_${state}`)}</strong>
      {!loading && <p>{t(`ext.spatial_video.notice_${help}_help`)}</p>}
      {unlocated && onClearNotification && <button type="button" className="chipButton" onClick={onClearNotification}>
        {t("core.ui.notifications.backToPeriod")}
      </button>}
      {affected && <details open={!partial && !focused}>
        <summary>{t("ext.spatial_video.affected", { count: issues.length })}</summary>
        {affected}
      </details>}
      {streamError}
      {!loading && !partial && !focused && !issues.length && onConfigure && <button type="button" className="chipButton" onClick={() => onConfigure()}>{t("ext.spatial_video.configure")}</button>}
    </div>
  </div>;
}
