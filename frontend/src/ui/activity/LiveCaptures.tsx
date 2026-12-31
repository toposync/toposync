import React, { useMemo, useState } from "react";
import { i18n } from "../../util/i18n";
import type { NotificationTimeRange } from "../../util/notificationPeriod";
import { Icon } from "../Icon";
import { Modal } from "../Modal";
import { CaptureBrowser } from "./CaptureBrowser";
import { useCaptureHistory } from "./useCaptureHistory";

type Props = {
  timeRange?: NotificationTimeRange;
  live: boolean;
  cameraId?: string | null;
  activeNotificationId?: string | null;
  onOpenNotification: (id: string) => void;
};

export function LiveCaptures(props: Props) {
  // Drop the previous count and any open gallery immediately when the selection changes.
  return <LiveCaptureButton key={JSON.stringify(props.activeNotificationId ?? null)} {...props} />;
}

function LiveCaptureButton({ timeRange, live, cameraId, onOpenNotification, activeNotificationId }: Props) {
  const { t, locale } = i18n.useI18n();
  const [open, setOpen] = useState(false);
  const byNotification = activeNotificationId != null;
  const range = byNotification ? undefined : timeRange;
  const query = useMemo(() => ({
    mode: "cameras" as const, limit: 1,
    notificationId: activeNotificationId ?? undefined,
    cameraIds: activeNotificationId == null && cameraId ? [cameraId] : undefined,
  }), [activeNotificationId, cameraId]);
  const { snapshot, failure } = useCaptureHistory(query, range, live);
  const incomplete = byNotification && snapshot?.page.partial && !snapshot.page.total;
  const title = t(byNotification ? "core.ui.captures.noticeHistory" : "core.ui.activity.history");
  const label = incomplete ? title + " · " + t("core.ui.captures.partialNotice") : title;
  if (failure === "denied") return null;
  return <>
    <button type="button" className="chipButton liveCapturesButton" title={label}
      aria-label={label} aria-haspopup="dialog" onClick={event => {
        event.currentTarget.focus({ preventScroll: true });
        setOpen(true);
      }}>
      <Icon name="images" /> {incomplete ? "!" : snapshot?.page.total.toLocaleString(locale) ?? (failure ? "!" : "…")}
    </button>
    <Modal open={open} onClose={() => setOpen(false)} title={title}
      bodyStyle={{ height: "min(78dvh, 820px)", overflow: "hidden",
        padding: byNotification || cameraId ? "var(--space-2) var(--space-3) var(--space-2) var(--space-1)" : 0 }}>
      <CaptureBrowser mode="timeline" timeRange={range} live={live} cameraIds={query.cameraIds}
        activeNotificationId={activeNotificationId} embedded={byNotification || Boolean(cameraId)}
        onOpenNotification={id => { setOpen(false); onOpenNotification(id); }} />
    </Modal>
  </>;
}
