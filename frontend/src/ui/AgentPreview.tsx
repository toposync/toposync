import React, { useEffect, useState } from "react";
import { resolveToposyncUrl, type CompositionElement, type ElementType } from "@toposync/plugin-api";

import { createExtensionRegistry, type ExtensionServices } from "../util/extensionRegistry";
import { i18n } from "../util/i18n";
import { loadRemoteActivate } from "../util/moduleFederation";
import { createMeasurementLineElementType } from "./editor/measurementLineElementType";
import { MainViewportVector2D } from "./main2d/MainViewportVector2D";
import { readCatalog } from "./useExtensionActivation";
import { Viewport3D } from "./Viewport3D";

type Preview = {
  view: "2d" | "3d";
  composition: { id: string; elements: CompositionElement[] };
};

declare global {
  interface Window { toposyncPreview?: Preview }
}

const disabled = async (): Promise<never> => { throw new Error("Read-only preview"); };
const services: ExtensionServices = {
  api: { emitEvent: disabled, getDevice: disabled, fetch: disabled, resolveUrl: resolveToposyncUrl },
  i18n,
  ui: { ImageMaskEditor: () => null, NavigableViewport: () => null, Viewport2DReplica: () => null },
};

// One document per candidate. No editor session, autosave, credential or message bridge.
async function renderers(elements: CompositionElement[], signal: AbortSignal) {
  const registry = createExtensionRegistry(createMeasurementLineElementType());
  const { extensions } = await readCatalog(signal);
  for (const { id, frontend } of extensions) {
    if (!elements.some(element => element.type.startsWith(id + "."))) continue;
    const activate = await loadRemoteActivate(frontend.remote_entry_url, frontend.scope, frontend.module);
    await registry.activate(activate, services, signal);
  }
  return registry.getSnapshot().elementTypesById;
}

export function AgentPreview() {
  const preview = window.toposyncPreview;
  const [types, setTypes] = useState<Record<string, ElementType>>();
  const [failed, setFailed] = useState(!preview);
  useEffect(() => {
    if (!preview) return;
    const controller = new AbortController();
    void renderers(preview.composition.elements, controller.signal).then(setTypes, () => setFailed(true));
    return () => controller.abort();
  }, [preview]);

  if (failed || !preview) return <div data-preview="error">preview_unavailable</div>;
  if (!types) return <div data-preview="loading" />;
  const { id, elements } = preview.composition;
  const missing = [...new Set(elements.filter(element => !Object.hasOwn(types, element.type)).map(element => element.type))];
  const props = { compositionId: id, elements, elementTypesById: types };
  return (
    <main data-preview={preview.view} data-missing-types={missing.join(",")}
      style={{ position: "fixed", inset: 0, background: "var(--bg, #f4f5f7)" }}>
      {preview.view === "2d" ? <MainViewportVector2D {...props} /> :
        <Viewport3D {...props} viewSettings={{ wallHeightPreset: "high", wallHeight: 2.7, ghostWalls: false, graphicsQuality: "simplified" }} />}
    </main>
  );
}
