import type { Composition } from "../util/api";

const HISTORY_LIMIT = 120;

function push(stack: Composition[], value: Composition) {
  stack.push(value);
  if (stack.length > HISTORY_LIMIT) stack.shift();
}

/** One history per editor session. Grouped gestures retain only their initial snapshot. */
export class CompositionHistory {
  private past: Composition[] = [];
  private future: Composition[] = [];
  private depth = 0;
  private beforeGesture?: Composition;

  begin = () => { this.depth++; };

  end = () => {
    if (!this.depth) return;
    this.depth--;
    if (this.depth) return;
    if (this.beforeGesture) push(this.past, this.beforeGesture);
    this.beforeGesture = undefined;
  };

  record = (before: Composition) => {
    this.future.length = 0;
    if (this.depth) this.beforeGesture ??= before;
    else push(this.past, before);
  };

  move(direction: "undo" | "redo", current: Composition) {
    this.depth = 0;
    this.beforeGesture = undefined;
    const undo = direction === "undo";
    const next = (undo ? this.past : this.future).pop();
    if (!next || next.id !== current.id) return;
    push(undo ? this.future : this.past, current);
    return next;
  }
}
