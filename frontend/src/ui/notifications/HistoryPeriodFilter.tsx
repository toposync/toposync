import React, { useEffect, useId, useState } from "react";
import { i18n } from "../../util/i18n";
import { NOTIFICATION_PERIODS, ROLLING_PERIODS, periodForEditing, resolveNotificationPeriod, type NotificationPeriod } from "../../util/notificationPeriod";
import { Icon } from "../Icon";
import type { NotificationsFilter } from "../screens/MainScreen";

type Props = {
  filter: NotificationsFilter;
  setFilter: React.Dispatch<React.SetStateAction<NotificationsFilter>>;
  onApplied?: () => void;
};

export function HistoryPeriodFilter({ filter, setFilter, onApplied }: Props) {
  const { locale, t: translate } = i18n.useI18n();
  const t = (key: string) => translate(`core.ui.notifications.period.${key}`);
  const [draft, setDraft] = useState(() => periodForEditing(filter.period ?? { preset: "all" }));
  const [invalid, setInvalid] = useState(false);
  const id = useId();
  const zone = new Intl.DateTimeFormat(locale, { timeZoneName: "longGeneric" });
  const zoneId = zone.resolvedOptions().timeZone;
  const zoneLabel = zone.formatToParts().find(item => item.type === "timeZoneName")?.value ?? zoneId;
  useEffect(() => {
    setDraft(periodForEditing(filter.period ?? { preset: "all" }));
    setInvalid(false);
  }, [filter.period]);
  function apply(period: NotificationPeriod) {
    let timeRange;
    try {
      timeRange = resolveNotificationPeriod(period);
    } catch {
      setInvalid(true);
      return;
    }
    setFilter(previous => ({ ...previous, period, timeRange }));
    setInvalid(false);
    onApplied?.();
  }
  function edit(field: "start" | "end" | "startTime" | "endTime", type: "time" | "date") {
    return <label>{t(field)}
      <input className="notificationsFilterSearch" type={type} min={type === "date" ? "1970-01-01" : undefined}
        value={draft[field] ?? ""} aria-invalid={invalid} aria-describedby={invalid ? id + "-error" : undefined}
        onChange={event => {
          const instant = field.startsWith("start") ? "startInstant" : "endInstant";
          setDraft({ ...draft, [field]: event.currentTarget.value, [instant]: undefined });
          setInvalid(false);
        }} />
    </label>;
  }
  return <div lang={locale} className="notificationsFilterSection">
    {onApplied && draft.preset !== "custom" && <div className="periodShortcuts">
      {[...ROLLING_PERIODS, "yesterday" as const].map(preset =>
        <button key={preset} className="chipButton" type="button" aria-pressed={draft.preset === preset}
          onClick={() => apply({ preset })}>{t(preset)}</button>)}
    </div>}
    <label htmlFor={id}>{t("title")}</label>
    <div className="periodSelect">
      <select id={id} className="notificationsFilterSearch" value={draft.preset} onChange={event => {
        const preset = event.target.value as NotificationPeriod["preset"];
        setDraft({ preset }); setInvalid(false);
        if (preset !== "custom") apply({ preset });
      }}>
        {NOTIFICATION_PERIODS.map(value => <option key={value} value={value}>{t(value)}</option>)}
      </select>
      <Icon name="chevron-down" />
    </div>
    {draft.preset === "custom" && <>
      <div className="notificationsPeriodDates">
        {edit("start", "date")}{edit("startTime", "time")}
        {edit("end", "date")}{edit("endTime", "time")}
      </div>
      <p className="muted">{t("timeHint")}</p>
      <button type="button" className="primaryButton" onClick={() => apply(draft)}>{t("apply")}</button>
      {invalid && <p id={id + "-error"} role="alert">{t("invalid")}</p>}
    </>}
    <p className="muted">{t("zone")} <span title={zoneId}>{zoneLabel}</span></p>
  </div>;
}
