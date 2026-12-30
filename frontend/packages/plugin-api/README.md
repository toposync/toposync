# `@toposync/plugin-api`

Public TypeScript contract for Toposync frontend extensions.

This package contains the stable host-side types used by Module Federation remotes, including:

- `ToposyncHost`
- element types
- editor tools
- settings panels
- notification renderers
- host API helpers
- i18n helpers

A render view that works with an empty composition can set `requiresCompositionElements: false`. The host then leaves the viewport available to the view, including its first-use controls. Omitting the property preserves the existing empty-composition guidance.

Spatial views can use `RenderViewContext.initialViewBounds` to frame the selected area on entry and on return. These are unpadded bounds in local X/Z coordinates. Keep the full scene navigable. If the field is absent, fit the full scene as usual. When `autoFrameNotification` is `false`, keep the selected notification visible without moving the camera. Its default is `true`.

For a marker whose primary action depends on a live reading, return `Main2DMarker.hasPrimaryAction` to describe whether a tap can run that action. If omitted, the host uses the element type's primary action. Always validate the action again when invoked.

## Install

```bash
npm install @toposync/plugin-api react react-dom three
```

For TypeScript projects that render React UI, also install the usual type packages when needed:

```bash
npm install -D typescript @types/react @types/react-dom
```

## Usage

Use `import type` from the package and expose `activate(host)` from your remote entry:

```ts
import type { ToposyncHost } from "@toposync/plugin-api";

export function activate(host: ToposyncHost): void {
  host.registerSettingsPanel({
    id: "com.example.demo",
    name: { key: "ext.demo.settings.name", fallback: "Demo" },
    render: () => null,
  });
}
```

Use `host.api.fetch()` for extension backend routes so requests keep the active
Toposync base path, including Home Assistant ingress paths:

```ts
const response = await host.api.fetch("/api/demo/status");
```

For standalone helper modules that do not receive `host`, use the bundled URL
helpers:

```ts
import { requestJson } from "@toposync/plugin-api";

const status = await requestJson("/api/demo/status");
```

The host leaves the browser's fetch and EventSource implementations intact.
Use `fetchToposync` for binary or streamed responses, `requestVoid` for empty responses
and `requestForm` for uploads. Pass request options such as `signal` and `headers`
directly to the client. Resolve local asset paths and event streams with
`resolveToposyncUrl` before handing them to browser APIs. For example, use
`new EventSource(resolveToposyncUrl("/api/demo/events"))`. Use
`resolveToposyncWebSocketUrl` for sockets. Already prefixed paths and external
origins keep their existing routes.

## Runtime model

`@toposync/plugin-api` is a types-first package with small shared runtime helpers. Use `import type` for contracts and import runtime helpers from the package root, which the host and extensions share as a Module Federation singleton.

Body-portal dialogs can register `activateModalFocus(panel, onClose)` for their open lifetime and call its returned cleanup on close or unmount. Keep callbacks in a ref so rerenders do not release and reacquire focus. `isActiveModalFocus(panel)` lets custom keyboard handlers yield to a dialog opened above them. Older hosts may not expose these additive helpers; feature-detect them when supporting those hosts. The stack follows activation order: open nested dialogs after their parent has mounted, not both initially open in the same React commit.

The coordinator temporarily makes content outside the top dialog `inert`, including lower dialogs and dynamically mounted background roots. It preserves existing inert attributes and restores the background before returning focus. Changes from another owner are remembered for cleanup; they cannot make the background interactive while the modal remains open. Keep interactive popup content inside the active panel, or register a nested modal scope for a separate body portal. Native `inert` support is required for accessibility-tree and pointer isolation; the keyboard trap alone does not provide those guarantees on older browsers.

Editor tools may optionally declare `group` and `order` metadata. Hosts use those fields to organize the composition editor toolbar; tools without them remain compatible and fall back to the default group.

3D element and notification overlay `tick(deltaSeconds)` callbacks are render-on-demand aware. Return `true` while continuous frames are required, return `false` when the object can sleep, and call `ctx.requestRender?.()` after asynchronous loads or other out-of-band visual changes.

## Versioning

The package version follows the Toposync frontend/host release line. Third-party extensions should target the same minor line as the host they expect to run against.


### Private notification history selections

`host.registerNotificationHistoryFilter?.({ id, render, endpoint, subscribe })`
adds an extension-owned selector to the history filter panel. `render` receives
an opaque string `value` (or null) and `onChange`. `endpoint(value)` must return
a local `/api/` notification-page endpoint; existing query, mode, priority,
type, location and pagination parameters are appended. The backend must enforce
all permissions and return `{ notifications, next_cursor, search? }`.

The host persists the provider ID and value, so do not place names, secrets or
biometric evidence in the value. Only one extension selection is active at a
time. An unavailable provider or failed request never falls back to global
history. Optional `subscribe(invalidate)` returns its unsubscribe callback;
use it for local changes that invalidate associations. Results are snapshots:
focus and explicit refresh requery, changed realtime records are removed,
and new public notifications cannot enter a private selection automatically.

### Pipeline operator panels

Register a panel by operator ID. Use `placement: "after"` to keep the generic fields,
or `"replace"` to supply the primary editor. Keep `renderSummary(config)` pure.
The host can call it while the card is collapsed.

Use `updateConfig` for partial edits and `editConfig?.(current => ({ ...current, ...changes }))`
for edits based on the latest values. Reserve `replaceConfig` for intentional replacement.
Only show actions when the corresponding capability is available. The manual editor
binds `insertStepAfter(operatorId, initialConfig)` and `openTelemetry(metric)` to
the current step. An insertion needs an existing step and an unambiguous outgoing path.
Read-only views omit insertion and functional edits. A failed panel can be retried
without remounting the graph.

### Composition paths

Declare `editorPath: "segment"` for world-space `props.a` and `props.b`, or
`"open"` or `"polygon"` for world-space `props.vertices`. Each point needs finite
`x` and `z` coordinates. The editor retains other point fields and replaces the
entire vertex list on edit. Without a declaration, the editor moves and rotates
the element through its transform and leaves custom properties alone.

For custom geometry, supply `translate2D` or `rotate2D`. Return a patch without
mutating the input. Rotation uses radians around a world-space pivot in the XZ plane.
Keep rendering pure. During a gesture, the supplied scene may be a temporary
preview. Only a valid, completed gesture reaches composition history.
