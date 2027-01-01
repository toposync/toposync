import React, { useState } from "react";
import { i18n } from "../../util/i18n";
import type { NotificationTimeRange } from "../../util/notificationPeriod";
import type { CaptureQuery } from "../../util/captures";
import { FlowChoices, useFlowOptions, type FlowSelection } from "./FlowFilter";
import { Modal } from "../Modal";
import { useCaptureHistory } from "./useCaptureHistory";

export type SourceFilter = { cameraId?: string; includeInferred: boolean };

function CameraOptions({ query, timeRange, selected, onSelect, onApply }: {
  query: CaptureQuery; timeRange?: NotificationTimeRange; selected?: string; onSelect: (id?: string) => void; onApply: () => void;
}) {
  const { t } = i18n.useI18n();
  const [options] = useState<CaptureQuery>({ ...query, mode: "cameras", limit: 100 });
  const { snapshot, busy, failure, retry, more } = useCaptureHistory(options, timeRange, false);
  const names = new Map<string, string>();
  for (const group of snapshot?.page.groups || []) {
    const camera = group.markers.find(item => item.camera_id);
    if (camera?.camera_id) names.set(camera.camera_id, camera.camera_name || camera.camera_id);
  }
  const missing = Boolean(selected && !names.has(selected));
  const loadMore = snapshot?.page.next_cursor && !failure && <button disabled={busy} type="button" className="pillButton" onClick={more}>
    {t("core.ui.captures.cameraMore")}
  </button>;
  return <>
    <div className="captureDialogScroll">
      {missing && loadMore}
      {missing && snapshot && !snapshot.page.next_cursor && <p role="alert">{t("core.ui.captures.cameraUnavailable")}</p>}
      <fieldset className="captureChoices">
        <legend>{t("core.ui.captures.sources")}{names.size > 0 && !snapshot?.page.next_cursor && ` (${names.size})`}</legend>
        <label><input type="radio" name="gallery-camera" checked={!selected} onChange={() => onSelect()} />
          {t("core.ui.captures.cameras")}</label>
        {Array.from(names, ([id, name]) => (
          <label key={id}><input type="radio" name="gallery-camera" checked={id === selected} onChange={() => onSelect(id)} />
            <span>{name}</span></label>
        ))}
      </fieldset>
      {busy && <p role="status">{t("core.ui.notifications.location.loading")}</p>}
      {failure ? <p role="alert">{t("core.ui.captures.cameraProblem")} <button type="button" className="pillButton" onClick={retry}>
        {t("core.actions.retry")}</button></p> : snapshot && !missing && !names.size && <p>{t("core.ui.captures.emptyCamera")}</p>}
      {!missing && loadMore}
    </div>
    <button type="button" className="pillButton pillButtonPrimary" disabled={missing} onClick={onApply}>
      {t("core.ui.captures.apply")}
    </button>
  </>;
}

export function CaptureFilter({ value, query, timeRange, flows, onChange, onClose }: {
  value: SourceFilter; query: CaptureQuery; timeRange?: NotificationTimeRange;
  flows?: FlowSelection; onChange: (filter: SourceFilter) => void; onClose: () => void;
}) {
  const { t } = i18n.useI18n();
  const [draft, setDraft] = useState(value);
  const [names, setNames] = useState(flows?.names ?? []);
  const [showFlows, setShowFlows] = useState(false);
  const catalog = useFlowOptions(showFlows);
  const apply = () => {
    if (flows && names !== flows.names) flows.onChange(names);
    onChange(draft);
  };
  return <Modal open title={t("core.ui.captures.filters")} onClose={onClose}
    panelStyle={{ width: "min(440px, 96vw)" }} bodyClassName={showFlows ? "metricsFilterPanel" : "captureDialog captureFilters"}>
    {flows && <div role="group" className="captureFilterSections" aria-label={t("core.ui.captures.filters")}>
      <button type="button" className="pillButton" aria-pressed={!showFlows} onClick={() => setShowFlows(false)}>
        {t("core.ui.captures.cameraTab")}{draft.cameraId && " (1)"}
      </button>
      <button type="button" className="pillButton" aria-pressed={showFlows} onClick={() => setShowFlows(true)}>
        {t("core.ui.captures.flowTab")}{names.length > 0 && ` (${names.length})`}
      </button>
    </div>}
    {showFlows ? <>
      <FlowChoices catalog={catalog} names={names} onChange={setNames} />
      <button type="button" className="pillButton pillButtonPrimary" onClick={apply}>{t("core.ui.captures.apply")}</button>
    </> : <>
      <label><input type="checkbox" checked={draft.includeInferred} onChange={event => {
        setDraft({ ...draft, includeInferred: event.target.checked });
      }} />{t("core.ui.captures.include")}</label>
      <CameraOptions key={String(draft.includeInferred)} query={{ ...query, pipelineNames: flows ? names : query.pipelineNames, includeInferred: draft.includeInferred }}
        timeRange={timeRange} selected={draft.cameraId} onSelect={cameraId => setDraft({ ...draft, cameraId })}
        onApply={apply} />
    </>}
  </Modal>;
}
