import React, { useEffect, useMemo, useState } from "react";

import type { HostI18n } from "@toposync/plugin-api";

import { createCameraPipelinePreset } from "../api/camerasApi";
import { mappedForSource, recipeCreationError, recipeNotification, recipeTitle } from "./cameraFlowRecipes";
import { useRecipeProcessing } from "./useRecipeProcessing";
import type {
  CameraConfig,
  CameraOnvifOptimization,
  CameraContextComposition,
  CameraNotificationPriority,
  CameraPipelinePreset,
  ProcessingServer,
} from "../types";
import { CameraOnvifRecipeOptimization } from "./CameraOnvifRecipeOptimization";
import { SubModal } from "../ui/SubModal";

function presetRequiresMapping(preset: CameraPipelinePreset): boolean {
  return preset !== "people_simple";
}

function defaultNotificationPriority(preset: CameraPipelinePreset): CameraNotificationPriority {
  return preset === "vehicle_stopped" || preset === "person_vehicle_interaction" ? "high" : "medium";
}

function presetConfirmsStop(preset: CameraPipelinePreset): boolean {
  return preset === "vehicle_stopped" || preset === "person_stopped";
}

function presetSupportsArea(preset: CameraPipelinePreset): boolean {
  return presetConfirmsStop(preset) || preset === "person_vehicle_interaction";
}

const VEHICLE_STOPPED_DEFAULT_SPEED_KMH = 1.0;
const VEHICLE_STOPPED_DEFAULT_MIN_STATIONARY_SECONDS = 1.25;
const NOTIFICATION_PRIORITIES: CameraNotificationPriority[] = ["low", "medium", "high"];

