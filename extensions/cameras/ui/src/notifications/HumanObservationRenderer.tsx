import React, { useEffect, useMemo, useState } from "react";
import type { HostI18n, Notification, NotificationRenderer, ToposyncHost } from "@toposync/plugin-api";
import { createHumanObservationReader, HUMAN_OBSERVATION_TYPE, permitsGestureText, readHumanGestureHistory } from "./humanObservation";
import type { HumanAnchor } from "./humanObservation";
import { createHumanObservation2D, createHumanObservation3D } from "./humanObservationOverlays";
import { HumanObservationPreview } from "./HumanObservationPreview";

function AnchorDetails({ anchor, label, i18n }: { anchor: HumanAnchor; label: string; i18n: HostI18n }) {
  const { t, locale } = i18n.useI18n();
  const contactLabel = anchor.contact === "candidate" && anchor.supportConsistency
    ? `candidate_${anchor.supportConsistency}` : anchor.contact;
  return <section className="card">
    <div className="cardBody">
      <strong>{label}</strong>
      <p>{t(`ext.cameras.human.${anchor.provenance}`, {}, anchor.provenance)}</p>
      {anchor.position ? <p>{t("ext.cameras.human.position")}: {anchor.position.map((value) => value.toFixed(3)).join(", ")}</p> : null}
      {anchor.radius !== undefined ? <p className="cardMeta">{t("ext.cameras.human.foot_radius", {
        radius: anchor.radius.toLocaleString(locale, { maximumSignificantDigits: 2 }),
      })}</p> : null}
      {anchor.imageEvidenceAgeSeconds !== undefined ? <p className="cardMeta">{t("ext.cameras.human.foot_evidence_age", {
        age: anchor.imageEvidenceAgeSeconds.toLocaleString(locale, { maximumSignificantDigits: 2 }),
      })}</p> : null}
      {contactLabel ? <p className="cardMeta">{t(`ext.cameras.human.contact_${contactLabel}`, {}, t("ext.cameras.human.contact_unknown"))}</p> : null}
      {anchor.reason ? <p className="cardMeta">{t(`ext.cameras.human.anchor_reason_${anchor.reason}`, {}, anchor.reason)}</p> : null}
    </div>
  </section>;
}

type ObservationProps = {
  notification: Notification; i18n: HostI18n; session?: ReturnType<typeof createHumanObservationReader>;
};

function useObservation(notification: Notification, session?: ReturnType<typeof createHumanObservationReader>) {
  const read = useMemo(() => session ?? createHumanObservationReader(), [notification.id, session]);
  const [, refresh] = useState(0);
  const model = read(notification, Date.now());
  useEffect(() => {
    if (model.state !== "current" || model.nextChangeAt === null) return;
    const deadline = model.nextChangeAt;
    const timer = setTimeout(() => {
      read(notification, Math.max(Date.now(), deadline));
      refresh((value) => value + 1);
    }, Math.max(0, deadline - Date.now()));
    return () => clearTimeout(timer);
  }, [notification, model.nextChangeAt, model.state, read]);
  return model;
}

function episodeTime(seconds: number, clock: string, locale: string) {
  if (clock === "video_position") {
    const whole = Math.floor(seconds);
    return Math.floor(whole / 60) + ":" + String(whole % 60).padStart(2, "0") + "." + String(Math.floor(seconds * 1000) % 1000).padStart(3, "0");
  }
  return new Intl.DateTimeFormat(locale, {
    year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit", timeZoneName: "short",
  }).format(seconds * 1000);
}

