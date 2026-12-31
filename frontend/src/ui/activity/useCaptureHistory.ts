import { useCallback, useEffect, useRef, useState } from "react";
import { captureId, listCaptures, type CapturePage, type CaptureQuery } from "../../util/captures";
import { activeTimeRange, type NotificationTimeRange } from "../../util/notificationPeriod";

export type CaptureSnapshot = { page: CapturePage; first: CapturePage; range?: NotificationTimeRange };
type Failure = "denied" | "load" | "more";

function mergePage(previous: CapturePage, page: CapturePage): CapturePage {
  const markers = new Set(previous.markers.map(captureId));
  const groups = new Set(previous.groups.map(group => group.id));
  return {
    ...previous,
    partial: previous.partial || page.partial,
    markers: previous.markers.concat(page.markers.filter(marker => !markers.has(captureId(marker)))),
    groups: previous.groups.concat(page.groups.filter(group => !groups.has(group.id))),
    next_cursor: page.next_cursor,
  };
}

function changed(a: CapturePage, b: CapturePage): boolean {
  return a.total !== b.total || a.group_count !== b.group_count || a.partial !== b.partial ||
    JSON.stringify(a.markers) !== JSON.stringify(b.markers) || JSON.stringify(a.groups) !== JSON.stringify(b.groups);
}

function entryCount(page: CapturePage) {
  return page.markers.length + page.groups.length;
}

function sameOrder(a: CapturePage, b: CapturePage) {
  return a.markers.length === b.markers.length && a.groups.length === b.groups.length &&
    a.markers.every((item, i) => captureId(item) === captureId(b.markers[i])) &&
    a.groups.every((group, i) => group.id === b.groups[i].id);
}

type Operation = "initial" | "more" | "poll" | "resume" | "refresh";

// A page cursor belongs to a fixed window. Never apply it to a newer rolling interval.
export function useCaptureHistory(
  query: CaptureQuery, timeRange: NotificationTimeRange | undefined, live: boolean,
  restore?: CaptureSnapshot, refreshRevision?: number,
) {
  const [snapshot, setSnapshot] = useState<CaptureSnapshot>();
  const [pending, setPending] = useState<CaptureSnapshot>();
  const [failure, setFailure] = useState<Failure>();
  const [busy, setBusy] = useState(false);
  const hold = useRef(false);
  const request = useRef<{ controller: AbortController; background: boolean }>();
  const installed = useRef<CaptureSnapshot>();
  const saved = useRef(restore);
  const install = useCallback((next: CaptureSnapshot) => {
    installed.current = next;
    setSnapshot(next);
    setPending(undefined);
    setFailure(undefined);
  }, []);
  const load = useCallback(async (operation: Operation) => {
    const background = operation === "poll" || operation === "resume";
    const current = installed.current;
    const append = operation === "more";
    if (append && !current?.page.next_cursor) return;
    if (request.current) {
      // Foreground navigation takes priority, even if the poll would return unchanged data.
      if (operation !== "refresh" && (background || !request.current.background)) return;
      request.current.controller.abort();
    }
    const controller = new AbortController();
    request.current = { controller, background };
    if (!background) { setBusy(true); setFailure(undefined); }
    const previous = saved.current ?? current;
    const range = append || saved.current ? previous?.range : live ? activeTimeRange(timeRange) : timeRange;
    const limit = query.limit ?? (query.mode === "groups" ? 32 : query.mode === "spatial" ? 200 : 60);
    const fetchPage = (cursor?: string | null, size = limit) => listCaptures({
      ...query, createdAfter: range?.createdAfter, createdBefore: range?.createdBefore,
      cursor, limit: size, signal: controller.signal,
    });
    try {
      const first = await fetchPage(append ? current?.page.next_cursor : undefined);
      if (controller.signal.aborted) return;
      if (append && current) {
        const next = { ...current, page: mergePage(current.page, first) };
        installed.current = next;
        setSnapshot(next);
        return;
      }
      // Links and permissions on a later page can change without altering the first.
      // Rebuild the loaded prefix on return or explicit refresh, never on every timer tick.
      let page = first;
      const depth = previous && operation !== "poll" ? entryCount(previous.page) : 0;
      while (page.next_cursor && entryCount(page) < depth) {
        const next = await fetchPage(page.next_cursor, Math.min(200, depth - entryCount(page)));
        if (controller.signal.aborted) return;
        const merged = mergePage(page, next);
        if (entryCount(merged) === entryCount(page) || next.next_cursor === page.next_cursor) throw new Error("Invalid capture pagination");
        page = merged;
      }
      const next = { page, first, range };
      if (background && current) {
        const polling = operation === "poll";
        if (!changed(polling ? current.first : current.page, page)) {
          setPending(undefined);
        } else if (hold.current && (polling || !sameOrder(current.page, page))) {
          setPending(next);
        } else {
          install(next);
        }
        setFailure(old => old === "load" ? undefined : old);
      } else {
        install(next);
        saved.current = undefined;
      }
    } catch (error) {
      if (controller.signal.aborted) return;
      const status = error instanceof Error && "status" in error ? error.status : null;
      if (status === 401 || status === 403) {
        installed.current = undefined;
        saved.current = undefined;
        setSnapshot(undefined);
        setPending(undefined);
        setFailure("denied");
      } else {
        setFailure(append ? "more" : "load");
      }
    } finally {
      if (request.current?.controller === controller) {
        request.current = undefined;
        setBusy(false);
      }
    }
  }, [install, query, timeRange, live]);

  useEffect(() => {
    void load("initial");
    const resume = () => { if (!document.hidden) void load("resume"); };
    const timer = live ? window.setInterval(() => { if (!document.hidden) void load("poll"); }, 15000) : undefined;
    document.addEventListener("visibilitychange", resume);
    return () => {
      request.current?.controller.abort();
      request.current = undefined;
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", resume);
    };
  }, [load, live]);

  const revision = useRef(refreshRevision);
  useEffect(() => {
    if (revision.current === refreshRevision) return;
    revision.current = refreshRevision;
    void load("refresh");
  }, [refreshRevision, load]);

  return {
    snapshot, pending, busy, failure, hold,
    newer: () => {
      if (!pending) return;
      request.current?.controller.abort();
      request.current = undefined;
      setBusy(false);
      install(pending);
    },
    more: () => void load("more"),
    retry: () => void load(failure === "more" ? "more" : "refresh"),
  };
}
