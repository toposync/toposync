import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import {
  getNotificationsCount,
  markNotificationsViewed,
  NotificationSelectionChanged,
  type NotificationSelection,
  type NotificationsCount,
  type ReadableNotification,
} from "../../util/api";
import { activeTimeRange, isRollingPeriod } from "../../util/notificationPeriod";
import type { NotificationsFilter } from "../screens/MainScreen";
import { notificationPriority } from "./pipelinesNotifications";

type CountSnapshot = {
  filter: NotificationsFilter;
  selection: NotificationSelection;
  count: NotificationsCount;
  unsequenced: Set<string>;
};

export function notificationSelection(filter: NotificationsFilter): NotificationSelection {
  const range = activeTimeRange(filter.timeRange);
  return {
    priorities: filter.priorities,
    types: filter.types,
    dataFilter: filter.dataFilter,
    query: filter.query,
    automaticRuleId: filter.automaticRuleId,
    createdAfter: range?.createdAfter,
    createdBefore: range?.createdBefore,
  };
}

function loadedCount(items: ReadableNotification[]): NotificationsCount {
  const count: NotificationsCount = {
    total: items.length, unread_total: 0,
    by_priority: { low: 0, medium: 0, high: 0 },
    unread_by_priority: { low: 0, medium: 0, high: 0 },
  };
  for (const item of items) {
    const priority = notificationPriority(item);
    count.by_priority[priority]++;
    if (item.viewed === false) {
      count.unread_total++;
      count.unread_by_priority[priority]++;
    }
  }
  return count;
}

function collectUnreadIds(items: ReadableNotification[], snapshot: CountSnapshot, ids = new Set<string>()) {
  const { selection, count, unsequenced } = snapshot;
  for (const item of items) {
    if (item.viewed) continue;
    if (item.seq == null ? !unsequenced.has(item.id) : item.seq > (count.through_seq ?? 0)) continue;
    const created = Date.parse(item.createdAt ?? "") / 1000;
    if ((selection.createdAfter == null || created >= selection.createdAfter) &&
        (selection.createdBefore == null || created < selection.createdBefore)) ids.add(item.id);
  }
  return ids;
}

type Options = {
  enabled: boolean;
  filter: NotificationsFilter;
  items: ReadableNotification[];
  loadingPage: boolean;
  syncRevision: number;
  selectedDetailId: string | null;
  onViewed: (ids: ReadonlySet<string>) => void;
};

