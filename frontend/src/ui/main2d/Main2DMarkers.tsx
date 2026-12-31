import React, { useEffect, useMemo, useRef, useState } from "react";
import type { CompositionElement, ElementType, Main2DMarker } from "@toposync/plugin-api";

import { useRepeatedPress } from "../../../shared/useRepeatedPress";
import { i18n } from "../../util/i18n";
import { notificationObstacles, type ScreenNotification } from "../activity/SpatialLayout";
import { SpatialMarkers } from "../activity/SpatialMarkers";
import { Icon } from "../Icon";
import { Modal } from "../Modal";
import { clusterMain2DMarkers, type Main2DMarkerStage, type ViewTransform } from "./shared";

type Props = {
  elements: CompositionElement[];
  elementTypesById: Record<string, ElementType>;
  markers: Main2DMarkerStage[];
  transform: ViewTransform;
  notificationPin: ScreenNotification | null;
  projectCapture: React.ComponentProps<typeof SpatialMarkers>["project"];
  viewportSize: { width: number; height: number };
  onElementActivated?: (elementId: string, intent?: "click" | "dblclick" | "longpress") => void;
};

function stateClass(marker: Main2DMarker) {
  if (marker.state === "on") return "isOn";
  if (marker.state === "off") return "isOff";
  if (marker.state === "unknown") return "isUnknown";
  return "";
}

export function Main2DMarkers({ elements, elementTypesById, markers, transform, projectCapture, notificationPin, viewportSize, onElementActivated }: Props) {
  const { t } = i18n.useI18n();
  const timers = useRef(new Map<string, number>());
  const repeatedPress = useRepeatedPress();
  const [group, setGroup] = useState<Set<string> | null>(null);
  const entries = useMemo(() => clusterMain2DMarkers({
    markers, transform, thresholdPx: 44 * 0.92,
    clusterTitle: count => t("core.ui.main2d.cluster.tooltip", { count }, `${count} items`),
  }), [markers, transform, t]);
  const obstacles = useMemo(() => notificationPin ? notificationObstacles(notificationPin) : [], [notificationPin]);
  const types = useMemo(() => new Map(elements.map(element => [element.id, elementTypesById[element.type]])),
    [elements, elementTypesById]);

  // Keep the list mounted behind its details and refresh readings by marker id.
  const rows = group ? markers.filter(marker => group.has(marker.id)) : [];
  useEffect(() => {
    if (group && !rows.length) setGroup(null);
  }, [group, rows.length]);

  useEffect(() => () => {
    for (const timer of timers.current.values()) window.clearTimeout(timer);
    timers.current.clear();
  }, []);

  function activate(id: string, intent: "click" | "dblclick" | "longpress") {
    window.clearTimeout(timers.current.get(id));
    timers.current.delete(id);
    if (!onElementActivated) return;
    if (intent === "dblclick") {
      onElementActivated(id, "dblclick");
    } else {
      timers.current.set(id, window.setTimeout(() => {
        timers.current.delete(id);
        onElementActivated(id, intent);
      }, 180));
    }
  }

  function label(marker: Main2DMarkerStage, action: boolean) {
    const state = marker.state && marker.state !== "neutral" ? t(`core.ui.main2d.state.${marker.state}`) : "";
    const name = t(action ? "core.ui.main2d.run_action" : "core.ui.main2d.details", { name: marker.title });
    return { state, description: [name, state || marker.subtitle].filter(Boolean).join(", ") };
  }

  return <>
    <SpatialMarkers project={projectCapture} {...viewportSize} controls={entries} obstacles={obstacles} />
    {entries.map(entry => {
      // An off-screen button can scroll the clipped scene out of alignment on Tab.
      if (entry.screenX < 0 || entry.screenX >= viewportSize.width ||
          entry.screenY < 0 || entry.screenY >= viewportSize.height) return null;
      const style = { left: entry.screenX, top: entry.screenY };
      if (entry.kind === "cluster") {
        // Keep the device count legible without cutting a hole in the selected trail.
        const corner = [[1, -1], [-1, -1], [1, 1], [-1, 1]].find(([x, y]) => {
          const cx = entry.screenX + x * 14, cy = entry.screenY + y * 16;
          return !obstacles.some(area => area.left < cx + 14 && area.right > cx - 14 &&
            area.top < cy + 10 && area.bottom > cy - 10);
        });
        const countStyle = corner && {
          ...(corner[0] < 0 && { left: -4, right: "auto" }),
          ...(corner[1] > 0 && { bottom: -4, top: "auto" }),
        };
        return <button key={entry.id} type="button" data-viewport-marker=""
          className="main2dMarkerButton main2dMarkerCluster" title={entry.title} aria-label={entry.title}
          style={style} onClick={event => {
            event.currentTarget.focus({ preventScroll: true });
            setGroup(new Set(entry.markers.map(item => item.id)));
          }}>
          <Icon name="layer-group" />
          <span className="main2dMarkerClusterCount" style={countStyle}>{entry.markers.length}</span>
        </button>;
      }
      const action = entry.hasPrimaryAction ?? !!types.get(entry.elementId)?.primaryAction;
      return <button key={entry.id} type="button" data-viewport-marker=""
        className={["main2dMarkerButton", entry.className, stateClass(entry)].filter(Boolean).join(" ")}
        title={entry.title} aria-label={label(entry, action).description}
        style={style} onClick={event => activate(entry.elementId, repeatedPress(event) ? "dblclick" : action ? "click" : "longpress")}
        onDoubleClick={() => activate(entry.elementId, "dblclick")}>
        <Icon name={entry.icon || "circle-dot"} />
      </button>;
    })}
    <Modal open={rows.length > 0} onClose={() => setGroup(null)}
      title={t("core.ui.main2d.cluster.title", { count: rows.length }, `Multiple items (${rows.length})`)}>
      <div className="main2dClusterList">
        {rows.map(item => {
          const type = types.get(item.elementId);
          const actionOnly = (item.hasPrimaryAction ?? !!type?.primaryAction) && !type?.renderActionModal;
          const { state, description } = label(item, actionOnly);
          return <div key={item.id} className="main2dClusterRow">
            <button className={["main2dClusterPrimary", stateClass(item)].filter(Boolean).join(" ")}
              type="button" aria-label={description}
              onClick={event => {
                event.currentTarget.focus({ preventScroll: true });
                onElementActivated?.(item.elementId, actionOnly ? "click" : "longpress");
              }}>
              <span className="main2dClusterIcon"><Icon name={item.icon || "circle-dot"} /></span>
              <span className="main2dClusterMeta">
                <span className="main2dClusterTitle">{actionOnly ? t("core.ui.main2d.run_action", { name: item.title }) : item.title}</span>
                {(state || item.subtitle) && <span className="main2dClusterSubtitle">{state || item.subtitle}</span>}
              </span>
              {!actionOnly && <Icon name="chevron-right" />}
            </button>
          </div>;
        })}
      </div>
    </Modal>
  </>;
}
