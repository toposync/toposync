export const ROLLING_PERIODS = ["5m", "1h", "2h", "24h", "3d"] as const;
const durations = { "5m": 300, "1h": 3600, "2h": 7200, "24h": 86400, "3d": 259200 };
export const NOTIFICATION_PERIODS = [...ROLLING_PERIODS, "all", "today", "yesterday", "this_week", "last_week", "this_month", "last_month", "custom"] as const;
export type NotificationPeriod = {
  preset: typeof NOTIFICATION_PERIODS[number];
  start?: string;
  end?: string;
  startTime?: string;
  endTime?: string;
  // A local clock alone cannot distinguish the two occurrences of a repeated hour.
  startInstant?: number;
  endInstant?: number;
};
export type NotificationTimeRange = { createdAfter: number; createdBefore: number; timezone: string; rollingSeconds?: number };

// The auth response precedes the first history request. Estimate transport
// delay once and leave the device clock untouched for unrelated screens.
let clockOffset = 0;
export function syncActivityClock(serverSeconds: number | undefined, sent: number, received: number) {
  clockOffset = serverSeconds && Number.isFinite(serverSeconds)
    ? Math.round(serverSeconds * 1000 - (sent + received) / 2) : 0;
}

export function activityNow(): number {
  return Date.now() + clockOffset;
}

export function defaultNotificationPeriod(): NotificationPeriod {
  return { preset: "1h" };
}

export function isRollingPeriod(period?: NotificationPeriod): boolean {
  return Boolean(period && Object.hasOwn(durations, period.preset));
}

export function isLivePeriod(period?: NotificationPeriod): boolean {
  return !period || isRollingPeriod(period) || ["all", "today", "this_week", "this_month"].includes(period.preset);
}

export function activeTimeRange(range: NotificationTimeRange | undefined, now = activityNow()): NotificationTimeRange | undefined {
  if (!range?.rollingSeconds) return range;
  const createdBefore = now / 1000;
  return { ...range, createdAfter: createdBefore - range.rollingSeconds, createdBefore };
}

function civilDate(value: string | undefined, time?: string): Date {
  if (!value || !/^\d{4}-\d{2}-\d{2}$/.test(value)) throw new Error("invalid_period");
  const [year, month, day] = value.split("-").map(Number);
  const date = new Date(year, month - 1, day);
  if (year < 1970 || date.getFullYear() !== year || date.getMonth() !== month - 1 || date.getDate() !== day) throw new Error("invalid_period");
  if (time) {
    if (!/^\d{2}:\d{2}(:\d{2}(\.\d{1,3})?)?$/.test(time)) throw new Error("invalid_period");
    const [hours, minutes, seconds = 0] = time.split(":").map(Number);
    if (hours >= 24 || minutes >= 60 || seconds >= 60) throw new Error("invalid_period");
    date.setHours(hours, minutes, 0, Math.round(seconds * 1000));
    if (date.getHours() !== hours || date.getMinutes() !== minutes) throw new Error("invalid_period");
  }
  return date;
}

function instantDate(seconds: number): Date {
  const date = new Date(Math.round(seconds * 1000));
  if (!Number.isFinite(seconds) || seconds < 0 || !Number.isFinite(date.getTime())) throw new Error("invalid_period");
  return date;
}

function customDate(period: NotificationPeriod, edge: "start" | "end"): Date {
  const seconds = period[`${edge}Instant`];
  return seconds === undefined ? civilDate(period[edge], period[`${edge}Time`]) : instantDate(seconds);
}

export function periodForEditing(period: NotificationPeriod): NotificationPeriod {
  if (period.preset !== "custom") return { preset: period.preset };
  const draft = { ...period };
  for (const edge of ["start", "end"] as const) {
    const seconds = period[`${edge}Instant`];
    if (seconds === undefined) continue;
    const date = instantDate(seconds);
    const local = new Date(date.getTime() - date.getTimezoneOffset() * 60000).toISOString().slice(0, -1);
    [draft[edge], draft[`${edge}Time`]] = local.split("T");
  }
  return draft;
}

export function periodFromSeconds(start: number, end: number): NotificationPeriod {
  if (!(end > start)) throw new Error("invalid_period");
  return periodForEditing({ preset: "custom", startInstant: start, endInstant: end });
}

export function formatCustomPeriod(period: NotificationPeriod, locale: string): string {
  if (period.preset !== "custom") return "";
  try {
    const date = new Intl.DateTimeFormat(locale, { year: "numeric", month: "short", day: "numeric" });
    period = periodForEditing(period);
    const start = customDate(period, "start");
    const end = customDate(period, "end");
    const repeated = (value: Date) => new Date(value.getFullYear(), value.getMonth(), value.getDate(),
      value.getHours(), value.getMinutes()).getTimezoneOffset() !== value.getTimezoneOffset();
    const showOffset = start.getTimezoneOffset() !== end.getTimezoneOffset() || repeated(start) || repeated(end);
    const time = new Intl.DateTimeFormat(locale, showOffset
      ? { hour: "numeric", minute: "2-digit", timeZoneName: "shortOffset" } : { timeStyle: "short" });
    const sameDay = period.start === period.end && period.endTime;
    return [
      date.format(start) + (period.startTime ? " " + time.format(start) : ""),
      (sameDay ? "" : date.format(end)) + (period.endTime ? " " + time.format(end) : ""),
    ].map(s => s.trim()).join(" — ");
  } catch {
    return "";
  }
}

export function resolveNotificationPeriod(period?: NotificationPeriod, now = new Date(activityNow())): NotificationTimeRange | undefined {
  if (!period || period.preset === "all") return undefined;
  if (!NOTIFICATION_PERIODS.includes(period.preset)) throw new Error("invalid_period");
  const timezone = Intl.DateTimeFormat().resolvedOptions().timeZone;
  if (isRollingPeriod(period)) {
    const rollingSeconds = durations[period.preset as keyof typeof durations];
    const createdBefore = now.getTime() / 1000;
    return { createdAfter: createdBefore - rollingSeconds, createdBefore, rollingSeconds, timezone };
  }
  let start = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  let end = new Date(start);
  switch (period.preset) {
    case "today": end = new Date(now.getFullYear(), now.getMonth(), now.getDate() + 1); break;
    case "yesterday": start = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 1); break;
    case "this_week":
    case "last_week":
      start = new Date(now.getFullYear(), now.getMonth(), now.getDate() - (now.getDay() + 6) % 7 - (period.preset === "last_week" ? 7 : 0));
      end = new Date(start.getFullYear(), start.getMonth(), start.getDate() + 7); break;
    case "this_month":
    case "last_month":
      start = new Date(now.getFullYear(), now.getMonth() - (period.preset === "last_month" ? 1 : 0), 1);
      end = new Date(start.getFullYear(), start.getMonth() + 1, 1); break;
    case "custom": {
      start = customDate(period, "start");
      end = customDate(period, "end");
      // A saved date without a clock includes the whole last civil day.
      if (period.endInstant === undefined && !period.endTime) end = new Date(end.getFullYear(), end.getMonth(), end.getDate() + 1);
      const createdAfter = period.startInstant ?? start.getTime() / 1000;
      const createdBefore = period.endInstant ?? end.getTime() / 1000;
      if (createdAfter < 0 || !(createdBefore > createdAfter)) throw new Error("invalid_period");
      return { createdAfter, createdBefore, timezone };
    }
  }
  if (!Number.isFinite(start.getTime()) || start.getTime() < 0 || end <= start) throw new Error("invalid_period");
  return { createdAfter: start.getTime() / 1000, createdBefore: end.getTime() / 1000, timezone };
}