export function useNotificationReadStatus({ enabled, filter, items, loadingPage, syncRevision, selectedDetailId, onViewed }: Options) {
  const [snapshot, setSnapshot] = useState<CountSnapshot | null>(null);
  const [pending, setPending] = useState(false);
  const [failed, setFailed] = useState(false);
  const [changedFilter, setChangedFilter] = useState<NotificationsFilter | null>(null);
  const itemsRef = useRef(items);
  useLayoutEffect(() => { itemsRef.current = items; }, [items]);
  const generation = useRef(0);
  const schedule = useRef<(() => void) | null>(null);
  const pendingIds = useRef(new Set<string>());
  const bulkPending = useRef<{ snapshot: CountSnapshot; ids: Set<string> } | null>(null);
  const [confirmed, setConfirmed] = useState<CountSnapshot | null>(null);
  // The next page can arrive on either side of a successful bulk write.
  // Reconcile the overlap once, then trust subsequent server reads again.
  useLayoutEffect(() => {
    const write = bulkPending.current;
    if (enabled && write?.snapshot.filter === filter) {
      // A row on the extra page may expire into the other list before the response.
      collectUnreadIds(items, write.snapshot, write.ids);
    }
    if (!confirmed) return;
    if (enabled && confirmed.filter === filter) {
      const ids = collectUnreadIds(items, confirmed);
      if (ids.size) onViewed(ids);
      if (loadingPage) return;
    }
    setConfirmed(null);
  }, [confirmed, enabled, filter, items, loadingPage, onViewed]);
  // Extension and semantic searches own their matching rules. A literal filter must
  // never count or mark a broader selection on behalf of these providers.
  const supportsSelection = !filter.extension && !(filter.semantic && filter.query.trim());
  const refreshCount = useCallback(() => schedule.current?.(), []);
  const invalidateCount = useCallback(() => {
    generation.current++;
    setConfirmed(null);
    setSnapshot(null);
  }, []);
  useEffect(() => { setFailed(false); setChangedFilter(null); }, [filter]);
  useEffect(() => {
    if (!enabled || !supportsSelection) {
      setSnapshot(null);
      return;
    }
    const controller = new AbortController();
    let timer: number | undefined;
    let running = false;
    let requested = false;
    // Serialize count requests. Sustained SSE traffic must not keep cancelling
    // slow responses, but a changed filter invalidates the whole queue.
    function enqueue() {
      if (running) { requested = true; return; }
      if (timer === undefined) timer = window.setTimeout(read, 750);
    }
    async function read() {
      timer = undefined;
      running = true;
      requested = false;
      const request = generation.current;
      const selection = notificationSelection(filter);
      // Live inserts have no database sequence until the next list read.
      const unsequenced = new Set(itemsRef.current.filter(item => item.seq == null).map(item => item.id));
      try {
        const count = await getNotificationsCount({ ...selection, signal: controller.signal });
        if (!controller.signal.aborted && request === generation.current) {
          setSnapshot(count.through_seq == null ? null : { filter, selection, count, unsequenced });
        }
      } catch {
        if (!controller.signal.aborted && request === generation.current) setSnapshot(null);
      } finally {
        running = false;
        if (requested && !controller.signal.aborted) enqueue();
      }
    }
    schedule.current = enqueue;
    void read();
    return () => {
      controller.abort();
      window.clearTimeout(timer);
      schedule.current = null;
    };
  }, [enabled, filter, supportsSelection, syncRevision]);

  useEffect(() => {
    if (!enabled || !supportsSelection || !isRollingPeriod(filter.period)) return;
    // Counts can expire even when the oldest matching item is on an unloaded page.
    const refreshVisible = () => { if (!document.hidden) refreshCount(); };
    const timer = window.setInterval(refreshVisible, 30_000);
    document.addEventListener("visibilitychange", refreshVisible);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", refreshVisible);
    };
  }, [enabled, filter, supportsSelection, refreshCount]);

  const current = snapshot?.filter === filter ? snapshot : null;
  const count = useMemo(() => current?.count ?? loadedCount(items), [current, items]);
  useEffect(() => {
    if (!enabled || !selectedDetailId || pendingIds.current.has(selectedDetailId)) return;
    pendingIds.current.add(selectedDetailId);
    setFailed(false);
    void markNotificationsViewed({ notificationId: selectedDetailId })
      .then(() => {
        generation.current++;
        onViewed(new Set([selectedDetailId]));
        refreshCount();
      })
      .catch(() => setFailed(true))
      .finally(() => pendingIds.current.delete(selectedDetailId));
  }, [enabled, selectedDetailId, onViewed, refreshCount]);

  const canMark = Boolean(enabled && current?.count.through_seq && current.count.selection_revision && count.unread_total > 0);
  const markSelection = useCallback(() => {
    const throughSequence = current?.count.through_seq;
    const selectionRevision = current?.count.selection_revision;
    if (!canMark || !current || !throughSequence || !selectionRevision || bulkPending.current) return;
    setPending(true);
    setFailed(false);
    setChangedFilter(null);
    // The original instant and sequence travel together. A rolling window may
    // have moved or received more notices since this count was displayed.
    const ids = collectUnreadIds(items, current);
    bulkPending.current = { snapshot: current, ids };
    void markNotificationsViewed({ filter: current.selection, throughSequence, selectionRevision })
      .then(() => {
        generation.current++;
        setConfirmed(current);
        onViewed(ids);
        // Keep the full filtered total even when only one page is loaded.
        // A newer snapshot may include arrivals outside this write.
        setSnapshot(previous => previous !== current ? previous : {
          ...current,
          count: { ...current.count, unread_total: 0, unread_by_priority: { low: 0, medium: 0, high: 0 } },
        });
        refreshCount();
      })
      .catch(error => {
        if (!(error instanceof NotificationSelectionChanged)) {
          setFailed(true);
          return;
        }
        // Recount without replaying a write that the viewer never confirmed.
        generation.current++;
        setChangedFilter(current.filter);
        setSnapshot(previous => previous?.filter === current.filter ? null : previous);
        refreshCount();
      })
      .finally(() => { setPending(false); bulkPending.current = null; });
  }, [canMark, current, items, onViewed, refreshCount]);
  return { count, canMark, pending, failed, selectionChanged: changedFilter === filter, markSelection, refreshCount, invalidateCount };
}
