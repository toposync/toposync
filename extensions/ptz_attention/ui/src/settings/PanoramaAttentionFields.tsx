import React, { useEffect, useState } from "react";
import type { HostApi } from "@toposync/plugin-api";
import { AttentionApiError, fetchAttentionRoutes, fetchOpticalPoints, type AttentionRouteOption } from "../api";
import type { AttentionCameraCatalogItem, AttentionProfile, AttentionRouteBinding, OpticalPointBinding } from "../types";

type ChoiceCatalog<T> = {
  state: "ready" | "empty" | "running" | "recovery";
  options: T[];
};

function useChoices<T>(
  api: HostApi, cameraId: string, referenceId: string | undefined, context: string,
  load: (api: HostApi, cameraId: string, referenceId: string, signal: AbortSignal) => Promise<ChoiceCatalog<T>>,
) {
  type Choices = {
    state: ChoiceCatalog<T>["state"] | "loading" | "unavailable" | "denied" | "hidden";
    options: T[];
  };
  const [attempt, setAttempt] = useState(0);
  const scope = JSON.stringify([cameraId, referenceId, context, attempt]);
  const [result, setResult] = useState<(Choices & { scope: string }) | null>(null);
  useEffect(() => {
    setResult(null);
    if (!referenceId) return;
    const controller = new AbortController();
    load(api, cameraId, referenceId, controller.signal).then(
      catalog => {
        if (!controller.signal.aborted) setResult({ scope, ...catalog });
      },
      error => {
        if (controller.signal.aborted) return;
        const denied = error instanceof AttentionApiError && [401, 403].includes(error.status);
        setResult({ scope, state: denied ? "denied" : "unavailable", options: [] });
      },
    );
    return () => controller.abort();
  }, [api, cameraId, referenceId, scope, load]);
  const choices: Choices = referenceId && result?.scope === scope
    ? result : { options: [], state: referenceId ? "loading" : "hidden" };
  return { ...choices, refresh: () => setAttempt(value => value + 1) };
}

export function useRouteChoices(
  api: HostApi, profile: AttentionProfile, camera: AttentionCameraCatalogItem | null, enabled: boolean,
) {
  const mapping = camera?.panorama_mappings?.find(item =>
    item.composition_id === profile.composition_id && item.element_id === profile.panorama_element_id &&
    item.source_id === profile.source_id && item.ready && item.applies);
  const jobId = enabled && !profile.operator_managed ? mapping?.job_id : undefined;
  return useChoices(api, profile.camera_id, jobId, JSON.stringify([profile.source_id, profile.composition_id,
    profile.panorama_element_id, mapping?.revision]), fetchAttentionRoutes);
}

function opticalKey(binding: OpticalPointBinding) {
  return JSON.stringify([binding.binding_id, binding.revision, binding.zoom_source_id]);
}

export function useOpticalChoices(
  api: HostApi, profile: AttentionProfile, camera: AttentionCameraCatalogItem | null, enabled: boolean,
) {
  const sourceId = enabled && camera?.enabled && !profile.operator_managed &&
    camera.sources.some(item => item.enabled && item.kind === "video" && item.has_ptz && item.id === profile.source_id)
    ? profile.source_id : undefined;
  const choices = useChoices(api, profile.camera_id, sourceId, "", fetchOpticalPoints);
  const options = choices.options.filter(option => camera?.sources.some(item =>
    item.enabled && item.kind === "video" && item.id === option.binding.zoom_source_id));
  const value = profile.optical_point ? opticalKey(profile.optical_point) : "";
  const selected = options.find(option => opticalKey(option.binding) === value);
  return { ...choices, state: choices.state === "ready" && !options.length ? "empty" : choices.state,
    options, value, selected };
}

function routeKey(binding: AttentionRouteBinding): string {
  return JSON.stringify([binding.job_id, binding.route_id, binding.route_revision]);
}

function mappingKey(compositionId: string, elementId?: string): string {
  return elementId ? JSON.stringify([compositionId, elementId]) : "";
}

export function routeOption(choices: { options: AttentionRouteOption[] }, route?: AttentionRouteBinding | null) {
  return route && choices.options.find(option => routeKey(option.binding) === routeKey(route));
}

