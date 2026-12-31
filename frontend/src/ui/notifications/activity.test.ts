declare const require: (name: string) => any;
import type { Notification } from "@toposync/plugin-api";
import { activeTimeRange, defaultNotificationPeriod, isLivePeriod, periodFromSeconds, resolveNotificationPeriod } from "../../util/notificationPeriod";
import { captureBins, captureTone } from "../screens/pipelines/telemetryScale";
import { notificationLines } from "./notificationGroups";

const test = require("node:test");
const assert = require("node:assert/strict");

test("the default hour slides and a zoomed range stays fixed with millisecond boundaries", () => {
  const now = Date.parse("2026-12-16T14:00:00.125Z");
  const range = resolveNotificationPeriod(defaultNotificationPeriod(), new Date(now))!;
  assert.equal(range.createdBefore - range.createdAfter, 3600);
  const later = activeTimeRange(range, now + 123000)!;
  assert.equal(later.createdAfter, range.createdAfter + 123);
  const zoom = periodFromSeconds(later.createdAfter, later.createdBefore);
  assert.equal(isLivePeriod(zoom), false);
  const fixed = resolveNotificationPeriod(zoom)!;
  assert.equal(fixed.createdAfter, later.createdAfter);
  assert.equal(activeTimeRange(fixed, now + 999000)?.createdBefore, later.createdBefore);
  assert.equal(resolveNotificationPeriod({ preset: "all" }), undefined);
});

test("an end date without a clock includes its whole civil day, including timezone changes", () => {
  const { env } = require("node:process");
  const old = env.TZ;
  try {
    env.TZ = "America/New_York";
    const spring = { preset: "custom" as const, start: "2026-03-08", end: "2026-03-08" };
    const autumn = { ...spring, start: "2026-11-01", end: "2026-11-01" };
    for (const [day, hours] of [[spring, 23], [autumn, 25]] as const) {
      const full = resolveNotificationPeriod(day)!;
      assert.equal(full.createdBefore - full.createdAfter, hours * 3600);
      const hour = resolveNotificationPeriod({ ...day, startTime: "12:00", endTime: "13:00" })!;
      assert.equal(hour.createdBefore - hour.createdAfter, 3600);
    }
    for (const startTime of ["02:30", "24:00", "12:60", "13:00", "14:30"]) {
      assert.throws(() => resolveNotificationPeriod({ ...spring, startTime, endTime: "13:00" }), /invalid_period/);
    }
  } finally {
    if (old === undefined) delete env.TZ;
    else env.TZ = old;
  }
});

test("only matching origin, type, camera, category, priority and minute fold together", () => {
  const base = {
    id: "1", type: "pipelines.event", title: "Gate", priority: "medium", createdAt: "2026-12-16T12:00:01Z",
    payload: { pipeline_name: "outside", data: { camera_id: "gate" }, subject: { category: "bicycle" } },
  } satisfies Notification;
  const next = { ...base, id: "2", createdAt: "2026-12-16T12:00:59Z" };
  const folded = notificationLines([next, base]);
  assert.equal(folded.length, 1);
  assert.deepEqual(folded[0].items.map(item => item.id), ["2", "1"]);
  for (const change of [
    { payload: { ...next.payload, pipeline_name: "inside" } },
    { payload: { ...next.payload, data: { camera_id: "other" } } },
    { payload: { ...next.payload, subject: { category: "person" } } },
    { type: "pipelines.tracking" }, { priority: "low" as const }, { createdAt: "2026-12-16T12:01:00Z" },
  ]) assert.equal(notificationLines([base, { ...next, ...change }]).length, 2);
  const alerts = [base, next].map(item => ({ ...item, priority: "high" as const }));
  assert.equal(notificationLines(alerts).length, 2);
  assert.equal(notificationLines(alerts.map(item => ({ ...item, viewed: true }))).length, 1);
});

test("zero bins keep their place on the axis and volume alone sets the marker shade", () => {
  const bins = captureBins([1, 0, 2, 999], { start: 100, end: 160 });
  assert.deepEqual(bins.map(item => [item.start, item.end]), [[100,115], [130,145], [145,160]]);
  const tones = bins.map(item => captureTone(item.count, 1, 999).backgroundColor);
  assert.equal(new Set(tones).size, 3);
  assert.equal(captureTone(1,1,1).backgroundColor, captureTone(17,17,17).backgroundColor);
});
