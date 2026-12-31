import { useCallback, useLayoutEffect, useRef, useState } from "react";
import { listNotifications, type ReadableNotification } from "../../util/api";
import { activeTimeRange, isLivePeriod } from "../../util/notificationPeriod";
import type { NotificationsFilter } from "../screens/MainScreen";
import { withoutEphemeralImage } from "./ephemeralImage";
import { notificationSelection } from "./useNotificationReadStatus";

type Cursor = { side: "earlier" | "later"; before?: number };
type State = {
  items: ReadableNotification[];
  loading: boolean;
  started: boolean;
  failed: boolean;
  next?: Cursor;
};
const empty: State = { items: [], loading: false, started: false, failed: false };
const pageSize = 24;

function distinct(items: ReadableNotification[]) {
  const ids = new Set<string>();
  return items.filter(item => !ids.has(item.id) && ids.add(item.id));
}

// The second list owns its cursor. Its pages never enter the period count,
// the selection for bulk reading or the overlays of the current scene.
export function useOutsideNotifications(
  filter: NotificationsFilter,
  revision: number,
  historyEndpoint: (filter: NotificationsFilter) => string | undefined,
) {
  const [state, setState] = useState<State>(empty);
  const request = useRef<AbortController | null>(null);
  const reset = useCallback(() => {
    request.current?.abort();
    request.current = null;
    setState(empty);
  }, []);
  useLayoutEffect(() => {
    reset();
    return () => { request.current?.abort(); };
  }, [filter, revision, reset]);

  const markViewed = useCallback((ids: ReadonlySet<string>) => {
    setState(previous => {
      if (!previous.items.some(item => ids.has(item.id) && !item.viewed)) return previous;
      return { ...previous, items: previous.items.map(item => ids.has(item.id) ? { ...item, viewed: true } : item) };
    });
  }, []);

  const expired = useCallback((items: ReadableNotification[]) => {
    // New expirations precede an already loaded page. Before the first fetch,
    // the server itself will include them in the rolling cutoff.
    setState(previous => !previous.started || !items.length ? previous : {
      ...previous, items: distinct([...items, ...previous.items]),
    });
  }, []);

  const load = useCallback(async () => {
    const range = activeTimeRange(filter.timeRange);
    if (!range || request.current || (state.started && !state.next && !state.failed)) return;
    const controller = new AbortController();
    request.current = controller;
    setState(previous => ({ ...previous, started: true, loading: true, failed: false }));
    try {
      // A closed investigation has two disjoint complements. Page newer
      // results first and continue with earlier ones in descending order.
      let next: Cursor | undefined = state.next ?? { side: isLivePeriod(filter.period) ? "earlier" : "later" };
      const batch: ReadableNotification[] = [];
      while (next && batch.length < pageSize) {
        const later: boolean = next.side === "later";
        const page = await listNotifications({
          ...notificationSelection(filter),
          createdAfter: later ? range.createdBefore : undefined,
          createdBefore: later ? undefined : range.createdAfter,
          before: next.before, limit: pageSize - batch.length, semantic: filter.semantic,
          historyEndpoint: historyEndpoint(filter), signal: controller.signal,
        });
        if (controller.signal.aborted) return;
        const found = page.notifications.filter(item => {
          const ts = Date.parse(item.createdAt ?? "") / 1000;
          return later ? ts >= range.createdBefore : ts < range.createdAfter;
        });
        batch.push(...found.map(withoutEphemeralImage));
        if (page.next_cursor != null && page.next_cursor !== next.before && found.length) {
          next = { side: next.side, before: page.next_cursor };
          break;
        }
        next = later && range.createdAfter > 0 ? { side: "earlier" } : undefined;
      }
      setState(previous => ({ ...previous, loading: false, next, items: distinct([...previous.items, ...batch]) }));
    } catch {
      if (!controller.signal.aborted) setState(previous => ({ ...previous, loading: false, failed: true }));
    } finally {
      if (request.current === controller) request.current = null;
    }
  }, [filter, historyEndpoint, state.next, state.started, state.failed]);

  return { ...state, load, reset, expired, markViewed };
}

export type OutsideNotifications = ReturnType<typeof useOutsideNotifications>;