type Props = {
  t: (key: string) => string;
  cameras: AttentionCameraCatalogItem[];
  profile: AttentionProfile;
  occupied: ReadonlySet<string>;
  onChange: (profile: AttentionProfile) => void;
  sharedObserver: boolean;
  globalConfigure: boolean;
  routes: ReturnType<typeof useRouteChoices>;
  optical: ReturnType<typeof useOpticalChoices> | null;
  opticalAvailable: boolean;
  onOpticalChange: (enabled: boolean) => void;
};

export function PanoramaAttentionFields({ t, cameras, profile, occupied, onChange, sharedObserver, globalConfigure,
  routes, optical, opticalAvailable, onOpticalChange }: Props): React.ReactElement {
  const [region, setRegion] = useState((profile.attention_region ?? []).map(point => `${point.x} ${point.z}`).join("\n"));
  const camera = cameras.find(item => item.id === profile.camera_id);
  const mappings = (camera?.panorama_mappings ?? []).filter(item => item.source_id === profile.source_id);
  useEffect(() => {
    setRegion((profile.attention_region ?? []).map(point => `${point.x} ${point.z}`).join("\n"));
  }, [profile.id]);
  const clearContext = { panorama_element_id: "", composition_id: "", home_target: null, attention_region: [],
    optical_point: undefined, event_focus: undefined, same_head_observer_acknowledged: false };
  function setOptical(enabled: boolean) {
    setRegion("");
    onOpticalChange(enabled);
    onChange({
      ...profile, ...clearContext, ...reviewMode(profile),
      home_view_id: "", eligible_view_ids: [], follow_view_updates: false, equal_priority_policy: "keep_current",
      minimum_target_confidence: 0,
      event_policies: profile.event_policies.map(policy => ({ ...policy, preferred_view_id: "", route: null })),
    });
  }
  const bound = profile.event_policies.some(policy => policy.route);
  function bind(eventType: string, key: string) {
    const route = routes.options.find(option => routeKey(option.binding) === key)?.binding ?? null;
    if (key && !route) return;
    onChange({
      ...profile,
      mode: profile.mode === "paused" ? "paused" : "shadow",
      ...(route ? { follow_view_updates: false, equal_priority_policy: "keep_current" } : {}),
      event_policies: profile.event_policies.map(policy =>
        policy.event_type === eventType ? { ...policy, route } : policy),
    });
  }
  return <section>
    <h3 className="ptzAttentionCardTitle">{t("ext.ptz_attention.panorama.title")}</h3>
    {(opticalAvailable || optical) && !profile.operator_managed ? (
      <label className="ptzAttentionField">
        <span>{t("ext.ptz_attention.optical.strategy")}</span>
        <select className="input" value={optical ? "optical" : "mapped"}
          onChange={event => setOptical(event.target.value === "optical")}>
          <option value="mapped">{t("ext.ptz_attention.optical.mapped")}</option>
          <option value="optical" disabled={!opticalAvailable}>{t("ext.ptz_attention.optical.title")}</option>
        </select>
      </label>
    ) : null}
    <p className="ptzAttentionMuted">{t(optical ? "ext.ptz_attention.optical.help" : "ext.ptz_attention.panorama.help")}</p>
    <div className="ptzAttentionFields">
      <label className="ptzAttentionField"><span>{t("ext.ptz_attention.operator.camera")}</span>
        <select className="input" value={profile.camera_id} onChange={event => {
          onChange({ ...profile, ...clearContext, camera_id: event.target.value, ptz_device_id: event.target.value, source_id: "" });
          setRegion("");
        }}>
          <option value="">-</option>
          {cameras.filter(item => globalConfigure || item.permissions.configure).map(item => <option key={item.id} value={item.id} disabled={!item.enabled || !item.actuator_id || occupied.has(item.id)}>{item.name || item.id}</option>)}
        </select>
      </label>
      <label className="ptzAttentionField"><span>{t(optical ? "ext.ptz_attention.optical.wide" : "ext.ptz_attention.operator.source")}</span>
        <select className="input" value={profile.source_id} onChange={event => {
          onChange({ ...profile, ...clearContext, source_id: event.target.value }); setRegion("");
        }}>
          <option value="">-</option>
          {(camera?.sources ?? []).filter(item => item.enabled && item.kind === "video" && item.has_ptz).map(item => <option key={item.id} value={item.id}>{item.name || item.id}</option>)}
        </select>
      </label>
    </div>
    {optical ? <OpticalPointFields t={t} profile={profile} camera={camera} choices={optical}
      available={opticalAvailable} onChange={onChange} /> : <>
    <div className="ptzAttentionFields">
      <label className="ptzAttentionField"><span>{t("ext.ptz_attention.panorama.mapping")}</span>
        <select className="input" value={mappingKey(profile.composition_id, profile.panorama_element_id)} onChange={event => {
          const mapping = mappings.find(item => mappingKey(item.composition_id, item.element_id) === event.target.value);
          onChange({ ...profile, ...clearContext, panorama_element_id: mapping?.element_id || "", composition_id: mapping?.composition_id || "" }); setRegion("");
        }}>
          <option value="">-</option>
          {mappings.map(item => {
            const key = mappingKey(item.composition_id, item.element_id);
            return <option key={key} value={key} disabled={!item.ready}>{item.composition_name} · {item.element_name || camera?.name}{item.ready ? "" : ` · ${t("ext.ptz_attention.panorama.review")}`}</option>;
          })}
        </select>
      </label>
      {(["x", "z"] as const).map(axis => <label className="ptzAttentionField" key={axis}>
        <span>{t("ext.ptz_attention.panorama.home")} {axis.toUpperCase()}</span>
        <input className="input" type="number" step="any" value={profile.home_target?.[axis] ?? ""} onChange={event => onChange({ ...profile, home_target: event.target.value === "" ? null : { x: profile.home_target?.x ?? 0, z: profile.home_target?.z ?? 0, [axis]: Number(event.target.value) } })} />
      </label>)}
    </div>
    <label className="ptzAttentionField"><span>{t("ext.ptz_attention.panorama.region")}</span>
      <textarea className="input" rows={5} value={region} placeholder={"0 0\n10 0\n10 10\n0 10"} onChange={event => {
        setRegion(event.target.value);
        const points = event.target.value.trim().split(/\n/).map(line => line.trim().split(/[;\s]+/).map(Number));
        const valid = points.every(point => point.length === 2 && point.every(Number.isFinite));
        onChange({ ...profile, attention_region: valid ? points.map(([x, z]) => ({ x, z })) : [] });
      }} />
      <span className="ptzAttentionMuted">{t("ext.ptz_attention.panorama.region_help")}</span>
    </label>
    {routes.state !== "hidden" || bound ? <fieldset className="ptzAttentionModeFieldset">
      <legend>{t("ext.ptz_attention.routes.title")}</legend>
      <div className="ptzAttentionInlineActions">
        <span className="ptzAttentionMuted" role="status">{t(`ext.ptz_attention.routes.${routes.state}`)}</span>
        {routes.state !== "hidden" ? <button className="chipButton" type="button" disabled={routes.state === "loading"}
          onClick={routes.refresh}>{t("ext.ptz_attention.action.refresh")}</button> : null}
      </div>
      <div className="ptzAttentionFields">
        {profile.event_policies.filter(policy => policy.enabled || policy.route).map(policy => {
          const value = policy.route ? routeKey(policy.route) : "";
          const stale = policy.route && !routeOption(routes, policy.route);
          return <label className="ptzAttentionField" key={policy.event_type}>
            <span>{policy.event_type}</span>
            <select className="input" value={value} disabled={routes.state === "loading" || (!policy.route && !routes.options.length)}
              onChange={event => bind(policy.event_type, event.target.value)}>
              <option value="">{t("ext.ptz_attention.routes.none")}</option>
              {stale ? <option value={value} disabled>{t("ext.ptz_attention.routes.unverified")} · {policy.route?.route_id}</option> : null}
              {routes.options.map(({ binding, home, sector, zoom }) => <option key={routeKey(binding)} value={routeKey(binding)}>
                {home} → {sector} · {zoom} · {t("ext.ptz_attention.routes.revision")} {binding.route_revision}
              </option>)}
            </select>
          </label>;
        })}
      </div>
      {bound ? <p className="ptzAttentionMuted">{t("ext.ptz_attention.routes.policy")}</p> : null}
    </fieldset> : null}
    <label className="ptzAttentionField"><span><input type="checkbox" disabled={bound} checked={Boolean(profile.follow_view_updates)}
      onChange={event => onChange({ ...profile, follow_view_updates: event.target.checked })} /> {t("ext.ptz_attention.panorama.follow")}</span>
      <span className="ptzAttentionMuted">{t("ext.ptz_attention.panorama.follow_help")}</span>
    </label>
    {profile.follow_view_updates ? <div className="ptzAttentionFields">
      <label className="ptzAttentionField"><span>{t("ext.ptz_attention.panorama.follow_interval")}</span>
        <input className="input" type="number" min={0.2} max={60} step={0.1}
          value={profile.follow_interval_seconds ?? 0.5}
          onChange={event => onChange({ ...profile, follow_interval_seconds: Number(event.target.value) })} />
      </label>
      <label className="ptzAttentionField"><span>{t("ext.ptz_attention.panorama.follow_timeout")}</span>
        <input className="input" type="number" min={0.5} max={5} step={0.1}
          value={profile.follow_observation_timeout_seconds ?? 2}
          onChange={event => onChange({ ...profile, follow_observation_timeout_seconds: Number(event.target.value) })} />
      </label>
    </div> : null}
    </>}
    {sharedObserver ? <label className="ptzAttentionField"><span><input type="checkbox" checked={profile.same_head_observer_acknowledged}
      onChange={event => onChange({ ...profile, same_head_observer_acknowledged: event.target.checked })} /> {t(optical ? "ext.ptz_attention.optical.same_head" : bound ? "ext.ptz_attention.routes.same_head" : "ext.ptz_attention.wizard.camera.shared_ack")}</span></label> : null}
  </section>;
}

