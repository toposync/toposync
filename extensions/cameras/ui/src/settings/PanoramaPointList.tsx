import React from "react";

import type { PanoramaEditorPoint } from "./panoramaEditor";
import type { PanoramaTranslate } from "./PanoramaCropEditor";

export function panoramaPointLabel(point: PanoramaEditorPoint, index: number, text: PanoramaTranslate): string {
  return point.name?.trim() || point.display_name || text("point_unnamed", { count: index + 1 });
}

export function panoramaPointState(point: PanoramaEditorPoint, text: PanoramaTranslate): string {
  return text(point.resource_present === false ? "point_preset_missing" : point.estimated ? "point_estimated" : `point_${point.status}`);
}

export function PanoramaPointList({ points, selectedId, editable, placementEnabled = true, persistenceOptions, text, select, rename, remove, deletePoints, copy, changePersistence, eligible, add }: {
  points: PanoramaEditorPoint[];
  selectedId: string | null;
  editable: boolean;
  placementEnabled?: boolean;
  persistenceOptions: PanoramaEditorPoint["persistence"][];
  text: PanoramaTranslate;
  select: (id: string) => void;
  rename: (id: string, name: string) => void;
  remove: (id: string) => void;
  deletePoints?: (points: PanoramaEditorPoint[], trigger: HTMLButtonElement) => void;
  copy: (point: PanoramaEditorPoint) => void;
  changePersistence: (id: string, persistence: PanoramaEditorPoint["persistence"]) => void;
  eligible: (point: PanoramaEditorPoint) => boolean;
  add: () => void;
}): React.ReactElement {
  const selected = points.find((point) => point.id === selectedId);
  const availablePersistence = selected && !persistenceOptions.includes(selected.persistence) ? [selected.persistence, ...persistenceOptions] : persistenceOptions;
  return <aside className="sourcePanoramaPoints" aria-label={text("points_title")}>
    <div className="sourcePanoramaHeading"><h3>{text("points_title")}</h3><button type="button" className="chipButton" disabled={!editable || !placementEnabled} onClick={add}><i className="fa-solid fa-plus" aria-hidden="true" /> {text("point_add")}</button></div>
    {deletePoints && points.length ? <button type="button" className="chipButton" disabled={!editable} onClick={(event) => deletePoints(points, event.currentTarget)}><i className="fa-solid fa-trash-can" aria-hidden="true" /> {text("points_delete_all")}</button> : null}
    {points.length ? <ul className="sourcePanoramaPointList">
      {points.map((point, index) => <li key={point.id}>
        <button type="button" className="sourcePanoramaPointRow" aria-pressed={point.id === selectedId} onClick={() => select(point.id)}>
          <span className={`sourcePanoramaPointSymbol is-${point.estimated ? "estimated" : point.status}`} aria-hidden="true">{index + 1}</span>
          <span><strong>{panoramaPointLabel(point, index, text)}</strong><span className="cardMeta">{panoramaPointState(point, text)}</span>
            {point.origin ? <span className="cardMeta">{text(`point_origin_${point.origin}`)}</span> : null}
            {point.u !== null && !eligible(point) ? <span className="cardMeta">{text("point_outside_crop")}</span> : null}
          </span>
        </button>
      </li>)}
    </ul> : <p className="cardMeta">{text("points_empty")}</p>}
    {selected ? <div className="sourcePanoramaPointInspector">
      <label className="label" htmlFor={`panorama-point-name-${selected.id}`}>{text("point_name")}</label>
      <input id={`panorama-point-name-${selected.id}`} type="text" value={selected.name ?? ""} maxLength={128} disabled={!editable} onChange={(event) => rename(selected.id, event.target.value)} />
      <p className="cardMeta">{panoramaPointState(selected, text)}</p>
      {selected.reason ? <p role="status">{selected.reason === "point_revision_conflict" ? text("diagnostic_point_revision_conflict") : selected.reason}</p> : null}
      {selected.status === "draft" && availablePersistence.length > 1 ? <>
        <label className="label" htmlFor={`panorama-point-persistence-${selected.id}`}>{text("point_persistence")}</label>
        <select id={`panorama-point-persistence-${selected.id}`} value={selected.persistence} disabled={!editable} onChange={(event) => changePersistence(selected.id, event.target.value as PanoramaEditorPoint["persistence"])}>
          {availablePersistence.map((value) => <option key={value} value={value}>{text(`point_persistence_${value}`)}</option>)}
        </select>
      </> : <p className="cardMeta">{text(`point_persistence_${selected.persistence}`)}</p>}
      {selected.persistence === "visual" ? <p className="cardMeta">{text("point_visual_hint")}</p> : null}
      <div className="sourcePanoramaActions">
        {selected.status === "draft" ? <button type="button" className="chipButton" disabled={!editable} onClick={() => remove(selected.id)}><i className="fa-solid fa-trash-can" aria-hidden="true" /> {text("point_remove_draft")}</button>
          : selected.u !== null && selected.v !== null ? <button type="button" className="chipButton" disabled={!editable || !placementEnabled} onClick={() => copy(selected)}><i className="fa-solid fa-copy" aria-hidden="true" /> {text("point_copy")}</button> : null}
        {selected.status !== "draft" && deletePoints ? <button type="button" className="chipButton" disabled={!editable} onClick={(event) => deletePoints([selected], event.currentTarget)}><i className="fa-solid fa-trash-can" aria-hidden="true" /> {text("point_delete")}</button> : null}
      </div>
      <p className="cardMeta">{text(selected.status === "draft" ? "point_keyboard_help" : "point_existing_preserved")}</p>
    </div> : null}
  </aside>;
}