export function HumanObservationDetails({ notification, i18n, session }: ObservationProps) {
  const { t, locale } = i18n.useI18n();
  const model = useObservation(notification, session);
  const history = readHumanGestureHistory(notification);
  const pointing = model.pointing;
  const ray = pointing.ray;
  // Older observations used no_supported_target even when they retained one possible entity.
  const pointingReason = pointing.status === "none" && pointing.reason === "no_supported_target"
    && pointing.candidates.length === 1 && pointing.candidates[0].distance === null
    ? "candidate_without_central_hit" : pointing.reason;
  return <section className="card" style={{ minWidth: 0, overflowWrap: "anywhere" }}>
    <div className="cardBody">
      <h3>{t("ext.cameras.human.title")}</h3>
      <p role="status">{t(`ext.cameras.human.${model.state}`)}</p>
      <p>{t("ext.cameras.human.safety")}</p>
      <h4>{t("ext.cameras.human.pose_2d")}</h4>
      <HumanObservationPreview notification={notification} model={model} i18n={i18n} />
      {model.pose2D.length ? <details>
        <summary>{t("ext.cameras.human.landmarks")}: {model.pose2D.length}</summary>
        <ul>{model.pose2D.map((landmark, index) => <li key={`${landmark.name}-${index}`}>
          {landmark.name}: {landmark.position.map((value) => value.toFixed(3)).join(", ")}
        </li>)}</ul>
      </details> : <p>{t("ext.cameras.human.unavailable")}</p>}
      <h4>{t("ext.cameras.human.gestures")}</h4>
      {model.actor && <p>{t("ext.cameras.human.actor")} · {model.actor}</p>}
      {history.length > 0 && <section><strong>{t("ext.cameras.human.episodes")}</strong>
        <ul>{history.map(item => <li key={item.id}>{item.actor} · {t("ext.cameras.human.gesture_name_" + item.name)}
          {" · "}{t("ext.cameras.human.gesture_side_" + item.side)}
          {item.clock && <> · {t("ext.cameras.human.time_" + item.clock)} {item.recording && <>{item.recording} · </>}{episodeTime(item.started, item.clock, locale)}
            {item.ended !== null && <> – {episodeTime(item.ended, item.clock, locale)}</>}</>} · {item.ended === null
            ? t("ext.cameras.human.end_unknown")
            : t("ext.cameras.human.episode_duration", { seconds: (item.ended - item.started).toLocaleString(locale, { maximumFractionDigits: 2 }) })}</li>)}</ul>
      </section>}
      <p>{t(`ext.cameras.human.gesture_status_${model.gestureEvidence.status}`)}</p>
      {Object.values(model.gestureEvidence.side_evidence ?? {}).some(side => side.palmSamplingGap) &&
        <p>{t("ext.cameras.human.palm_sampling_gap")}</p>}
      {model.gestures.length ? <ul>{model.gestures.map((gesture, index) => <li key={`${gesture.name}-${gesture.side}-${index}`}>
        {["hand_raised", "both_hands_raised", "wave", "pointing_candidate"].includes(gesture.name)
          ? t(`ext.cameras.human.gesture_name_${gesture.name}`, {}, gesture.name) : gesture.name}
        {" · "}{["left", "right", "both"].includes(gesture.side)
          ? t(`ext.cameras.human.gesture_side_${gesture.side}`, {}, gesture.side) : gesture.side}
        {gesture.candidate ? ` · ${t("ext.cameras.human.candidate")}` : ""}
      </li>)}</ul> : null}
      <details>
        <summary>{t("ext.cameras.human.spatial_details")}</summary>
        {model.supportPixelsMissing ? <p>{t("ext.cameras.human.support_pixels_missing")}</p> : null}
        <AnchorDetails anchor={model.body} label={t("ext.cameras.human.body")} i18n={i18n} />
        <AnchorDetails anchor={model.left} label={t("ext.cameras.human.left")} i18n={i18n} />
        <AnchorDetails anchor={model.right} label={t("ext.cameras.human.right")} i18n={i18n} />
        <p className="cardMeta">{t("ext.cameras.human.foot_provenance_legend")}</p>
        <p className="cardMeta">{t("ext.cameras.human.uncertainty")}</p>
        <h4>{t("ext.cameras.human.pointing")}</h4>
        <p>{["none", "ambiguous", "candidate", "pending"].includes(pointing.status) || ["map_geometry_incomplete", "pointing_arm_alongside_body", "pointing_gesture_required"].includes(pointingReason) || pointingReason.startsWith("head_index_")
          ? t(`ext.cameras.human.pointing_reason_${pointingReason}`, {}, pointingReason)
          : pointingReason && pointingReason === model.body.reason
            ? t(`ext.cameras.human.anchor_reason_${pointingReason}`, {}, pointingReason)
            : <><code>{pointing.status}</code> · <code>{pointing.reason}</code></>}</p>
        {model.pointing.selected ? <p>{t("ext.cameras.human.selected")}: {model.pointing.selected}</p> : null}
        {model.pointing.candidates.length ? <>
          <p>{t("ext.cameras.human.candidates")}</p>
          <ul>{model.pointing.candidates.map((candidate, index) => <li key={`${candidate.id}-${index}`}>
            {candidate.id} · <code>{candidate.occlusion}</code>{candidate.distance !== null ? ` · ${candidate.distance.toFixed(3)} m` : ""}
          </li>)}</ul>
        </> : null}
        {ray ? <>
          <dl>
            {ray.method && <><dt>{t("ext.cameras.human.ray_method")}</dt><dd>{t(`ext.cameras.human.ray_${ray.method}`)}</dd></>}
            <dt>{t("ext.cameras.human.ray_origin")}</dt><dd>{ray.origin.map((value) => value.toFixed(3)).join(", ")}</dd>
            <dt>{t("ext.cameras.human.ray_direction")}</dt><dd>{ray.direction.map((value) => value.toFixed(3)).join(", ")}</dd>
          </dl>
          {ray.length === null ? <p>{t("ext.cameras.human.no_ray_extent")}</p> : null}
        </> : <p>{t("ext.cameras.human.no_ray")}</p>}
        {model.mapRevision ? <p className="cardMeta">{t("ext.cameras.human.map_revision")}: <code>{model.mapRevision}</code></p> : null}
        <p className="cardMeta">{t("ext.cameras.human.map_revision_limit")}</p>
        <p className="cardMeta">{t("ext.cameras.human.partial_2d")}</p>
      </details>
      <details>
        <summary>{t("ext.cameras.human.capture_details")}</summary>
        <p className="cardMeta"><code>{model.reason}</code></p>
        <dl>
          <dt>{t("ext.cameras.human.actor")}</dt><dd>{model.actor ?? "—"}</dd>
          <dt>{t("ext.cameras.human.camera")}</dt><dd>{model.camera ?? "—"}</dd>
          <dt>{t("ext.cameras.human.timestamp")}</dt><dd>{model.timestamp ?? "—"}</dd>
        </dl>
        <p className="cardMeta">{t("ext.cameras.human.clock")}</p>
        {model.gestureEvidence.reason ? <p className="cardMeta"><code>{model.gestureEvidence.reason}</code></p> : null}
        {model.gestureEvidence.side_evidence ? <>
          <ul>{(["left", "right"] as const).map((side) => {
            const evidence = model.gestureEvidence.side_evidence![side];
            return <li key={side}>
              {t(`ext.cameras.human.gesture_side_${side}`)}: {t(`ext.cameras.human.gesture_evidence_${evidence.status}`)}
              {evidence.reason ? <> · <code>{evidence.reason}</code></> : null}
            </li>;
          })}</ul>
          <p className="cardMeta">{t("ext.cameras.human.gesture_evidence_help")}</p>
        </> : null}
      </details>
    </div>
  </section>;
}

