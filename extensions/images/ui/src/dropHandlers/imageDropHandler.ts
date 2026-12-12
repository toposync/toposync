import type { FileDropHandler } from "@toposync/plugin-api";

import { IMAGE_ELEMENT_TYPE_ID } from "../constants";
import { isImageFile } from "../imageUtils";
import { placeImageFile } from "../placeImageFile";

export function createImageFileDropHandler(): FileDropHandler {
  return {
    id: "com.toposync.images.dropHandler.image",
    canHandle: event => event.files.some(isImageFile),
    async handle(context, { files, viewport }) {
      const file = files.find(isImageFile);
      if (!file) return false;
      const mode = context.elements.some(element => element.type !== IMAGE_ELEMENT_TYPE_ID) ? "overlay" : "tracing";
      const center = viewport.screenToWorld({ x: viewport.width / 2, y: viewport.height / 2 });
      await placeImageFile(context, file, center, mode);
      return true;
    },
  };
}
