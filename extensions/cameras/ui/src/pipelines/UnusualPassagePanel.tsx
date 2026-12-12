import React, { useId, useState } from "react";
import { PassageGeometryReview, type GeometrySuggestion } from "./PassageGeometryReview";
import { requestJson } from "@toposync/plugin-api";
import { LoadStatus, PassageCategories, PlaceSelect, usePassageResource,
  type Barrier, type NamedPlace, type PanelProps, type Translate } from "./PassagePanelFields";

type Profile = {
  event_count: number; observed_hours: number; observed_seconds?: number; can_erase: boolean;
  geometry_suggestions: GeometrySuggestion[];
};

function coverageDuration(profile: Profile, locale: string) {
  const seconds = profile.observed_seconds ?? Math.round(profile.observed_hours * 3600);
  const [unit, duration] = seconds < 60 ? ["second", seconds] as const :
    seconds < 3600 ? ["minute", seconds / 60] as const : ["hour", seconds / 3600] as const;
  return new Intl.NumberFormat(locale, { style: "unit", unit, unitDisplay: "long", maximumFractionDigits: 1 }).format(duration);
}

function ProfileDetails({ camera, composition, t, locale }: {
  camera: string; composition: string; t: Translate; locale: string;
}) {
  const label = (key: string, params?: Record<string, unknown>) => t(`ext.cameras.passage.${key}`, params);
  const url = `/api/cameras/passage-profile?${new URLSearchParams({ camera_id: camera, composition_id: composition })}`;
  const profile = usePassageResource<Profile>(url);
  const barriers = usePassageResource<{ elements: Barrier[] }>(profile.data?.geometry_suggestions.length
    ? `/api/cameras/passage-barriers?composition_id=${encodeURIComponent(composition)}` : "");
  const [action, setAction] = useState<"idle" | "confirm" | "erasing" | "erased" | "failed">("idle");
  async function erase() {
    if (action !== "confirm" || !profile.data?.can_erase) return;
    setAction("erasing");
    try {
      await requestJson(url, { method: "DELETE" });
      profile.invalidate();
      setAction("erased");
    } catch {
      profile.refresh();
      setAction("failed");
    }
  }
  return <>
    <LoadStatus t={t} resource={profile} />
    {profile.data && <>
      <p>{label("counts", { events: profile.data.event_count, duration: coverageDuration(profile.data, locale) })}</p>
      {profile.data.geometry_suggestions.map(item => {
        const barrier = barriers.data?.elements.find(value => value.id === item.barrier_id);
        const opening = barrier?.openings?.find(value => value.id === item.opening_id);
        return <section key={JSON.stringify([item.scope_id, item.barrier_id, item.opening_id])}>
          <p className="pipelinesStepHint">{label("suggestion", { opening: opening?.name || item.opening_id, barrier: barrier?.name || item.barrier_id, days: item.days })}</p>
          {item.scope_id && <PassageGeometryReview camera={camera} composition={composition} item={item} t={t} locale={locale} />}
        </section>;
      })}
      {profile.data.can_erase && (action === "confirm" || action === "erasing" ? <>
        <p>{label("eraseQuestion")}</p>
        <button type="button" className="dangerButton" disabled={action === "erasing"} onClick={() => void erase()}>{label("confirm")}</button>
        <button type="button" className="chipButton" disabled={action === "erasing"} onClick={() => setAction("idle")}>{label("cancel")}</button>
      </> : <button type="button" className="dangerButton" onClick={() => setAction("confirm")}>{label("erase")}</button>)}
    </>}
    <div role="status">{action === "erased" ? label("erased") : action === "failed" ? label("eraseFailed") : null}</div>
  </>;
}

function ProfileBrowser({ cameraId, t, locale }: { cameraId?: string; t: Translate; locale: string }) {
  const [camera, setCamera] = useState(cameraId || "");
  const [composition, setComposition] = useState("");
  const cameras = usePassageResource<{ cameras: NamedPlace[] }>("/api/cameras/index");
  const compositions = usePassageResource<{ compositions: NamedPlace[] }>("/api/compositions");
  const label = (key: string) => t(`ext.cameras.passage.${key}`);
  return <div className="formGrid">
    <PlaceSelect value={camera} choices={cameras.data?.cameras} select={setCamera} label={label("camera")} placeholder={label("chooseCamera")} t={t} />
    <PlaceSelect value={composition} choices={compositions.data?.compositions} select={setComposition} label={label("composition")} placeholder={label("chooseComposition")} t={t} />
    <LoadStatus resource={cameras.status === "ready" ? compositions : cameras} t={t} />
    {camera && composition && cameras.status !== "denied" && compositions.status !== "denied" &&
      <ProfileDetails key={JSON.stringify([camera, composition])} camera={camera} composition={composition} t={t} locale={locale} />}
  </div>;
}

function ProfileDisclosure({ title, children }: { title: string; children: React.ReactNode }) {
  const [open, setOpen] = useState(false);
  return <details onToggle={event => {
    if (event.target === event.currentTarget) setOpen(event.currentTarget.open);
  }}><summary>{title}</summary>{open && children}</details>;
}

type ManagedLineStatus = {
  name?: string; camera_id?: string; composition_id?: string; state?: string; state_label?: string;
  reason?: string; blocking_reasons?: string[]; model_id?: string; eligible?: boolean; barrier_count?: number;
  diagnostics?: { observation?: { observed?: boolean; recent_passage?: boolean; covered_barrier_ids?: string[]; learning_state?: string } };
  last_result?: unknown; parameters?: { learning_enabled?: boolean }; automatic_enabled?: boolean;
  preview?: boolean;
};

