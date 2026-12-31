import React, { useState } from "react";
import { i18n } from "../../util/i18n";
import { formatCustomPeriod, isLivePeriod } from "../../util/notificationPeriod";
import { HistoryPeriodFilter } from "../notifications/HistoryPeriodFilter";
import { Modal } from "../Modal";
import { Icon } from "../Icon";

export function PeriodControl({ filter, setFilter, referenceSecond }: React.ComponentProps<typeof HistoryPeriodFilter> & { referenceSecond?: number }) {
  const { locale, t } = i18n.useI18n();
  const [open, setOpen] = useState(false);
  const preset = filter.period?.preset ?? "all";
  const title = t("core.ui.notifications.period.title");
  const label = t(`core.ui.notifications.period.${preset}`);
  const interval = preset === "custom" && filter.period ? formatCustomPeriod(filter.period, locale) : label;
  const reference = preset === "custom" && referenceSecond != null
    ? new Date(referenceSecond * 1000).toLocaleTimeString(locale, { hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23" })
    : undefined;
  const description = reference ? t("core.ui.notifications.reference") + " " + reference + " · " + interval : interval;
  const shortLabels: Partial<Record<typeof preset, string>> = {
    "5m": "5 min", "1h": "1 h", "2h": "2 h", "24h": "24 h", "3d": "3 d",
    all: t("core.ui.notifications.period.allShort"),
    custom: reference ?? t("core.ui.notifications.period.fixed"),
  };
  return <>
    <button type="button" className="chipButton activityPeriod" aria-haspopup="dialog"
      title={description} onClick={event => {
        event.currentTarget.focus({ preventScroll: true });
        setOpen(true);
      }}>
      <Icon name={isLivePeriod(filter.period) ? "clock" : "calendar-days"} />
      <span className="srOnly">{title} · </span>
      <span className="longPeriod">{description}</span>
      <span className="shortPeriod">
        {reference && <span className="srOnly">{t("core.ui.notifications.reference")} </span>}
        {shortLabels[preset] ?? label}
      </span>
      <Icon name="chevron-down" />
    </button>
    <Modal open={open} title={title} onClose={() => setOpen(false)} panelClassName="activityPeriodModal">
      {reference && <p className="noticeReference">{description}</p>}
      <HistoryPeriodFilter filter={filter} setFilter={setFilter} onApplied={() => setOpen(false)} />
    </Modal>
  </>;
}
