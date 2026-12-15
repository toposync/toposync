import {
  activateComposition, createComposition, deleteComposition, getComposition, listCompositions,
  patchCompositionMeta, putComposition, renameComposition,
  type Composition, type CompositionSummary, type CompositionsIndex,
} from "../util/api";

type SaveState = "saved" | "dirty" | "saving" | "failed" | "newer" | "uncertain";
type Snapshot = {
  composition: Composition;
  compositions: CompositionSummary[];
  generation: number;
  revision: number;
  transitionPending: boolean;
  saveState: SaveState;
};

export class CompositionSaveError extends Error {
  constructor(readonly reason: "failed" | "newer" | "uncertain") {
    super(reason);
  }
}

export class FirstSpaceConflict extends Error {}

export function compositionErrorKey(error: unknown, fallback: string): string {
  if (error instanceof FirstSpaceConflict) return "core.ui.settings.compositions.first_conflict";
  return error instanceof CompositionSaveError ? "core.compositions.save." + error.reason : fallback;
}

function withSummary(items: CompositionSummary[], { id, name, meta }: Composition): CompositionSummary[] {
  const summary = { id, name, default_name_key: typeof meta?.default_name_key === "string" ? meta.default_name_key : null };
  return items.some(item => item.id === id)
    ? items.map(item => item.id === id ? summary : item)
    : [...items, summary];
}

// Space labels are managed separately and must survive undo and redo in the drawing.
function withLabel(draft: Composition, source: Composition): Composition {
  const meta = { ...draft.meta };
  if (source.meta?.default_name_key) meta.default_name_key = source.meta.default_name_key;
  else delete meta.default_name_key;
  return { ...draft, name: source.name, meta };
}

type Switch = { kind: "activate" | "delete"; id: string } | { kind: "create"; id: string; name: string };

const SAVE_DEBOUNCE_MS = 400;

/** One session per mounted host. All callers, including autosave, use the same serial queue. */
export class CompositionSession {
  private state: Snapshot;
  private listeners = new Set<() => void>();
  private queue = Promise.resolve();
  private timer?: number;
  private confirmed = 0;
  private saving?: { revision: number; promise: Promise<void> };
  private uncertain?: Switch;
  private pendingCreation?: { name: string; id: string };
  private unconfirmedFirstSpace?: { name: string; id: string };
  private connected = true;

  constructor(initial: Composition) {
    this.state = {
      composition: initial, compositions: [], generation: 0, revision: 0,
      transitionPending: false, saveState: "saved",
    };
  }

  get current() { return this.state.composition; }
  getSnapshot = () => this.state;
  getComposition = () => this.current;
  subscribe = (listener: () => void) => {
    this.listeners.add(listener);
    return () => { this.listeners.delete(listener); };
  };

  connect = () => {
    this.connected = true;
    return () => {
      this.connected = false;
      this.stopTimer();
    };
  };

  private publish(change: Partial<Snapshot>) {
    this.state = { ...this.state, ...change };
    for (const notify of this.listeners) notify();
  }

  private stopTimer() {
    window.clearTimeout(this.timer);
    this.timer = undefined;
  }

  accept(composition: Composition, compositions = this.state.compositions) {
    this.stopTimer();
    this.uncertain = undefined;
    this.pendingCreation = undefined;
    this.unconfirmedFirstSpace = undefined;
    this.confirmed = this.state.revision + 1;
    this.publish({
      generation: this.state.generation + 1, revision: this.confirmed,
      composition, compositions: withSummary(compositions, composition), saveState: "saved",
    });
  }

  canEdit(generation: number) {
    return this.connected && generation === this.state.generation && !this.state.transitionPending && !this.uncertain;
  }

  restore(snapshot: Composition) {
    this.edit(withLabel(snapshot, this.current));
  }

  edit(composition: Composition) {
    if (composition.id !== this.current.id || !this.canEdit(this.state.generation)) return;
    this.publish({ composition, revision: this.state.revision + 1, saveState: "dirty" });
    this.stopTimer();
    this.timer = window.setTimeout(this.retrySave, SAVE_DEBOUNCE_MS);
  }

  // The error is already exposed to the user in saveState. Explicit callers receive the rejection.
  retrySave = () => { void this.confirm().catch(() => undefined); };

  private enqueue<T>(operation: () => Promise<T>): Promise<T> {
    const { generation } = this.state;
    const task = this.queue.then(() => {
      if (!this.connected || this.state.generation !== generation) throw new CompositionSaveError("newer");
      return operation();
    });
    // A failed operation rejects its caller, but does not poison future retries.
    this.queue = task.then(() => undefined, () => undefined);
    return task;
  }

  private ensureCurrent(revision: number) {
    if (revision !== this.state.revision || !this.connected) throw new CompositionSaveError("newer");
  }

  confirm = (): Promise<void> => {
    this.stopTimer();
    const { revision } = this.state;
    if (this.saving?.revision === revision) return this.saving.promise;
    const promise = this.enqueue(async () => {
      this.ensureCurrent(revision);
      if (this.uncertain) throw new CompositionSaveError("uncertain");
      if (this.confirmed === revision) return;
      this.publish({ saveState: "saving" });
      try {
        // Resolve the draft here so metadata confirmed by a preceding PATCH is included.
        if (!this.state.generation) throw new CompositionSaveError("failed");
        await putComposition(this.current);
      } catch {
        this.publish({ saveState: "failed" });
        throw new CompositionSaveError("failed");
      }
      this.confirmed = revision;
      if (revision !== this.state.revision) {
        this.publish({ saveState: "newer" });
        throw new CompositionSaveError("newer");
      }
      this.publish({ saveState: "saved" });
    });
    this.saving = { revision, promise };
    const clear = () => { if (this.saving?.promise === promise) this.saving = undefined; };
    void promise.then(clear, clear);
    return promise;
  };