function lineStatusText(status: ManagedLineStatus, label: (key: string) => string, reasons: string[]) {
  if (status.state === "blocked") return status.reason === "owner_review_required" ? label("reviewSource") : status.state_label;
  if (status.reason === "no_barriers" || status.barrier_count === 0) return label("noBarriers");
  if (status.state === "paused") return status.state_label;
  if (status.reason === "resource_capacity" || status.reason === "barrier_capacity") return label("waitingResources");
  if (status.reason === "source_preparation_changed") return label("reviewSource");

  const blockers = new Set<string>();
  for (const reason of reasons) {
    if (reason === "vision_model_artifact_missing" || reason === "vision_model_unresolved") {
      blockers.add(label("prepareDetector") + (status.model_id ? ` (${status.model_id})` : ""));
    }
    if (reason === "camera_ingest_disabled" || reason === "streaming_engine_disabled") blockers.add(label("enableIngest"));
    if (reason === "source_ingest_unavailable" || reason === "source_offline") blockers.add(label("checkCamera"));
  }
  if (blockers.size) return [...blockers].join(" · ");
  if (status.reason === "mapping_required" || status.eligible === false) return label("waitingMap");
  if (status.state === "unavailable" || status.state === "preparing") return status.state_label;

  const observation = status.diagnostics?.observation;
  const passage = Boolean(status.last_result || observation?.recent_passage);
  if (observation?.observed) return label(passage ? "observingLines" : "noCrossings");
  if (passage) return label("passageConfirmed");
  return label("waitingView");
}

export function AutomaticPassageProfile({ status, i18n }: { status: ManagedLineStatus; i18n: PanelProps["i18n"] }) {
  const { t, locale } = i18n.useI18n();
  const label = (key: string) => t(`ext.cameras.passage.${key}`);
  const { camera_id: camera, composition_id: composition } = status;
  const reasons = status.blocking_reasons?.length ? status.blocking_reasons : status.reason ? [status.reason] : [];
  const observation = status.diagnostics?.observation;
  return <>
    <p><strong>{status.name}</strong> · {lineStatusText(status, label, reasons)}
      {Boolean(status.barrier_count) && <> · {label("barrierCount")} {status.barrier_count}</>}
      {observation?.covered_barrier_ids && <> · {label("confirmedCoverage")} {observation.covered_barrier_ids.length}</>}
      {status.automatic_enabled && status.parameters?.learning_enabled !== false && observation?.learning_state === "learning"
        && <> · {label("learningHours")}</>}
    </p>
    {!status.preview && camera && composition && <ProfileDisclosure key={JSON.stringify([camera, composition])} title={label("profile")}>
      <ProfileDetails camera={camera} composition={composition} t={t} locale={locale} />
    </ProfileDisclosure>}
  </>;
}

export function UnusualPassagePanel({ config, updateConfig, i18n, cameraId }: PanelProps) {
  const { t, locale } = i18n.useI18n();
  const label = (key: string) => t(`ext.cameras.passage.${key}`);
  const retention = Number(config.retention_days ?? 56);
  const retentionHint = useId();
  const [typed, setTyped] = useState<string | null>(null);
  const invalid = typed !== null && (!/^\d+$/.test(typed) || Number(typed) < 1 || Number(typed) > 90);
  function commitRetention() {
    if (typed === null || invalid) return;
    const days = Number(typed);
    if (days !== retention) updateConfig({ retention_days: days });
    setTyped(null);
  }
  return <div className="pipelinesOperatorConfigCard">
    <label className="formChoice"><input type="checkbox" checked={config.learning_enabled !== false}
      onChange={event => updateConfig({ learning_enabled: event.target.checked })} />{label("learn")}</label>
    <label className="formChoice"><input type="checkbox" checked={config.behavioral_alerts_enabled === true}
      onChange={event => updateConfig({ behavioral_alerts_enabled: event.target.checked })} />{label("alerts")}</label>
    <label className="pipelinesLabel"><span>{label("retention")}</span>
      <input className="pipelinesInput" type="number" min={1} max={90} step={1} value={typed ?? String(retention)}
        aria-invalid={invalid || undefined} aria-describedby={invalid ? retentionHint : undefined}
        onChange={event => setTyped(event.target.value)} onBlur={commitRetention}
        onKeyDown={event => {
          if (event.key === "Enter") {
            event.preventDefault(); event.currentTarget.blur();
          } else if (event.key === "Escape" && typed !== null) {
            event.stopPropagation(); setTyped(null);
          }
        }} />
    </label>
    <div className="pipelinesStepHint" id={retentionHint} role="status" style={{ visibility: invalid ? "visible" : "hidden" }}>
      {t("ext.cameras.passage.retentionBounds", { duration: new Intl.NumberFormat(locale, { style: "unit", unit: "day", unitDisplay: "long" }).format(retention) })}
    </div>
    <PassageCategories config={config} update={updateConfig} t={t} maximum={64} inherit />
    <p className="pipelinesStepHint">{label("incoming")}</p>
    <details><summary>{label("reasons")}</summary>
      <p>{label("reasonHelp")}</p>
      <dl style={{ overflowWrap: "anywhere" }}>
        <dt>{label("notify")}</dt><dd><code>payload.unusual_passage.should_notify == True</code></dd>
        <dt>{label("location")}</dt><dd><code>payload.unusual_passage.unusual_location == True</code></dd>
        <dt>{label("time")}</dt><dd><code>payload.unusual_passage.unusual_time == True</code></dd>
        <dt>{label("combination")}</dt><dd><code>payload.unusual_passage.unusual_location_at_time == True</code></dd>
      </dl>
    </details>
    <ProfileDisclosure title={label("profile")}>
      <ProfileBrowser cameraId={cameraId} t={t} locale={locale} />
    </ProfileDisclosure>
  </div>;
}
