import type { EditorTool, HostI18n } from "@toposync/plugin-api";

import { ADD_OVERLAY_IMAGE_TOOL_ID, ADD_TRACING_IMAGE_TOOL_ID } from "../constants";
import { debugLog } from "../debug";
import { placeImageFile } from "../placeImageFile";

type Mode = "overlay" | "tracing";

const TOOL_GROUP_REFERENCES: NonNullable<EditorTool["group"]> = {
  id: "references",
  name: { key: "core.ui.tools.group.references", fallback: "References" },
  order: 40,
};

function createAddImageTool(i18n: HostI18n, mode: Mode): EditorTool {
  const id = mode === "tracing" ? ADD_TRACING_IMAGE_TOOL_ID : ADD_OVERLAY_IMAGE_TOOL_ID;
  const nameKey = mode === "tracing" ? "ext.images.tool.add_tracing" : "ext.images.tool.add_overlay";
  const descKey = mode === "tracing" ? "ext.images.tool.add_tracing_desc" : "ext.images.tool.add_overlay_desc";
  const icon = mode === "tracing" ? "layer-group" : "image";

  return {
    id,
    name: { key: nameKey, fallback: mode === "tracing" ? "Tracing" : "Image" },
    description: { key: descKey },
    icon,
    group: TOOL_GROUP_REFERENCES,
    order: mode === "tracing" ? 10 : 20,
    createSession: context => {
      const input = document.createElement("input");
      input.type = "file";
      input.multiple = false;
      input.accept = "image/*";
      input.style.position = "fixed";
      input.style.left = "-9999px";
      input.style.width = "1px";
      input.style.height = "1px";
      document.body.appendChild(input);

      let pendingPlacementPoint: { x: number; z: number } | null = null;
      let picking = false;
      let pendingDownAt: { x: number; y: number } | null = null;
      let status: "idle" | "uploading" | "error" = "idle";
      let upload: AbortController | null = null;
      function cancelUpload() {
        upload?.abort();
        upload = null;
      }
      context.signal?.addEventListener("abort", cancelUpload, { once: true });
      let invalidateCanvas: HTMLCanvasElement | null = null;

      const t = i18n.t;

      function invalidate() {
        invalidateCanvas?.dispatchEvent(new Event("toposync:invalidate"));
      }

      input.addEventListener("change", () => {
        const file = input.files?.[0] ?? null;
        input.value = "";
        if (!file || !pendingPlacementPoint || context.signal?.aborted || upload) return;
        const controller = new AbortController();
        upload = controller;
        status = "uploading";
        invalidate();
        void placeImageFile({ ...context, signal: controller.signal }, file, pendingPlacementPoint, mode)
          .then(() => {
            if (!controller.signal.aborted) status = "idle";
          })
          .catch(() => {
            if (!controller.signal.aborted) status = "error";
          })
          .finally(() => {
            if (upload !== controller) return;
            upload = null;
            pendingPlacementPoint = null;
            invalidate();
          });
      });

      return {
        onPointerEvent: (event) => {
          if (event.kind === "cancel") {
            picking = false;
            pendingDownAt = null;
            pendingPlacementPoint = null;
            return;
          }

          if (event.kind === "down") {
            if (event.button !== 0) return;
            if (status === "uploading") return;
            status = "idle";
            pendingPlacementPoint = { x: event.world.x, z: event.world.z };
            picking = true;
            pendingDownAt = { x: event.screen.x, y: event.screen.y };
            debugLog("[images:tool] pointer down", { world: event.world, screen: event.screen });
            return;
          }

          if (event.kind === "move") {
            if (!picking || !pendingDownAt) return;
            const dx = event.screen.x - pendingDownAt.x;
            const dy = event.screen.y - pendingDownAt.y;
            if (dx * dx + dy * dy > 16) {
              picking = false;
              pendingDownAt = null;
            }
            return;
          }

          if (event.kind === "up") {
            if (!picking) return;
            picking = false;
            pendingDownAt = null;
            if (event.button !== 0) return;
            if (status !== "idle") return;
            if (!pendingPlacementPoint) return;
            debugLog("[images:tool] open picker", { pendingPlacementPoint });
            input.click();
          }
        },
        onKeyDown: (e) => {
          if (e.key === "Escape") {
            pendingPlacementPoint = null;
            picking = false;
            pendingDownAt = null;
            status = "idle";
            cancelUpload();
            invalidate();
          }
        },
        renderOverlay2D: ({ ctx, viewport }) => {
          invalidateCanvas = viewport.canvas;

          const message =
            status === "uploading"
              ? t("ext.images.editor.uploading")
              : status === "error"
                ? t("ext.images.editor.failed")
                : null;

          if (!message) return;

          ctx.save();
          ctx.font = "12px ui-sans-serif, system-ui";
          ctx.textBaseline = "top";
          const w = viewport.width;
          const textWidth = ctx.measureText(message).width;
          const boxWidth = Math.min(w - 24, textWidth + 20);
          const x = (w - boxWidth) / 2;
          const y = 14;
          ctx.fillStyle = "rgba(8,12,26,0.82)";
          ctx.strokeStyle = "rgba(255,255,255,0.14)";
          ctx.lineWidth = 1;
          drawRoundedRect(ctx, x, y, boxWidth, 28, 10);
          ctx.fillStyle = "rgba(230,232,242,0.92)";
          ctx.fillText(message, x + 10, y + 8);
          ctx.restore();
        },
        getCursor: () => (status === "uploading" ? "wait" : "copy"),
        dispose: () => {
          context.signal?.removeEventListener("abort", cancelUpload);
          cancelUpload();
          debugLog("[images:tool] disposed");
          input.remove();
        },
      };
    },
  };
}

function drawRoundedRect(
  ctx: CanvasRenderingContext2D,
  x: number,
  y: number,
  width: number,
  height: number,
  radius: number,
): void {
  const r = Math.max(0, Math.min(radius, Math.min(width, height) / 2));
  ctx.beginPath();
  ctx.moveTo(x + r, y);
  ctx.lineTo(x + width - r, y);
  ctx.quadraticCurveTo(x + width, y, x + width, y + r);
  ctx.lineTo(x + width, y + height - r);
  ctx.quadraticCurveTo(x + width, y + height, x + width - r, y + height);
  ctx.lineTo(x + r, y + height);
  ctx.quadraticCurveTo(x, y + height, x, y + height - r);
  ctx.lineTo(x, y + r);
  ctx.quadraticCurveTo(x, y, x + r, y);
  ctx.closePath();
  ctx.fill();
  ctx.stroke();
}

export function createAddOverlayImageTool(i18n: HostI18n): EditorTool {
  return createAddImageTool(i18n, "overlay");
}

export function createAddTracingImageTool(i18n: HostI18n): EditorTool {
  return createAddImageTool(i18n, "tracing");
}