export function CameraPipelinePresetModal({
  open,
  preset,
  camera,
  activeSourceId,
  mappedCompositions: compositions,
  onMapping,
  suggestedName, suggestedId, ptzPresets,
  processingServers,
  i18n,
  onClose,
  onCreated,
}: {
  open: boolean;
  preset: CameraPipelinePreset | null;
  camera: CameraConfig;
  activeSourceId: string;
  mappedCompositions: CameraContextComposition[];
  processingServers: ProcessingServer[];
  i18n: HostI18n;
  onClose: () => void;
  onCreated: (pipelineName: string, sourceId?: string) => void;
  onMapping?: () => void;
  suggestedName?: string;
  suggestedId?: string;
  ptzPresets?: CameraPipelinePreset[];
}): React.ReactElement | null {
  const { t, locale } = i18n.useI18n();
  const formId = React.useId();
  const [onvifPending, setOnvifPending] = useState(false);
  const [onvifOptimization, setOnvifOptimization] = useState<CameraOnvifOptimization>();
  const [sourceId, setSourceId] = useState("");
  const [pipelineName, setPipelineName] = useState("");
  const [compositionId, setCompositionId] = useState("");
  const [areaId, setAreaId] = useState("");
  const [orientationReference, setOrientationReference] = useState("");
  const [stoppedSpeedKmh, setStoppedSpeedKmh] = useState(VEHICLE_STOPPED_DEFAULT_SPEED_KMH);
  const [minStationarySeconds, setMinStationarySeconds] = useState(VEHICLE_STOPPED_DEFAULT_MIN_STATIONARY_SECONDS);
  const [notificationPriority, setNotificationPriority] = useState<CameraNotificationPriority>("medium");
  const [enablePtzAttention, setEnablePtzAttention] = useState(false);
  const [nativeTrackingDisabledConfirmed, setNativeTrackingDisabledConfirmed] = useState(false);
  const [creating, setCreating] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const processing = useRecipeProcessing(open, processingServers, t, locale, creating);
  const mappedCompositions = mappedForSource(compositions, sourceId);
  const videoSources = useMemo(
    () => camera.sources.filter((source) => source.kind === "video" && source.enabled),
    [camera.sources],
  );
  const selectedSource = videoSources.find((source) => source.id === sourceId) ?? videoSources[0] ?? null;

  useEffect(() => {
    if (!open || !preset) return;
    const nextSource =
      videoSources.find((source) => source.id === activeSourceId) ??
      videoSources.find((source) => source.is_default) ??
      videoSources[0] ??
      null;
    const nextSourceId = nextSource?.id ?? "";
    setSourceId(nextSourceId);
    setPipelineName(suggestedName || "");
    setCompositionId(mappedForSource(compositions, nextSourceId)[0]?.id ?? "");
    setAreaId("");
    setOrientationReference("");
    setStoppedSpeedKmh(VEHICLE_STOPPED_DEFAULT_SPEED_KMH);
    setMinStationarySeconds(VEHICLE_STOPPED_DEFAULT_MIN_STATIONARY_SECONDS);
    setNotificationPriority(defaultNotificationPriority(preset));
    setEnablePtzAttention(false);
    setNativeTrackingDisabledConfirmed(false);
    setCreating(false);
    setError(null);
  }, [activeSourceId, camera.id, open, preset]);

  const ptzReason = !Array.isArray(ptzPresets) ? "catalog"
    : !ptzPresets.length ? "operator"
    : !preset || !ptzPresets.includes(preset) ? "recipe"
    : selectedSource?.id !== sourceId || selectedSource.origin?.has_ptz !== true ? "source"
    : !mappedCompositions.some(space => space.id === compositionId) ? "mapping" : null;
  const requestFocus = !ptzReason && enablePtzAttention;
  useEffect(() => {
    setEnablePtzAttention(false);
    setNativeTrackingDisabledConfirmed(false);
  }, [ptzReason, compositionId, sourceId]);

  function updateSource(nextSourceId: string): void {
    setSourceId(nextSourceId);
    setCompositionId(mappedForSource(compositions, nextSourceId)[0]?.id ?? "");
    setAreaId("");
    setEnablePtzAttention(false);
    setNativeTrackingDisabledConfirmed(false);
    setError(null);
  }

  async function submit(): Promise<void> {
    if (!preset || creating) return;
    if (createDisabled) {
      setError(
        t(
          "ext.cameras.pipeline_preset.model.create_blocked",
          {},
          "Resolve the blocking items before creating this flow.",
        ),
      );
      return;
    }
    setCreating(true);
    setError(null);
    try {
      const response = await createCameraPipelinePreset(camera.id, {
        preset,
        onvif_optimization: onvifOptimization,
        source_id: sourceId,
        ...recipeNotification(preset, locale),
        display_name: pipelineName.trim() || suggestedName,
        pipeline_name: pipelineName.trim() === suggestedName ? "" : pipelineName.trim(),
        enabled: false,
        processing_server_id: processing.processingServerId,
        model_id: processing.modelId,
        composition_id: isMappingPreset ? compositionId : "",
        area_id: presetSupportsArea(preset) ? areaId : "",
        stopped_speed_threshold:
          presetConfirmsStop(preset) ? Math.max(0, Number(stoppedSpeedKmh) || 0) / 3.6 : undefined,
        min_stationary_seconds:
          presetConfirmsStop(preset) ? Math.max(0, Number(minStationarySeconds) || 0) : undefined,
        orientation_reference: preset === "person_stopped" ? orientationReference.trim() : undefined,
        notification_priority: notificationPriority,
        enable_ptz_attention: requestFocus,
        ptz_attention_native_tracking_disabled_confirmed: requestFocus && nativeTrackingDisabledConfirmed,
      }, undefined, suggestedId);
      onCreated(response.pipeline_name, sourceId);
      onClose();
    } catch (err) {
      setError(recipeCreationError(err, locale));
    } finally {
      setCreating(false);
    }
  }

  if (!open || !preset) return null;

  const isMappingPreset = presetRequiresMapping(preset);
  const isStopPreset = presetConfirmsStop(preset);
  const title = recipeTitle(preset, locale) || t(`ext.cameras.pipeline_preset.${preset}.title`);
  const noSource = !videoSources.some(item => item.id === sourceId);
  const noMapping = isMappingPreset && !mappedCompositions.some(space => space.id === compositionId);
  const createBlockedReasons: string[] = [];
  if (onvifPending) createBlockedReasons.push(t("ext.cameras.onvif.qualify"));
  if (requestFocus && !nativeTrackingDisabledConfirmed) {
    createBlockedReasons.push(
      t(
        "ext.cameras.pipeline_preset.blocked.ptz_confirmation",
        {},
        "Confirm that native tracking, monitor point, and automatic return are disabled before enabling PTZ focus.",
      ),
    );
  }
  const createDisabled = creating || !processing.ready || noSource || noMapping || createBlockedReasons.length > 0;
  const proposedName = suggestedName || [title, camera.name || camera.id].join(" · ");

  return (
    <SubModal open={open} title={title} closeLabel={t("core.actions.close", {}, "Close")}
      onClose={() => (creating ? undefined : onClose())} panelStyle={{ width: "min(640px, calc(100vw - 28px))" }}>
      <div className="settingsPanel" style={{ display: "grid", gap: 18, minWidth: 0 }}>
        <strong>{camera.name || camera.id}{videoSources.length === 1 ? ` · ${videoSources[0].name || videoSources[0].id}` : ""}</strong>
        {noSource ? <div className="settingsStatusMuted">{t("ext.cameras.pipelines.no_video_source", {}, "Add an active video source before creating a flow.")}</div> : null}

        {videoSources.length > 1 && (
          <div className="field">
            <label className="label" htmlFor={`${formId}-source`}>{t("ext.cameras.pipeline_preset.source", {}, "Camera source")}</label>
            <select id={`${formId}-source`} className="input" value={sourceId} onChange={(event) => updateSource(event.target.value)} disabled={noSource || creating}>
              {videoSources.map((source) => (
                <option key={source.id} value={source.id}>
                  {source.name || source.id}
                </option>
              ))}
            </select>
          </div>
        )}

        <div className="field">
          <label className="label" htmlFor={`${formId}-pipeline-name`}>{t("ext.cameras.pipeline_preset.pipeline_name", {}, "Flow name")}</label>
          <input id={`${formId}-pipeline-name`} className="input" value={pipelineName} maxLength={160} placeholder={proposedName} onChange={(event) => setPipelineName(event.target.value)} disabled={creating} />
        </div>

        {noMapping && <div role="status" className="rowWrap">
          <span>{locale.startsWith("pt") ? "Mapeie esta fonte no espaço ou escolha outra fonte." : "Map this source in a space or choose another source."}</span>
          {onMapping && <button type="button" className="chipButton" onClick={onMapping}>{locale.startsWith("pt") ? "Abrir mapeamento" : "Open mapping"}</button>}
        </div>}
        <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(min(100%, 220px), 1fr))", gap: 16 }}>
          {isMappingPreset ? (
            <div className="field">
              <label className="label" htmlFor={`${formId}-composition`}>{t("ext.cameras.pipeline_preset.composition", {}, "Mapped space")}</label>
              <select id={`${formId}-composition`} className="input" value={compositionId} onChange={(event) => { setCompositionId(event.target.value); setAreaId(""); }} disabled={!mappedCompositions.length || creating}>
                {mappedCompositions.map((composition) => (
                  <option key={composition.id} value={composition.id}>
                    {composition.name || composition.id}
                  </option>
                ))}
              </select>
            </div>
          ) : null}

          <div className="field">
            <label className="label" htmlFor={`${formId}-notification-priority`}>{t("ext.cameras.pipeline_preset.notification_priority", {}, "Notification priority")}</label>
            <select id={`${formId}-notification-priority`}
              className="input"
              value={notificationPriority}
              onChange={(event) => setNotificationPriority(event.target.value as CameraNotificationPriority)}
              disabled={creating}
            >
              {NOTIFICATION_PRIORITIES.map((priority) => (
                <option key={priority} value={priority}>
                  {t(`ext.cameras.pipeline_preset.notification_priority.${priority}`, {}, priority)}
                </option>
              ))}
            </select>
          </div>
        </div>

        {ptzReason && isMappingPreset && !noMapping && (
          <div className="settingsDescription" role="status">{t(`ext.cameras.pipeline_preset.ptz.${ptzReason}`)}</div>
        )}
        {!ptzReason ? (
          <div className="field">
            <label className="chipButton" style={{ justifyContent: "flex-start" }}>
              <input
                type="checkbox"
                checked={enablePtzAttention}
                onChange={(event) => {
                  setEnablePtzAttention(event.target.checked);
                  if (!event.target.checked) setNativeTrackingDisabledConfirmed(false);
                }}
                disabled={creating}
              />
              {t("ext.cameras.pipeline_preset.ptz.enable", {}, "Focus PTZ on this event")}
            </label>
            {enablePtzAttention ? (
              <label className="row" style={{ alignItems: "flex-start", marginTop: 8 }}>
                <input
                  type="checkbox"
                  checked={nativeTrackingDisabledConfirmed}
                  onChange={(event) => setNativeTrackingDisabledConfirmed(event.target.checked)}
                  disabled={creating}
                />
                <span>
                  {t(
                    "ext.cameras.pipeline_preset.ptz.confirm",
                    {},
                    "I confirm that native auto-tracking, monitor point, and automatic return are disabled.",
                  )}
                </span>
              </label>
            ) : null}
          </div>
        ) : null}

        {presetSupportsArea(preset) ? (
          <div className="rowWrap">
            <div className="field">
              <label className="label" htmlFor={`${formId}-area`}>{t("ext.cameras.pipeline_preset.area", {}, "Optional area")}</label>
              <select id={`${formId}-area`} className="input" value={areaId} onChange={(event) => setAreaId(event.target.value)} disabled={noMapping || creating}>
                <option value="">
                  {t("ext.cameras.pipeline_preset.area.whole_composition", {}, "Whole mapped space")}
                </option>
                {mappedCompositions.filter(space => space.id === compositionId).map((composition) => {
                  const areas = (composition.areas ?? []).filter((area) => Number(area.vertices_count || 0) >= 3);
                  if (!areas.length) return null;
                  return (
                    <optgroup key={composition.id} label={composition.name || composition.id}>
                      {areas.map((area) => (
                        <option key={`${composition.id}:${area.id}`} value={area.id}>
                          {area.name || area.id}
                        </option>
                      ))}
                    </optgroup>
                  );
                })}
              </select>
            </div>
            {isStopPreset ? (
              <>
                <div className="field">
                  <label className="label" htmlFor={`${formId}-stopped-speed`}>{t("ext.cameras.pipeline_preset.stopped_speed", {}, "Maximum speed to count as stopped (km/h)")}</label>
                  <input id={`${formId}-stopped-speed`}
                    className="input"
                    type="number"
                    min="0"
                    step="0.1"
                    aria-describedby={`${formId}-stopped-speed-help`}
                    value={String(stoppedSpeedKmh)}
                    onChange={(event) => {
                      const next = Number(event.target.value);
                      setStoppedSpeedKmh(Number.isFinite(next) ? next : VEHICLE_STOPPED_DEFAULT_SPEED_KMH);
                    }}
                    disabled={creating}
                  />
                </div>
                <p id={`${formId}-stopped-speed-help`} className="settingsStatusMuted">{t("ext.cameras.pipeline_preset.stopped_speed_help")}</p>
                <div className="field">
                  <label className="label" htmlFor={`${formId}-min-stationary-seconds`}>{t("ext.cameras.pipeline_preset.min_stationary_seconds", {}, "Minimum stopped time (seconds)")}</label>
                  <input id={`${formId}-min-stationary-seconds`}
                    className="input"
                    type="number"
                    min="0"
                    step="0.25"
                    value={String(minStationarySeconds)}
                    onChange={(event) => {
                      const next = Number(event.target.value);
                      setMinStationarySeconds(Number.isFinite(next) ? next : VEHICLE_STOPPED_DEFAULT_MIN_STATIONARY_SECONDS);
                    }}
                    disabled={creating}
                  />
                </div>
              </>
            ) : null}
          </div>
        ) : null}

        {preset === "person_stopped" ? <details>
          <summary>{t("ext.cameras.pipeline_preset.orientation.title", {}, "Body orientation (optional)")}</summary>
          <label className="field">
            <span className="label">{t("ext.cameras.pipeline_preset.orientation.reference", {}, "Visible reference")}</span>
            <input className="input" maxLength={240} value={orientationReference}
              onChange={(event) => setOrientationReference(event.target.value)} disabled={creating}
              aria-describedby={`${formId}-orientation-reference-help`} />
          </label>
          <p id={`${formId}-orientation-reference-help`} className="settingsStatusMuted" style={{whiteSpace: "normal"}}>
            {t("ext.cameras.pipeline_preset.orientation.help", {}, "Describe a visible reference, such as the white facade in the background. Uses the configured visual AI profile. Hidden or ambiguous references remain unavailable; does not infer gaze or intent.")}
          </p>
        </details> : null}

        {processing.fields}
        {preset === "people_simple" && camera.control?.type === "onvif" && <CameraOnvifRecipeOptimization camera={camera} sourceId={sourceId} preset={preset} processingServerId={processing.processingServerId} value={onvifOptimization} onChange={setOnvifOptimization} onPendingChange={setOnvifPending} t={t} disabled={creating} />}
        <div style={{ display: "grid", gap: 8 }} className="settingsDescription">
          <span>{t(`ext.cameras.pipeline_preset.${preset}.summary`)}</span>
          <span>{t("ext.cameras.recipe.saved_disabled")}</span>
        </div>
        {error && <div role="alert" className="errorText">{error}</div>}

        {createBlockedReasons.length ? (
          <div className="settingsStatusMuted" role="status">
            <div className="settingsListTitle">
              {t("ext.cameras.pipeline_preset.blocked.title", {}, "Resolve before creating")}
            </div>
            <ul style={{ margin: "6px 0 0", paddingLeft: 18 }}>
              {createBlockedReasons.map((reason) => (
                <li key={reason}>{reason}</li>
              ))}
            </ul>
          </div>
        ) : null}

        <div className="rowWrap" style={{ justifyContent: "flex-end" }}>
          <button className="chipButton" type="button" onClick={onClose} disabled={creating}>
            {t("core.actions.cancel", {}, "Cancel")}
          </button>
          <button className="primaryButton" data-testid="create-camera-flow" type="button" onClick={() => void submit()} disabled={createDisabled}>
            {creating ? t("ext.cameras.pipeline_preset.creating", {}, "Creating...") : t("ext.cameras.pipeline_preset.create", {}, "Create flow")}
          </button>
        </div>
      </div>
    </SubModal>
  );
}
