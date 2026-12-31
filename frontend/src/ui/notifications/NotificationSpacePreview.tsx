import React, { useEffect, useState, useSyncExternalStore } from "react";
import type { ElementType, Notification, NotificationRenderer } from "@toposync/plugin-api";
import { getGeographicCompositions, type Composition, type CompositionSummary } from "../../util/api";
import { activityIdentifier } from "../../util/activity";
import { i18n } from "../../util/i18n";
import { MainViewportVector2D } from "../main2d/MainViewportVector2D";
import { Modal } from "../Modal";
import { hasPosition, playback, subscribePlayback } from "./activityPlayback";
import { resolveSpatialEvidence } from "./pipelinesNotifications";

type Props = {
  spaces: CompositionSummary[];
  activeSpace: string;
  notification: Notification;
  renderer: NotificationRenderer;
  elementTypesById: Record<string, ElementType>;
};

// Use the same validated coordinates as the overlays. A camera name alone
// cannot identify a floor, and a local preview must never activate a space.
export function NotificationSpacePreview({ spaces, activeSpace, notification, renderer, elementTypesById }: Props) {
  const { t } = i18n.useI18n();
  const playing = useSyncExternalStore(subscribePlayback, playback);
  const [selected, setSelected] = useState<string>();
  const destinations = spaces.filter(space => {
    if (space.id === activeSpace) return false;
    if (notification.type !== "occurrences.activity") return !!resolveSpatialEvidence(notification, space.id);
    return playing && playing.occurrence === activityIdentifier(notification)
      && [playing, ...(playing.companions ?? [])].some(({ image }) => image.coordinate_reference === space.id && hasPosition(image));
  });
  const destination = destinations.find(item => item.id === selected);
  return <>
    {destinations.map(item => <button key={item.id} type="button" aria-haspopup="dialog"
      className="chipButton previewSpace" onClick={() => setSelected(item.id)}>
      {t("core.ui.notifications.previewSpace", { name: item.name })}
    </button>)}
    {destination && <SpacePreview key={destination.id} destination={destination} onClose={() => setSelected(undefined)}
      notification={notification} renderer={renderer} elementTypesById={elementTypesById} />}
  </>;
}

function SpacePreview({ destination, notification, renderer, elementTypesById, onClose }: {
  destination: CompositionSummary; onClose: () => void;
} & Pick<Props, "notification" | "renderer" | "elementTypesById">) {
  const { t } = i18n.useI18n();
  const [space, setSpace] = useState<Composition | null>();
  const [retry, setRetry] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    getGeographicCompositions(controller.signal).then(items => {
      const match = items.find(item => item.id === destination.id);
      if (!controller.signal.aborted) setSpace(match && Array.isArray(match.elements) ? match : null);
    }).catch(() => {
      if (!controller.signal.aborted) setSpace(null);
    });
    return () => controller.abort();
  }, [destination.id, retry]);
  return <Modal open title={t("core.ui.notifications.previewTitle", { name: destination.name })}
    onClose={onClose} panelClassName="notificationSpacePreview">
    {space === undefined ? <p role="status">{t("core.ui.loading")}</p> : space === null ? (
      <div role="alert">{t("core.ui.notifications.previewUnavailable")}
        <button className="button" type="button" onClick={() => { setSpace(undefined); setRetry(value => value + 1); }}>
          {t("core.actions.retry")}
        </button>
      </div>
    ) : (
      <MainViewportVector2D preview compositionId={space.id} elements={space.elements} elementTypesById={elementTypesById}
        activeNotification={notification} activeNotificationRenderer={renderer} autoFrameNotification />
    )}
  </Modal>;
}
