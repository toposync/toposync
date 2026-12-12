import type { EditorTool, HostI18n, PlanePoint } from "@toposync/plugin-api";
import { BOUNDARY_ELEMENT_TYPE_ID, BOUNDARY_TOOL_ID, MAX_BOUNDARY_VERTICES } from "../constants";
import { drawOpenPath } from "../boundaryGeometry";
import { centerOfPoints, distanceBetweenPoints } from "../geometry";
import { drawPolygonMeasurementOverlay } from "../measurementOverlay";
import { findNearestWallNode } from "../wallGeometry";

export function createBoundaryTool(i18n: HostI18n, group: EditorTool["group"]): EditorTool {
  return {
    id: BOUNDARY_TOOL_ID,
    name: { key: "ext.structural.boundary.name", fallback: "Virtual boundary" },
    description: { key: "ext.structural.boundary.instructions", fallback: "Click the path. Press Enter or double-click to finish, Backspace to undo, or Escape to cancel." },
    group, icon: "draw-polygon", order: 50,
    createSession(context) {
      let vertices: PlanePoint[] = [];
      let hover: PlanePoint | null = null;
      function reset() {
        vertices = [];
        hover = null;
      }
      function finish() {
        if (vertices.length < 2) return;
        const center = centerOfPoints(vertices);
        const id = context.createElement(BOUNDARY_ELEMENT_TYPE_ID, {
          name: "", position: { x: center.x, y: 0, z: center.z }, props: { vertices },
        });
        reset();
        if (id) context.openEditor(id);
      }
      return {
        onPointerEvent(event) {
          if (event.kind === "cancel") return reset();
          if (event.kind === "dblclick" && event.button === 0) return finish();
          if (event.kind !== "down" && event.kind !== "move") return;
          if (event.kind === "down" && event.button !== 0) return;
          hover = event.altKey ? event.rawWorld : findNearestWallNode(context.getElements(), event.rawWorld)?.point ?? event.world;
          if (event.kind === "down") {
            const previous = vertices[vertices.length - 1];
            if (!previous || distanceBetweenPoints(previous, hover) > 1e-6) vertices.push(hover);
            if (vertices.length === MAX_BOUNDARY_VERTICES) finish();
          }
        },
        onKeyDown(event) {
          if (!vertices.length) return;
          if (event.key === "Escape") reset();
          else if (event.key === "Enter") finish();
          else if (event.key === "Backspace" || event.key === "Delete" ||
            ((event.metaKey || event.ctrlKey) && !event.shiftKey && event.key.toLowerCase() === "z")) {
            vertices.pop();
          } else return;
          event.preventDefault();
        },
        renderOverlay2D({ ctx, viewport }) {
          if (!vertices.length) return;
          const path = hover ? [...vertices, hover] : vertices;
          ctx.save();
          ctx.strokeStyle = "#3b82f6";
          ctx.lineWidth = 2;
          ctx.setLineDash([6, 4]);
          drawOpenPath(ctx, viewport, path);
          ctx.restore();
          drawPolygonMeasurementOverlay({ ctx, viewport, vertices: path, i18n, includeClosing: false, includeArea: false });
        },
        getCursor: () => "crosshair",
      };
    },
  };
}
