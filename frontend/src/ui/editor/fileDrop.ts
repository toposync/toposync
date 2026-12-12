import { useLayoutEffect, useMemo } from "react";
import type { EditorFileDropEvent, FileDropHandler, FileDropHandlerContext } from "@toposync/plugin-api";

import { reportFileDrop } from "./FileDropNotice";

export function useEditorFileSession(compositionId: string, generation: number, transitionPending: boolean) {
  // The same space may be reopened before an old handler settles. Never revive the old context.
  const session = useMemo<{ signal?: AbortSignal }>(() => ({}), [compositionId, generation, transitionPending]);
  useLayoutEffect(() => {
    if (transitionPending) return;
    const controller = new AbortController();
    session.signal = controller.signal;
    return () => controller.abort();
  }, [session, transitionPending]);
  return session;
}

export async function dispatchFileDrop(
  handlers: FileDropHandler[],
  event: EditorFileDropEvent,
  context: FileDropHandlerContext & { signal: AbortSignal },
): Promise<void> {
  const { signal } = context;
  if (signal.aborted || !handlers.length) return;

  reportFileDrop("processing");
  const finish = () => reportFileDrop("finished");
  signal.addEventListener("abort", finish, { once: true });
  try {
    for (const handler of handlers) {
      if (signal.aborted) return;
      if (handler.canHandle && !handler.canHandle(event)) continue;
      let active = true;
      let created = false;
      try {
        const handled = await handler.handle({
          ...context,
          createElement(type, init) {
            if (!active || signal.aborted) return null;
            const id = context.createElement(type, init);
            if (id !== null) created = true;
            return id;
          },
          openEditor(id) {
            if (active && !signal.aborted) context.openEditor(id);
          },
        }, event);
        // A handler must decline before applying any change.
        if (handled !== false || created) return;
      } finally {
        active = false;
      }
    }
  } catch {
    if (!signal.aborted) reportFileDrop("failed");
  } finally {
    signal.removeEventListener("abort", finish);
    if (!signal.aborted) finish();
  }
}
