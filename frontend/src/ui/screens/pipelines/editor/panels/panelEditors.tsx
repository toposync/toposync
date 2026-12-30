import React from "react";
import { processingControls } from "./processingControls";
import type { CameraContextsResponse } from "../../../../../util/api";
import type { CameraAreaOption } from "../../types";
import { buildArtifactSuggestions, buildYoloCategoryOptions } from "../../constants";
import { FilterExpressionEditor } from "./FilterExpressionEditor";
import type { FilterExpressionUpstreamContext } from "./filterExpressionContext";
import type { panelInputPath } from "./panelInputPath";
import type { PipelineStepPreviewResolution } from "./pipelineStepSnapshots";
import {
  CropRectangleDrawModal, MotionMaskDrawModal, PerspectiveCropDrawModal,
  PrivacyRegionDrawModal, type SnapshotSource,
} from "./ImageDrawModals";

type Preview = {
  input: SnapshotSource | null;
  camera: SnapshotSource | null;
};
const PreviewContext = React.createContext<Preview>({ input: null, camera: null });

// The preview request may contain private upstream configuration. Bind it inside
// the host and expose only the drawing components to the panel.
export function PanelPreview({ children, preview, bound }: {
  children: React.ReactNode;
  preview: PipelineStepPreviewResolution;
  bound: { cameraId: string; sourceId: string } | null;
}) {
  const value = React.useMemo<Preview>(() => ({
    input: preview.enabled ? { kind: "pipeline_step", request: preview.request } : null,
    camera: bound ? { kind: "camera", ...bound } : null,
  }), [preview, bound]);
  return <PreviewContext.Provider value={value}>{children}</PreviewContext.Provider>;
}

function bindPreview<Props extends { snapshotSource: SnapshotSource | null }>(
  Component: React.ComponentType<Props>,
) {
  return function InputEditor(props: Omit<Props, "snapshotSource"> & { useCamera?: boolean }) {
    const { useCamera, ...fields } = props;
    const source = React.useContext(PreviewContext);
    return <Component {...{ ...fields, snapshotSource: useCamera ? source.camera : source.input } as Props} />;
  };
}

export const panelControls = {
  processing: processingControls,
  CropRectangleDrawModal: bindPreview(CropRectangleDrawModal),
  MotionMaskDrawModal: bindPreview(MotionMaskDrawModal),
  PerspectiveCropDrawModal: bindPreview(PerspectiveCropDrawModal),
  PrivacyRegionDrawModal: bindPreview(PrivacyRegionDrawModal),
  FilterExpressionEditor, buildArtifactSuggestions, buildYoloCategoryOptions,
};

export type PanelEditors = typeof panelControls & {
  upstream: () => FilterExpressionUpstreamContext;
  inputPath?: () => ReturnType<typeof panelInputPath>;
  preview: { enabled: true } | Extract<PipelineStepPreviewResolution, { enabled: false }>;
  bound: { cameraId: string; sourceId: string } | null;
  contexts: CameraContextsResponse | null;
  contextError: string | null;
  areas: CameraAreaOption[];
};
