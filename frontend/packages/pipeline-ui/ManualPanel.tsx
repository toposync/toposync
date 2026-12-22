import React, { createContext, useContext } from "react";
import type { PanelEditors } from "../../src/ui/screens/pipelines/editor/panels/panelEditors";
import { cameraOptions, configEditor, type PanelProps } from "./panel";

declare module "@toposync/plugin-api" {
  interface PipelinePanelEditors extends PanelEditors {}
}

const PanelContext = createContext<PanelProps | null>(null);

export function useManualPanel() {
  const panel = useContext(PanelContext);
  if (!panel?.editors) throw new Error("Unavailable pipeline editor");
  return { ...panel, editors: panel.editors, onUpdateConfig: configEditor(panel) };
}

export function ManualPanel({ panel, children }: { panel: PanelProps; children: React.ReactNode }) {
  if (!panel.editors) return null;
  return <PanelContext.Provider value={panel}>{children}</PanelContext.Provider>;
}

export function usePanelCameras() {
  const panel = useManualPanel();
  return React.useMemo(() => cameraOptions(panel), [panel.cameras]);
}