export function reviewMode(profile: AttentionProfile): Pick<AttentionProfile, "mode" | "resume_mode"> {
  return profile.mode === "paused" ? { mode: "paused", resume_mode: "shadow" }
    : { mode: "shadow", resume_mode: null };
}

function OpticalPointFields({ t, profile, camera, choices, available, onChange }: {
  t: Props["t"];
  profile: AttentionProfile;
  camera?: AttentionCameraCatalogItem;
  choices: ReturnType<typeof useOpticalChoices>;
  available: boolean;
  onChange: Props["onChange"];
}) {
  const { selected, options, value, state } = choices;
  function select(key: string) {
    const option = options.find(item => opticalKey(item.binding) === key);
    if (key && !option) return;
    onChange({ ...profile, ...reviewMode(profile), optical_point: option?.binding,
      same_head_observer_acknowledged: false });
  }
  return <fieldset className="ptzAttentionModeFieldset">
    <legend>{t("ext.ptz_attention.optical.binding")}</legend>
    <div className="ptzAttentionInlineActions">
      <button type="button" className="chipButton" disabled={state === "loading" || state === "hidden"}
        onClick={choices.refresh}>{t("ext.ptz_attention.action.refresh")}</button>
      <span className="ptzAttentionMuted" role="status">
        {t(`ext.ptz_attention.optical.${available ? state : "unsupported"}`)}
      </span>
    </div>
    <label className="ptzAttentionField">
      <span>{t("ext.ptz_attention.optical.home_zoom")}</span>
      <select className="input" value={value} disabled={!options.length} onChange={event => select(event.target.value)}>
        <option value="">—</option>
        {value && !selected ? <option disabled value={value}>{t("ext.ptz_attention.routes.unverified")}</option> : null}
        {options.map(({ binding, home, qualified }) => <option key={opticalKey(binding)} value={opticalKey(binding)}>
          {home} · {camera?.sources.find(source => source.id === binding.zoom_source_id)?.name || binding.zoom_source_id}
          {" · "}{t("ext.ptz_attention.routes.revision")} {binding.revision}
          {qualified ? "" : ` · ${t("ext.ptz_attention.optical.review_only")}`}
        </option>)}
      </select>
    </label>
    {selected ? <p className="ptzAttentionMuted">
      <strong>{t("ext.ptz_attention.optical.areas")}</strong> · {selected.areas.join(", ")}
    </p> : null}
    {selected && !selected.qualified ? <div className="ptzAttentionNotice" data-tone="warning">
      {t(selected.reason === "optical_photo_unavailable" ? "ext.ptz_attention.reason.optical_photo_unavailable"
        : "ext.ptz_attention.optical.needs_trial")}
    </div> : null}
  </fieldset>;
}
