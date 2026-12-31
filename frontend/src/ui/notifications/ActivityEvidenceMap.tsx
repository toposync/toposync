import React, { createContext, useContext, useEffect, useId, useState } from "react";
import type { EditorToolSession, ElementType, PlanePoint } from "@toposync/plugin-api";
import { activityError, getActivityMap, type ActivityEvidence, type ActivityMap } from "../../util/activity";
import { i18n } from "../../util/i18n";
import { Viewport2D } from "../Viewport2D";

export const ActivityMapElementTypes = createContext<Record<string, ElementType>>({});

function pointOverlay(point: PlanePoint): EditorToolSession {
  return {
    renderOverlay2D({ ctx, viewport }) {
      const { x, y } = viewport.worldToScreen(point);
      ctx.save();
      ctx.beginPath();
      ctx.arc(x, y, 9, 0, Math.PI * 2);
      ctx.fillStyle = "#ffffff";
      ctx.fill();
      ctx.strokeStyle = "#172033";
      ctx.lineWidth = 2;
      ctx.stroke();
      ctx.beginPath();
      ctx.arc(x, y, 6, 0, Math.PI * 2);
      ctx.fillStyle = "#c42b39";
      ctx.fill();
      ctx.restore();
    },
  };
}

function compatible(map: ActivityMap, sample: ActivityEvidence) {
  return Boolean(sample.position && sample.coordinate_reference && sample.mapping_revision
    && map.composition_id === sample.coordinate_reference && map.map_revision === sample.mapping_revision
    && Array.isArray(map.elements) && Array.isArray(map.position) && map.position.length === 2
    && map.position.every((value, index) => Number.isFinite(value) && value === sample.position?.[index]));
}

type Props = {
  occurrenceId: string;
  evidenceId: string;
  sample: ActivityEvidence;
  open: boolean;
  onToggle: () => void;
};

export function ActivityEvidenceMap({ occurrenceId, evidenceId, sample, open, onToggle }: Props) {
  const { t } = i18n.useI18n();
  const panel = useId();
  return <div className="activityMap">
    <button className="chipButton" type="button" aria-expanded={open} aria-controls={open ? panel : undefined}
      onClick={onToggle}>{t(open ? "activity.mapClose" : "activity.mapOpen")}</button>
    {open && <div id={panel}>
      <RecordedMap occurrenceId={occurrenceId} evidenceId={evidenceId} sample={sample} />
    </div>}
  </div>;
}

function RecordedMap({ occurrenceId, evidenceId, sample }: Pick<Props, "occurrenceId" | "evidenceId" | "sample">) {
  const { t, locale } = i18n.useI18n();
  const elementTypes = useContext(ActivityMapElementTypes);
  const [result, setResult] = useState<ActivityMap | "changed" | "unavailable">();
  useEffect(() => {
    const controller = new AbortController();
    getActivityMap(occurrenceId, evidenceId, controller.signal).then(map => {
      if (!controller.signal.aborted) setResult(map);
    }).catch(error => {
      if (!controller.signal.aborted) setResult(activityError(error) === "changed" ? "changed" : "unavailable");
    });
    return () => controller.abort();
  }, [occurrenceId, evidenceId]);

  if (!result) return <p role="status">{t("activity.mapLoading")}</p>;
  if (result === "unavailable") return <p role="alert">{t("activity.mapUnavailable")}</p>;
  if (result === "changed" || !compatible(result, sample)) return <p role="alert">{t("activity.mapChanged")}</p>;
  const point = { x: result.position[0], z: result.position[1] };
  const number = new Intl.NumberFormat(locale, { maximumFractionDigits: 3 });
  return <figure>
    <div className="activityMapViewport" role="img"
      aria-label={t("activity.mapPoint", { x: number.format(point.x), z: number.format(point.z) })}>
      <Viewport2D elements={result.elements} elementTypesById={elementTypes} initialCenter={point} initialSpan={8}
        interactionMode="navigate" enableKeyboardShortcuts={false} toolSnapToGrid={false} activeToolSession={pointOverlay(point)} />
    </div>
    <figcaption>{t("activity.mapRevision", { revision: result.map_revision })}</figcaption>
  </figure>;
}
