import { useEffect, useRef, useState } from "react";
import {
  agentBaseUrl, agentKitId, createAgentRequestId, downloadAgentKit, listAgents, revokeAgent,
  type AgentAccess, type AgentRequest,
} from "../../util/agentAccess";

type Operation = "issue" | "revoke";
type Attempt = { id: string; request?: AgentRequest; conflict?: boolean; checked?: boolean; seen?: boolean };
type Receipt = {
  id: string;
  kind: "downloaded" | "present" | "unknown" | "retry" | "check" | "used" | "absent";
};
type Removal = { id: string; kind: "revoked" | "absent" | "unknown" | "failed" };
type Task = "issue" | "revoke" | "check" | "refresh";
type Field = "label" | "ttl_days" | "base_url";

// A tab can have one unfinished issuance and a revocation of that same kit.
// Keep only public identifiers across reloads. Drafts stay in the component.
const inMemory = new Map<string, string>();
function storageKey(scope: string, operation: Operation) {
  return `toposync.agent.${operation}:${scope}`;
}

function pending(scope: string, operation: Operation): string | null {
  const key = storageKey(scope, operation);
  let id = inMemory.get(key);
  try { id ??= window.sessionStorage.getItem(key) ?? undefined; } catch { /* Storage may be blocked. */ }
  return id && /^[a-f0-9]{32}$/.test(id) ? id : null;
}

function track(scope: string, operation: Operation, id: string | null) {
  const key = storageKey(scope, operation);
  try {
    if (id) window.sessionStorage.setItem(key, id);
    else window.sessionStorage.removeItem(key);
    inMemory.delete(key);
  } catch {
    if (id) inMemory.set(key, id);
    else inMemory.delete(key);
  }
}

export function agentSession(mode: string, ownerId: string): string | null {
  if (!ownerId || typeof window === "undefined") return null;
  const base = agentBaseUrl(mode);
  return base ? JSON.stringify([base, ownerId]) : null;
}

export function hasPendingAgent(scope: string | null): boolean {
  return !!scope && !!(pending(scope, "issue") || pending(scope, "revoke"));
}

export function hasVolatileAgent(scope: string | null): boolean {
  return !!scope && (inMemory.has(storageKey(scope, "issue")) || inMemory.has(storageKey(scope, "revoke")));
}

export function clearAgentSession(scope: string | null) {
  if (!scope) return;
  track(scope, "issue", null);
  track(scope, "revoke", null);
}

function statusOf(error: unknown) {
  return error instanceof Error && "status" in error ? error.status : null;
}