function HumanObservationSummary({ notification, i18n, session }: ObservationProps) {
  const { t } = i18n.useI18n();
  const model = useObservation(notification, session);
  const history = readHumanGestureHistory(notification);
  const names = ["wave", "both_hands_raised", "hand_raised", "pointing_candidate"];
  const labels = (items: { name: string; side: string }[]) => items
    .sort((a, b) => names.indexOf(a.name) - names.indexOf(b.name) || a.side.localeCompare(b.side))
    .map(item => t("ext.cameras.human.gesture_name_" + item.name) + " · " + t("ext.cameras.human.gesture_side_" + item.side)).join(", ");
  if (model.state === "current" && model.actor && model.camera && model.scopeKey) {
    if (permitsGestureText(notification, model.actor, model.camera)) {
      const active = model.gestures.filter(item => !item.candidate && names.includes(item.name) && ["left", "right", "both"].includes(item.side));
      if (active.length) return <span>{t("ext.cameras.human.actor")} {model.actor} · {t("ext.cameras.human.now")} · {labels(active)}</span>;
    }
  }
  if (history.length) {
    const comparable = history[0].clock && history.every(item =>
      item.clock === history[0].clock && item.recording === history[0].recording);
    const ranks = history.map(item => comparable ? item.started : item.order);
    const latest = ranks.every((rank): rank is number => rank !== null) ? Math.max(...ranks) : null;
    const items = latest === null ? history : history.filter((_, index) => ranks[index] === latest);
    return <span>{t("ext.cameras.human.actor")} {items[0].actor} · {t(items.length === 1 ? "ext.cameras.human.last" : "ext.cameras.human.confirmed")} · {labels(items)}</span>;
  }
  return <span>{t("ext.cameras.human.title")}</span>;
}

/** Registration and opt-in payload selection belong to the extension integration. */
export function createHumanObservationRenderer(host: ToposyncHost): NotificationRenderer {
  // Hosts may recreate an overlay on every notification update. Keep the capture
  // deadline/close guard across those recreations, and across 2D/3D switches.
  const sessions = new Map<string, ReturnType<typeof createHumanObservationReader>>();
  const session = (id: string) => {
    let value = sessions.get(id);
    if (!value) {
      value = createHumanObservationReader();
      sessions.set(id, value);
      if (sessions.size > 128) sessions.delete(sessions.keys().next().value!);
    }
    return value;
  };
  return {
    id: HUMAN_OBSERVATION_TYPE,
    type: HUMAN_OBSERVATION_TYPE,
    render: notification => <HumanObservationSummary key={notification.id} notification={notification} i18n={host.i18n} session={session(notification.id)} />,
    renderDetails: (notification) => <HumanObservationDetails key={notification.id} notification={notification} i18n={host.i18n} session={session(notification.id)} />,
    create2DOverlay: (ctx, notification) => createHumanObservation2D(ctx, notification, session(notification.id)),
    create3DOverlay: (ctx, notification) => createHumanObservation3D(ctx, notification, session(notification.id)),
  };
}