  /** Capture the revision at the gesture, not after waiting for the last PUT. */
  private afterSave<T>(operation: () => Promise<T>): Promise<T> {
    const { revision } = this.state;
    const saved = this.confirm();
    return this.enqueue(async () => {
      await saved;
      this.ensureCurrent(revision);
      return operation();
    });
  }

  refresh = async () => {
    const { generation, compositions } = this.state;
    const index = await listCompositions();
    if (this.connected && generation === this.state.generation && compositions === this.state.compositions) {
      this.publish({ compositions: index.compositions });
    }
  };

  /** A partial response never confirms other changes, even if an edit arrived during the request. */
  patchPosition = (georeference: unknown, expected: unknown, record: (before: Composition) => void) =>
    this.enqueue(async () => {
      if (this.uncertain) throw new CompositionSaveError("uncertain");
      await patchCompositionMeta(this.current.id, { georeference }, { georeference: expected ?? null });
      if (!this.connected) throw new CompositionSaveError("newer");
      record(this.current);
      this.publish({ composition: { ...this.current, meta: { ...this.current.meta, georeference } } });
    });

  rename = (id: string, name: string) => this.afterSave(async () => {
    const updated = await renameComposition(id, name);
    const compositions = withSummary(this.state.compositions, updated);
    this.publish({
      compositions,
      composition: id === this.current.id ? withLabel(this.current, updated) : this.current,
    });
    return updated;
  });

  private async readFirstSpace(): Promise<Composition | null> {
    const attempted = this.unconfirmedFirstSpace;
    if (!attempted) return null;
    const index = await listCompositions();
    if (index.first_space_pending) {
      this.unconfirmedFirstSpace = undefined;
      return null;
    }
    const active = await getComposition();
    if (index.active_composition_id !== active.id) throw new Error("inconsistent_index");
    this.accept(active, index.compositions);
    if (active.id !== attempted.id || active.name !== attempted.name) throw new FirstSpaceConflict();
    return active;
  }

  createFirst = (name: string) => this.afterSave(async () => {
    this.publish({ transitionPending: true });
    try {
      // A previous PATCH may have committed while the client was offline.
      const confirmed = await this.readFirstSpace();
      if (confirmed) {
        if (confirmed.name !== name) throw new FirstSpaceConflict();
        return confirmed;
      }
      const { id } = this.current;
      this.unconfirmedFirstSpace = { id, name };
      try {
        const space = await renameComposition(id, name, true);
        this.accept(space);
        return space;
      } catch (error) {
        const status = (error as { status?: number })?.status;
        if (!status || status >= 500 || status === 409) {
          const result = await this.readFirstSpace();
          if (result) return result;
        } else this.unconfirmedFirstSpace = undefined;
        throw error;
      }
    } finally {
      this.publish({ transitionPending: false });
    }
  });

  private async reconcile(operation: Switch): Promise<Composition> {
    let active: Composition;
    let index: CompositionsIndex;
    try {
      [active, index] = await Promise.all([getComposition(), listCompositions()]);
      if (index.active_composition_id !== active.id) throw new Error("inconsistent_index");
    } catch {
      this.uncertain = operation;
      this.publish({ saveState: "uncertain" });
      throw new CompositionSaveError("uncertain");
    }
    const applied = operation.kind === "delete"
      ? !index.compositions.some(item => item.id === operation.id)
      : active.id === operation.id;
    this.uncertain = undefined;
    if (active.id !== this.current.id) this.accept(active, index.compositions);
    else this.publish({ compositions: index.compositions, saveState: "saved" });
    if (!applied) throw new Error("composition_operation_not_confirmed");
    return active;
  }

  private change(operation: Switch): Promise<Composition> {
    const previous = this.uncertain;
    if (previous) {
      return this.enqueue(async () => {
        const result = await this.reconcile(previous);
        const same = previous.kind === "create" && operation.kind === "create"
          ? previous.name === operation.name
          : previous.kind === operation.kind && previous.id === operation.id;
        if (!same) throw new CompositionSaveError("newer");
        return result;
      });
    }
    return this.afterSave(async () => {
      this.publish({ transitionPending: true });
      try {
        if (operation.kind === "delete") {
          const result = await deleteComposition(operation.id);
          if (result.active_composition_id !== this.current.id) this.accept(result.active_composition, result.compositions);
          else this.publish({ compositions: result.compositions });
          return result.active_composition;
        }
        const next = operation.kind === "create"
          ? await createComposition(operation.name, operation.id)
          : await activateComposition(operation.id);
        this.accept(next);
        return next;
      } catch (error) {
        const status = (error as { status?: number })?.status;
        if (status === 400 && operation.kind === "create") return await this.reconcile(operation);
        if ((status && status < 500) || error instanceof CompositionSaveError) throw error;
        return await this.reconcile(operation);
      } finally {
        this.publish({ transitionPending: false });
      }
    });
  }

  activate = (id: string) => this.change({ kind: "activate", id });
  create = (name: string, id: string) => {
    // A timed-out request may still commit after the first verification. Reuse its identity on retry.
    if (this.pendingCreation?.name !== name) this.pendingCreation = { name, id };
    return this.change({ kind: "create", ...this.pendingCreation });
  };
  remove = async (id: string) => { await this.change({ kind: "delete", id }); };
  checkActive = () => {
    if (this.uncertain) void this.change(this.uncertain).catch(() => undefined);
  };
}
