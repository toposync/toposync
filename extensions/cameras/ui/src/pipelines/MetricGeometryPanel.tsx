import React, { useEffect, useState } from "react";
import type { ToposyncHost } from "@toposync/plugin-api";

import { fetchCamerasIndex } from "../api/camerasApi";
import { CAMERA_ELEMENT_TYPE_ID } from "../constants";
import { CameraGroundMappingModal } from "../elements/CameraGroundMappingModal";
import { legacyMetricCalibrations } from "../parsing";
import type { CamerasIndex } from "../types";

type Props = {
  host: ToposyncHost;
  cameraId?: string;
  compositionId?: string;
  onSelectCamera: (cameraId: string) => void;
};

export function MetricGeometryPanel({ host, cameraId, compositionId, onSelectCamera }: Props): React.ReactElement | null {
  const { t } = host.i18n.useI18n();
  const space = host.ui.useActiveComposition?.();
  const [index, setIndex] = useState<CamerasIndex>();
  const [failure, setFailure] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const [elementId, setElementId] = useState("");
  const [open, setOpen] = useState(false);
  const available = space?.canEdit && (!compositionId || space.id === compositionId);

  useEffect(() => {
    if (!available) return;
    const controller = new AbortController();
    setFailure(false);
    void fetchCamerasIndex(controller.signal).then(setIndex).catch(() => {
      if (!controller.signal.aborted) setFailure(true);
    });
    return () => controller.abort();
  }, [available, attempt]);

  const elements = space?.elements.filter(item =>
    item.type === CAMERA_ELEMENT_TYPE_ID && (!cameraId || item.props.camera_id === cameraId)
    && index?.cameras.some(camera => camera.id === item.props.camera_id && camera.enabled !== false)
  ) ?? [];
  const element = elements.find(item => item.id === elementId) ?? (elements.length === 1 ? elements[0] : undefined);
  const camera = index?.cameras.find(item => item.id === element?.props.camera_id);
  useEffect(() => { onSelectCamera(available && camera ? camera.id : ""); }, [available, camera, onSelectCamera]);

  if (!space) return null;
  if (!available) return <p className="cardMeta">{t("ext.cameras.metric.access")}</p>;
  if (failure) return <div role="alert">
    <button type="button" className="chipButton" onClick={() => setAttempt(value => value + 1)}>
      {t("ext.cameras.metric.retry")}
    </button>
  </div>;
  if (!index) return <span role="status">{t("ext.cameras.action.loading")}</span>;
  if (!elements.length) return <p className="cardMeta">{t("ext.cameras.metric.place", { space: space.name })}</p>;
  const records = element ? legacyMetricCalibrations(element.props) : [];
  const sources = camera?.sources?.filter(source => source.kind === "video" && source.enabled !== false) ?? [];
  return <div style={{ display: "grid", gap: 8, minWidth: 0, overflowWrap: "anywhere" }}>
    <span className="cardMeta">{t("ext.cameras.metric.space", { space: space.name })}</span>
    <label style={{ display: "grid", gap: 4 }}>
      {t("ext.cameras.metric.element")}
      <select className="pipelinesSelect" value={element?.id ?? ""} onChange={event => setElementId(event.target.value)}>
        <option value="" disabled>{t("ext.cameras.editor.select_placeholder")}</option>
        {elements.map((item, position) => <option key={item.id} value={item.id}>
          {elements.length > 1 ? (position + 1) + " · " : ""}{item.name || item.props.camera_name as string || item.id}
        </option>)}
      </select>
    </label>
    <button type="button" className="chipButton" style={{ display: "flex", alignItems: "center", gap: 8 }}
      disabled={!sources.length} onClick={() => setOpen(true)}>
      <i className="fa-solid fa-ruler-combined" aria-hidden="true" /> {t("ext.cameras.editor.ground_calibration")}
    </button>
    {camera && !sources.length && <span className="cardMeta">{t("ext.cameras.metric.source")}</span>}
    {records.length > 0 && element && <details>
      <summary>{t("ext.cameras.mapping.metric_separate")}</summary>
      <p className="cardMeta">{t("ext.cameras.mapping.metric_preservation")}</p>
      <button className="chipButton" type="button"
        onClick={() => space.updateElementProps(element.id, { metric_calibrations: records })}>
        {t("ext.cameras.mapping.metric_separate")}
      </button>
    </details>}
    {open && element && camera && <CameraGroundMappingModal
      key={JSON.stringify([space.id, element.id, camera.id])}
      open
      onClose={() => setOpen(false)}
      host={host}
      i18n={host.i18n}
      element={element}
      cameraId={camera.id}
      cameraSources={sources}
      initialViews={element.props.metric_calibrations ?? records}
      initialDraftViews={element.props.camera_mapping_draft_views}
      onSaveDraft={views => space.updateElementProps(element.id, { camera_mapping_draft_views: views })}
      onActivate={views => space.updateElementProps(element.id, { metric_calibrations: views })}
      saving={space.pendingSave}
      saveFailed={space.saveFailed}
      retrySave={space.retrySave}
    />}
  </div>;
}
