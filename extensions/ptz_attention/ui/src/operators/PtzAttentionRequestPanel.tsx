import React, { useEffect, useMemo, useState } from "react";
import type { HostApi, PipelineOperatorPanel } from "@toposync/plugin-api";

import { fetchAttentionCatalog, fetchAttentionStatus, fetchAttentionProfiles, supportsEventFocus } from "../api";
import { PhysicalStatusNotice } from "../settings/PhysicalStatusNotice";
import type {
  AttentionCameraCatalogItem,
  AttentionCatalogResponse,
  AttentionRequestOperatorConfig,
  AttentionViewCatalogItem,
  AttentionSession,
  AttentionProfile,
} from "../types";

type PanelArgs = Parameters<PipelineOperatorPanel["render"]>[0];

const DEFAULT_CONFIG: AttentionRequestOperatorConfig = {
  preview_follow_views: false,
  profile_id: "",
  camera_id: "",
  source_id: "",
  composition_id: "",
  priority: 0,
  hold_after_close_seconds: null,
  hold_after_border_seconds: null,
  hold_after_interior_seconds: null,
  native_tracking_disabled_confirmed: false,
  event_type: "",
  event_type_field: "payload.event_type",
  event_id_field: "payload.event_id",
  world_envelope_field: "payload.world_envelope",
  world_anchor_field: "payload.world_anchor",
  bbox01_field: "payload.subject.bbox01",
  target_member_role: "",
  preferred_view_id_field: "payload.ptz_attention.preferred_view_id",
};

export function createPtzAttentionRequestOperatorPanel(api: HostApi): PipelineOperatorPanel {
  return {
    id: "com.toposync.ptz_attention.operator.request",
    operatorId: "ptz_attention.request",
    render: (args) => <PtzAttentionRequestPanel {...args} api={api} />,
  };
}

