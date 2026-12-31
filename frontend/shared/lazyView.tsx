import React, { lazy, Suspense, useState } from "react";

// Share the first import across instances. A delivery failure should leave the
// surrounding screen mounted, including any unsaved editor state.
export function lazyView<Props extends object>(
  load: () => Promise<React.ComponentType<Props>>,
  text: (key: string, fallback: string) => string,
) {
  type ViewProps = { input: Props; retry: () => void };
  function prepare() {
    return lazy(async () => {
      try {
        const Component = await load();
        return { default: ({ input }: ViewProps) => <Component {...input} /> };
      } catch {
        return { default: ({ retry }: ViewProps) => <div role="alert">
          {text("core.ui.view_load_failed", "Could not load this view.")}{" "}
          <button type="button" className="chipButton" onClick={retry}>{text("core.actions.retry", "Retry")}</button>
        </div> };
      }
    });
  }

  let View = prepare();
  return function Deferred(props: Props) {
    const [, update] = useState(0);
    function retry() {
      // React.lazy caches the result, so retry with a new loader.
      View = prepare();
      update(n => n + 1);
    }
    return <Suspense fallback={<div role="status">{text("core.ui.loading", "Loading…")}</div>}>
      <View input={props} retry={retry} />
    </Suspense>;
  };
}
