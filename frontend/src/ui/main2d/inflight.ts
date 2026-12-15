type Entry<T> = {
  controller: AbortController;
  promise: Promise<T>;
  subscribers: number;
};

export function createAbortError(): Error {
  return new DOMException("Aborted", "AbortError");
}

export function throwIfAborted(signal?: AbortSignal): void {
  if (signal?.aborted) throw createAbortError();
}

/** Share one render per key while at least one viewport still needs it. */
export class InflightRenders<T> {
  private readonly entries = new Map<string, Entry<T>>();

  async run(key: string, signal: AbortSignal | undefined, render: (signal: AbortSignal) => Promise<T>): Promise<T> {
    throwIfAborted(signal);
    let current = this.entries.get(key);
    if (!current) {
      const controller = new AbortController();
      const promise = render(controller.signal).finally(() => {
        if (this.entries.get(key)?.controller === controller) this.entries.delete(key);
      });
      current = { controller, promise, subscribers: 0 };
      this.entries.set(key, current);
    }

    const entry = current;
    entry.subscribers++;
    return new Promise<T>((resolve, reject) => {
      const abort = () => {
        reject(createAbortError());
        if (--entry.subscribers === 0 && this.entries.get(key) === entry) {
          // A new subscriber can arrive before the aborted promise settles.
          this.entries.delete(key);
          entry.controller.abort();
        }
      };
      signal?.addEventListener("abort", abort, { once: true });
      entry.promise.then(resolve, reject).finally(() => signal?.removeEventListener("abort", abort));
      if (signal?.aborted) abort();
    });
  }
}
