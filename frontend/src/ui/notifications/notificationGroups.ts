import type { Notification } from "@toposync/plugin-api";
import { notificationPriority, notificationTitle } from "./pipelinesNotifications";

export type NotificationLine = { key: string; camera: string; items: Notification[] };

function record(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" ? value as Record<string, unknown> : {};
}

function label(value: unknown): string {
  return typeof value === "string" ? value.trim() : "";
}

// This is a reversible display fold. It never changes identity or read state.
export function notificationLines(notifications: (Notification & { viewed?: boolean })[]): NotificationLine[] {
  const lines = new Map<string, NotificationLine>();
  for (const notice of notifications) {
    const payload = record(notice.payload);
    const data = record(payload.data);
    const camera = label(data.camera_id) || label(payload.camera_id);
    const origin = label(payload.pipeline_name);
    const category = label(record(payload.subject).category) || label(record(data.subject).category);
    const minute = Math.floor(Date.parse(notice.createdAt ?? "") / 60000);
    const priority = notificationPriority(notice);
    const canFold = camera && origin && Number.isFinite(minute) && (priority !== "high" || notice.viewed === true);
    const key = canFold
      ? JSON.stringify([origin, camera, notice.type, category, notificationTitle(notice), priority, minute])
      : "notice:" + notice.id;
    const line = lines.get(key);
    if (line) line.items.push(notice);
    else lines.set(key, { key, camera: label(data.camera_name) || camera, items: [notice] });
  }
  return Array.from(lines.values());
}