function PtzAttentionRequestPanel({
  api,
  i18n,
  config,
  showAdvanced,
  updateConfig,
}: PanelArgs & { api: HostApi }): React.ReactElement {
  const { t } = i18n.useI18n();
  const [profiles, setProfiles] = useState<AttentionProfile[]>([]);
  const [catalog, setCatalog] = useState<AttentionCatalogResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [preview, setPreview] = useState<AttentionSession | null>(null);
  const current = useMemo<AttentionRequestOperatorConfig>(
    () => ({ ...DEFAULT_CONFIG, ...config }) as AttentionRequestOperatorConfig,
    [config],
  );

  useEffect(() => {
    const controller = new AbortController();
    Promise.all([fetchAttentionCatalog(api, controller.signal), fetchAttentionProfiles(api, controller.signal)])
      .then(([payload, saved]) => {
        if (!controller.signal.aborted) {
          setCatalog(payload);
          setProfiles(saved.profiles);
          setError(null);
        }
      })
      .catch((reason) => {
        if (!controller.signal.aborted) setError(reason instanceof Error ? reason.message : String(reason));
      });
    return () => controller.abort();
  }, [api]);

  useEffect(() => {
    setPreview(null);
    if (!current.profile_id && (!current.preview_follow_views || !current.camera_id)) return;
    const controller = new AbortController();
    let refreshing = false;
    const refresh = () => {
      if (refreshing || controller.signal.aborted) return;
      refreshing = true;
      void Promise.all([fetchAttentionStatus(api, controller.signal),
        current.profile_id ? fetchAttentionProfiles(api, controller.signal) : Promise.resolve(null),
      ]).then(([status, saved]) => {
        if (controller.signal.aborted) return;
        if (saved) setProfiles(saved.profiles);
        setPreview(status.devices.find((device) => current.profile_id
          ? device.profile_id === current.profile_id
          : device.ptz_device_id === current.camera_id && device.follow_view_updates === true) ?? null);
      }).catch(() => { if (!controller.signal.aborted) setPreview(null); })
        .finally(() => { refreshing = false; });
    };
    refresh();
    const timer = window.setInterval(refresh, 2500);
    return () => { controller.abort(); window.clearInterval(timer); };
  }, [api, current.profile_id, current.camera_id, current.preview_follow_views]);

  const selectedProfile = profiles.find((profile) => profile.id === current.profile_id);
  const availableProfiles = profiles.filter(profile => profile.panorama_element_id ||
    (profile.optical_point && catalog?.services["cameras.panorama.check_optical_point"] === true
      && (!profile.event_focus || supportsEventFocus(catalog))));
  const selectedCamera = catalog?.cameras.find((camera) => camera.id === current.camera_id) ?? null;
  const sources = (selectedCamera?.sources ?? []).filter((source) => source.enabled && source.kind === "video" && source.has_ptz);
  const selectedSource = sources.find((source) => source.id === current.source_id) ?? null;
  const panoramaMappings = (selectedCamera?.panorama_mappings ?? []).filter(mapping => mapping.applies);
  const compositions = Array.from(new Map([
    ...(selectedCamera?.views ?? [])
      .filter(view => view.pose_bound && view.quality === "ready" && viewSupportsSource(view, selectedCamera, selectedSource?.id ?? "")
        && !panoramaMappings.some(mapping => mapping.composition_id === view.composition_id)),
    ...panoramaMappings.filter(mapping => mapping.source_id === current.source_id),
  ].map(item => [item.composition_id, item])).values());
  const selectedMappings = panoramaMappings.filter(mapping => mapping.composition_id === current.composition_id);
  const panoramaBlocked = selectedMappings.length > 0 && (selectedMappings.length !== 1
    || selectedMappings[0].source_id !== current.source_id || !selectedMappings[0].ready
    || !selectedMappings[0].attention_qualified);
  const hasMappedComposition = Boolean(current.composition_id && compositions.some(view => view.composition_id === current.composition_id));
  const servicesUnavailable = ["cameras.control.snapshot", "cameras.panorama.get_active"]
    .some(name => catalog?.services?.[name] !== true);
  const blocked = servicesUnavailable || !selectedCamera || !selectedSource || !hasMappedComposition || panoramaBlocked || (!current.preview_follow_views && !current.native_tracking_disabled_confirmed);

  return (
    <div className="pipelinesOperatorConfigCard ptzAttentionOperator">
      <div className="pipelinesStepHint">
        {current.preview_follow_views
          ? t("ext.ptz_attention.wizard.follow_preview_help")
          : t("ext.ptz_attention.operator.summary", {}, "Focuses one calibrated PTZ camera on a fixed mapped region. Higher priorities interrupt; equal priorities follow the selected profile policy.")}
      </div>
      <label className="pipelinesLabel"><span>{t("ext.ptz_attention.panorama.profile")}</span>
        <select className="pipelinesSelect" value={current.profile_id} onChange={event => updateConfig({ profile_id: event.target.value,
          ...(availableProfiles.find(profile => profile.id === event.target.value)?.optical_point ? { target_member_role: "" } : {}),
          camera_id: "", source_id: "", composition_id: "", preview_follow_views: false, preferred_view_id_field: "" })}>
          <option value="">-</option>
          {current.profile_id && !availableProfiles.some(profile => profile.id === current.profile_id) ?
            <option disabled value={current.profile_id}>{t("ext.ptz_attention.routes.unverified")}</option> : null}
          {availableProfiles.map(profile => <option key={profile.id} value={profile.id}>{profile.name}</option>)}
        </select>
      </label>
      <div className="pipelinesStepHint">{t("ext.ptz_attention.panorama.profile_help")}</div>
      {selectedProfile ? <div className="pipelinesStepHint" role="status">
        {t("ext.ptz_attention.operator.profile_mode", {
          mode: t(`ext.ptz_attention.profile.mode.${selectedProfile.mode}`),
        })}
        {selectedProfile.mode === "shadow"
          ? ` ${t("ext.ptz_attention.wizard.mode.shadow.desc")}` : ""}
        {selectedProfile.event_focus ? <div>{t("ext.ptz_attention.focus.title")} · {t("ext.ptz_attention.focus.limit", {
          seconds: selectedProfile.event_focus.min_redirect_seconds,
        })}</div> : null}
      </div> : null}
      {current.profile_id ? <PhysicalStatusNotice session={preview} t={t} /> : null}
      {!current.profile_id ? <details open={Boolean(current.camera_id)}><summary>{t("ext.ptz_attention.panorama.legacy_operator")}</summary>
      <label className="pipelinesCheckbox">
        <input type="checkbox" checked={Boolean(current.preview_follow_views)} onChange={(event) => updateConfig({ preview_follow_views: event.target.checked })} />
        <span>{t("ext.ptz_attention.wizard.follow_preview")}</span>
      </label>
      {current.preview_follow_views ? <div className="pipelinesStepHint" role="status">
        {preview ? `${t(`ext.ptz_attention.state.${preview.state.toLowerCase()}`, {}, preview.state)} · ${catalog?.cameras.flatMap((camera) => camera.views).find((view) => view.id === preview.active_view_id)?.label || t("ext.ptz_attention.operator.preview_waiting")}` : t("ext.ptz_attention.operator.preview_waiting")}
      </div> : null}
      <label className="pipelinesLabel">
        <span>{t("ext.ptz_attention.operator.camera", {}, "PTZ camera")}</span>
        <select
          className="pipelinesSelect"
          value={current.camera_id}
          onChange={(event) => updateConfig({ camera_id: event.target.value, source_id: "", composition_id: "" })}
        >
          <option value="">{t("ext.ptz_attention.operator.camera.placeholder", {}, "Select a PTZ camera")}</option>
          {(catalog?.cameras ?? []).filter((camera) => camera.enabled && Boolean(camera.actuator_id)).map((camera) => (
            <option key={camera.id} value={camera.id}>{camera.name || camera.id}</option>
          ))}
        </select>
      </label>
      <label className="pipelinesLabel">
        <span>{t("ext.ptz_attention.operator.source", {}, "PTZ control source")}</span>
        <select
          className="pipelinesSelect"
          value={current.source_id}
          disabled={!selectedCamera}
          onChange={(event) => updateConfig({ source_id: event.target.value, composition_id: "" })}
        >
          <option value="">{t("ext.ptz_attention.operator.source.placeholder", {}, "Select a compatible source")}</option>
          {sources.map((source) => <option key={source.id} value={source.id}>{source.name || source.id}</option>)}
        </select>
      </label>
      <label className="pipelinesLabel">
        <span>{t("ext.ptz_attention.operator.composition", {}, "Calibrated composition")}</span>
        <select
          className="pipelinesSelect"
          value={current.composition_id}
          disabled={!current.source_id}
          onChange={(event) => updateConfig({ composition_id: event.target.value })}
        >
          <option value="">{t("ext.ptz_attention.operator.composition.placeholder", {}, "Select a mapped composition")}</option>
          {compositions.map((view) => <option key={view.composition_id} value={view.composition_id}>{view.composition_name || view.composition_id}</option>)}
        </select>
      </label>
      <div className="pipelinesStepHint">
        {selectedMappings.length ? (!panoramaBlocked ? t("ext.ptz_attention.operator.panorama_home") : null) : current.preview_follow_views ? t("ext.ptz_attention.operator.preview_home") : t("ext.ptz_attention.operator.home")}
      </div>
      <div className="pipelinesFieldGrid">
        <label className="pipelinesLabel">
          <span>{t("ext.ptz_attention.operator.priority", {}, "Priority")}</span>
          <input className="pipelinesInput" type="number" value={current.priority} onChange={(event) => updateConfig({ priority: Number(event.target.value) || 0 })} />
        </label>

      </div>
      {!current.preview_follow_views ? <label className="pipelinesCheckbox">
        <input
          type="checkbox"
          checked={current.native_tracking_disabled_confirmed}
          onChange={(event) => updateConfig({ native_tracking_disabled_confirmed: event.target.checked })}
        />
        <span>{t("ext.ptz_attention.operator.native_tracking_ack", {}, "I confirm native auto-tracking, monitor point, and automatic return are disabled for this camera.")}</span>
      </label> : null}
      {blocked ? <div className="pipelinesInlineError">{servicesUnavailable ? t("ext.ptz_attention.operator.services_unavailable") : panoramaBlocked ? t("ext.ptz_attention.operator.panorama_pending") : current.preview_follow_views ? t("ext.ptz_attention.operator.preview_setup") : t("ext.ptz_attention.operator.blocked", {}, "PTZ movement remains blocked until the camera, calibrated composition, and confirmation are complete.")}</div> : null}
      </details> : null}
      <div className="ptzAttentionFields">
        {(["border", "interior", "close"] as const).map(cause => {
          const key = `hold_after_${cause}_seconds` as const;
          return <label className="pipelinesLabel" key={key}>
            <span>{t(`ext.ptz_attention.operator.hold_${cause}`)}</span>
            <input className="pipelinesInput" type="number" min="0" max="3600" step="1"
              value={current[key] ?? selectedProfile?.[`${cause}_grace_seconds`] ?? { border: 3, interior: 12, close: 8 }[cause]} onChange={event => updateConfig({ [key]: Math.min(3600, Math.max(0, Number(event.target.value) || 0)) })} />
          </label>;
        })}
      </div>
      <div className="pipelinesStepHint">{t("ext.ptz_attention.operator.hold_help")}</div>
      {selectedProfile && [current.hold_after_border_seconds, current.hold_after_interior_seconds, current.hold_after_close_seconds].some(value => value != null)
        ? <button type="button" className="chipButton" onClick={() => updateConfig({ hold_after_border_seconds: null, hold_after_interior_seconds: null, hold_after_close_seconds: null })}>
          {t("ext.ptz_attention.operator.hold_inherit")}</button> : null}
      {error ? <div className="pipelinesInlineError">{error}</div> : null}
      {showAdvanced ? (
        <>
          <div className="sectionDivider" />
          {!selectedProfile?.optical_point ? <>
            <PacketPathField label={t("ext.ptz_attention.operator.member_role")} value={current.target_member_role ?? ""} onChange={(target_member_role) => updateConfig({ target_member_role })} />
            <div className="pipelinesStepHint">{t("ext.ptz_attention.operator.member_role_help")}</div>
          </> : null}
          <PacketPathField label={t("ext.ptz_attention.operator.event_id_path", {}, "Event identifier path")} value={current.event_id_field} onChange={(event_id_field) => updateConfig({ event_id_field })} />
          <PacketPathField label={t("ext.ptz_attention.operator.event_type_path", {}, "Event type path")} value={current.event_type_field} onChange={(event_type_field) => updateConfig({ event_type_field })} />
          {!selectedProfile?.optical_point ? <>
            <PacketPathField label={t("ext.ptz_attention.operator.target.world_envelope", {}, "World envelope")} value={current.world_envelope_field} onChange={(world_envelope_field) => updateConfig({ world_envelope_field })} />
            <PacketPathField label={t("ext.ptz_attention.operator.target.world_anchor", {}, "World anchor")} value={current.world_anchor_field} onChange={(world_anchor_field) => updateConfig({ world_anchor_field })} />
          </> : null}
        </>
      ) : null}
    </div>
  );
}

function viewSupportsSource(
  view: AttentionViewCatalogItem,
  camera: AttentionCameraCatalogItem | null,
  sourceId: string,
): boolean {
  if (!sourceId) return true;
  const source = camera?.sources.find((item) => item.id === sourceId) ?? null;
  if (!source || !source.enabled || source.kind !== "video" || !source.has_ptz) return false;
  if (view.physical_view_id && view.physical_view_id !== source.view_id) return false;
  if (view.compatible_source_ids.length > 0 && !view.compatible_source_ids.includes(source.id)) return false;
  if (view.compatible_roles.length > 0 && !view.compatible_roles.includes(source.role)) return false;
  return true;
}

function PacketPathField({ label, value, onChange }: { label: string; value: string; onChange: (value: string) => void }): React.ReactElement {
  return <label className="pipelinesLabel"><span>{label}</span><input className="pipelinesInput" value={value} onChange={(event) => onChange(event.target.value)} spellCheck={false} /></label>;
}
