import type { EditorToolContext, PlanePoint } from "@toposync/plugin-api";

import { uploadToFilesDir } from "./api/filesApi";
import {
  DEFAULT_IMAGE_OPACITY_OVERLAY,
  DEFAULT_IMAGE_OPACITY_TRACING,
  DEFAULT_IMAGE_WIDTH_METERS,
  IMAGE_ELEMENT_TYPE_ID,
} from "./constants";
import { filenameStem, readImageDimensions } from "./imageUtils";

type PlacementContext = Pick<EditorToolContext, "createElement" | "openEditor" | "i18n" | "signal" | "reportFileIssue">;

export async function placeImageFile(
  context: PlacementContext,
  file: File,
  center: PlanePoint,
  mode: "overlay" | "tracing",
): Promise<void> {
  const { signal, reportFileIssue } = context;
  if (signal?.aborted) return;
  const dimensions = await readImageDimensions(file, signal);
  if (signal?.aborted) return;

  let upload;
  try {
    upload = await uploadToFilesDir(file, { filename: file.name, signal });
  } catch (error) {
    if (!signal?.aborted) throw error;
    // Cancellation does not establish whether the server received the bytes.
    reportFileIssue?.("interrupted");
    return;
  }

  const width = DEFAULT_IMAGE_WIDTH_METERS;
  const depth = dimensions && dimensions.width > 0 && dimensions.height > 0
    ? width * dimensions.height / dimensions.width : width;
  const tracing = mode === "tracing";
  const id = signal?.aborted ? null : context.createElement(IMAGE_ELEMENT_TYPE_ID, {
    name: filenameStem(file.name) || context.i18n.t(tracing ? "ext.images.editor.mode.tracing" : "ext.images.editor.mode.overlay"),
    position: { x: center.x, y: 0, z: center.z },
    props: {
      dir: upload.dir,
      file: upload.filename,
      width_m: width,
      depth_m: depth,
      opacity: tracing ? DEFAULT_IMAGE_OPACITY_TRACING : DEFAULT_IMAGE_OPACITY_OVERLAY,
      mode,
      blend: tracing ? "multiply" : "normal",
      pixel_width: dimensions?.width ?? null,
      pixel_height: dimensions?.height ?? null,
    },
  });
  if (id) context.openEditor(id);
  else reportFileIssue?.("unlinked");
}