export function useAgentRecovery(scope: string, active: boolean, resetForm: () => void) {
  const [agents, setAgents] = useState<AgentAccess[] | null>(null);
  const [opening, setOpening] = useState(true);
  const [listFailed, setListFailed] = useState(false);
  const [blocked, setBlocked] = useState<"signin" | "unavailable" | null>(null);
  const [task, setTask] = useState<Task | null>(null);
  const [receipt, setReceipt] = useState<Receipt | null>(null);
  const [removal, setRemoval] = useState<Removal | null>(null);
  const [revoking, setRevoking] = useState<string | null>(null);
  const [updated, setUpdated] = useState(false);
  const [issueError, setIssueError] = useState<Field | "random" | null>(null);
  const [focus, setFocus] = useState<{ id: string } | null>(null);
  const [restored] = useState(() => pending(scope, "issue"));
  const attempt = useRef<Attempt | null>(restored ? { id: restored } : null);
  const current = useRef<AbortController | null>(null);
  const volatile = hasVolatileAgent(scope);

  useEffect(() => {
    if (!volatile) return;
    function warn(event: BeforeUnloadEvent) {
      event.preventDefault();
      event.returnValue = true;
    }
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [volatile]);

  useEffect(() => {
    if (!active || task || !focus) return;
    const element = document.getElementById(blocked ? "agentBlocked" : focus.id);
    element?.focus({ preventScroll: true });
    (element?.closest(".agentOutcome, .agentRow") ?? element)?.scrollIntoView({ block: "center" });
    setFocus(null);
  }, [active, blocked, task, focus]);

  function start(task: Task) {
    if (current.current || blocked) return null;
    const controller = new AbortController();
    current.current = controller;
    setTask(task);
    setUpdated(false);
    return controller.signal;
  }

  function finish(signal: AbortSignal) {
    if (signal.aborted) return;
    current.current = null;
    setTask(null);
    setRevoking(null);
  }

  function deny(error: unknown) {
    const status = statusOf(error);
    if (status !== 401 && status !== 403) return false;
    setBlocked(status === 401 ? "signin" : "unavailable");
    setFocus({ id: "agentBlocked" });
    return true;
  }

  function clearAttempt() {
    attempt.current = null;
    track(scope, "issue", null);
  }

  function removed(id: string, kind: "revoked" | "absent") {
    track(scope, "revoke", null);
    if (attempt.current?.id === id) clearAttempt();
    setReceipt(previous => previous?.id === id ? null : previous);
    setRemoval({ id, kind });
    setFocus({ id: "agentNotice" });
  }

  function reconcileIssue(item: Attempt, list: AgentAccess[], explicit: boolean) {
    if (list.some(agent => agent.id === item.id)) {
      item.seen = true;
      setReceipt({ id: item.id, kind: "present" });
    } else if (item.seen || item.conflict || (!item.request && item.checked && explicit)) {
      clearAttempt();
      setReceipt({ id: item.id, kind: item.conflict && !item.seen ? "used" : "absent" });
    } else {
      item.checked = true;
      setReceipt({ id: item.id, kind: item.request ? "retry" : "check" });
    }
    setFocus({ id: "agentReceipt" });
  }

  // The same list read reconciles all ambiguous results. Only a successful
  // response can establish absence. Neither mutation is retried implicitly.
  async function synchronize(signal: AbortSignal, reason: "open" | "refresh" | "issue" | "revoke") {
    const issuing = attempt.current;
    const deleting = pending(scope, "revoke");
    const wasChecking = !!(issuing || deleting);
    if (wasChecking) setTask("check");
    setListFailed(false);
    try {
      const list = await listAgents(signal);
      if (signal.aborted) return;
      setAgents(list);
      if (issuing) reconcileIssue(issuing, list, reason === "refresh");
      if (deleting) {
        if (list.some(agent => agent.id === deleting)) {
          track(scope, "revoke", null);
          setRemoval({ id: deleting, kind: "failed" });
          setFocus({ id: "agentRowError" });
        } else removed(deleting, "absent");
      } else if (reason === "refresh" && !issuing) {
        setRemoval(null);
        setUpdated(true);
        setFocus({ id: "agentNotice" });
      }
      if (!issuing && !deleting && reason !== "issue" &&
        receipt?.kind === "downloaded" && !list.some(agent => agent.id === receipt.id)) {
        setReceipt({ id: receipt.id, kind: "absent" });
        setFocus({ id: "agentReceipt" });
      }
    } catch (error) {
      if (signal.aborted || deny(error)) return;
      setListFailed(true);
      if (issuing) setReceipt({ id: issuing.id, kind: "unknown" });
      if (deleting) setRemoval({ id: deleting, kind: "unknown" });
      if (deleting && agents?.some(agent => agent.id === deleting)) setFocus({ id: "agentRowError" });
      else if (issuing || reason === "issue") setFocus({ id: "agentReceipt" });
      else setFocus({ id: "agentListError" });
    }
  }

  async function refresh(reason: "open" | "refresh" = "refresh") {
    const signal = start("refresh");
    if (!signal) return;
    try { await synchronize(signal, reason); }
    finally { finish(signal); }
  }

  useEffect(() => {
    if (active) void refresh("open");
    setOpening(!active);
  }, [active]);
  useEffect(() => () => {
    current.current?.abort();
    current.current = null;
  }, []);

  async function issue(values?: Omit<AgentRequest, "request_id">) {
    if (values ? attempt.current : !attempt.current?.request) return;
    const signal = start("issue");
    if (!signal) return;
    setIssueError(null);
    setReceipt(null);
    setRemoval(null);
    try {
      if (values) {
        try {
          const request = { ...values, request_id: createAgentRequestId() };
          attempt.current = { id: agentKitId(request.request_id), request };
        } catch {
          setIssueError("random");
          setFocus({ id: "agentFormError" });
          return;
        }
      }
      const item = attempt.current;
      if (!item?.request) return;
      track(scope, "issue", item.id);
      try {
        await downloadAgentKit(item.request, signal);
        if (signal.aborted) return;
        clearAttempt();
        resetForm();
        setReceipt({ id: item.id, kind: "downloaded" });
        setFocus({ id: "agentReceipt" });
      } catch (error) {
        if (signal.aborted) return;
        if (deny(error)) {
          clearAttempt();
          return;
        }
        const status = statusOf(error);
        if (status === 400 || status === 422) {
          clearAttempt();
          const field = error instanceof Error && "field" in error ? error.field : null;
          const target = field === "base_url" || field === "ttl_days" ? field : "label";
          setIssueError(target);
          setFocus({ id: "agent-" + target });
          return;
        }
        item.conflict = status === 409;
      }
      await synchronize(signal, "issue");
    } finally { finish(signal); }
  }

  async function revoke(id: string) {
    const signal = start("revoke");
    if (!signal) return;
    setRemoval(null);
    setRevoking(id);
    track(scope, "revoke", id);
    try {
      await revokeAgent(id, signal);
      if (signal.aborted) return;
      setAgents(previous => previous?.filter(agent => agent.id !== id) ?? null);
      removed(id, "revoked");
    } catch (error) {
      if (signal.aborted) return;
      if (deny(error)) {
        track(scope, "revoke", null);
        return;
      }
      await synchronize(signal, "revoke");
    } finally { finish(signal); }
  }

  return {
    agents, task, blocked, receipt, removal, updated, revoking, issueError, listFailed, volatile, opening,
    pendingIssue: !!attempt.current,
    clearError: () => setIssueError(null),
    issue, revoke, refresh,
  };
}
