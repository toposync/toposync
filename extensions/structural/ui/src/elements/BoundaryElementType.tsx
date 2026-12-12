import React from "react";
import type { CompositionElement, CompositionElementPatch, ElementType, HostI18n } from "@toposync/plugin-api";
import { BOUNDARY_ELEMENT_TYPE_ID, MAX_BOUNDARY_VERTICES } from "../constants";
import { distanceToPath, drawDrawingTolerance, drawOpenPath, readBoundaryVertices } from "../boundaryGeometry";
import { centerOfPoints } from "../geometry";
import { CrossingFields } from "./CrossingFields";

export function createBoundaryElementType(i18n: HostI18n): ElementType {
  return {
    type: BOUNDARY_ELEMENT_TYPE_ID,
    name: { key: "ext.structural.boundary.name", fallback: "Virtual boundary" },
    layerGroup: "boundaries", placeable: false, editorPath: "open", maxEditorVertices: MAX_BOUNDARY_VERTICES,
    getMain2DBounds: () => null,
    renderMain2DVector: () => null,
    render2D({ ctx, element, viewport, editing, selected }) {
      if (!editing) return;
      const vertices = readBoundaryVertices(element.props.vertices);
      if (selected) drawDrawingTolerance(ctx, viewport, vertices, element.props.drawing_tolerance_m);
      ctx.save();
      ctx.strokeStyle = element.props.crossing_automatic === false ? "#64748b" : "#2563eb";
      ctx.lineWidth = 2;
      ctx.setLineDash([8, 4]);
      drawOpenPath(ctx, viewport, vertices);
      ctx.restore();
    },
    hitTest2D({ element, world, viewport }) {
      return distanceToPath(world, readBoundaryVertices(element.props.vertices)) <= 10 / Math.max(1, viewport.scale);
    },
    translate2D({ element, delta }) {
      return {
        position: { x: element.position.x + delta.x, z: element.position.z + delta.z },
        props: { vertices: readBoundaryVertices(element.props.vertices).map(p => ({ x: p.x + delta.x, z: p.z + delta.z })) },
      };
    },
    renderEditorModal: args => <BoundaryEditor {...args} i18n={i18n} />,
  };
}

function BoundaryEditor({ element, update, remove, close, i18n }: {
  element: CompositionElement; update: (patch: CompositionElementPatch) => void;
  remove: () => void; close: () => void; i18n: HostI18n;
}): React.ReactElement {
  const { t } = i18n.useI18n();
  const vertices = readBoundaryVertices(element.props.vertices);
  function removeVertex(index: number) {
    const next = readBoundaryVertices(vertices.filter((_, i) => i !== index));
    if (next.length < 2) return;
    const center = centerOfPoints(next);
    update({ position: { x: center.x, z: center.z }, props: { vertices: next } });
  }
  return <>
    <CrossingFields element={element} update={update} i18n={i18n} />
    <p className="cardMeta">{t("ext.structural.boundary.edit")}</p>
    <details><summary>{t("ext.structural.boundary.vertices", { count: vertices.length })}</summary>
      <ol>{vertices.map((point, index) => <li key={index}>
        X {point.x.toFixed(2)} m · Z {point.z.toFixed(2)} m{" "}
        <button type="button" className="chipButton" disabled={vertices.length <= 2}
          aria-label={t("ext.structural.boundary.remove_vertex", { number: index + 1 })}
          onClick={() => removeVertex(index)}>{t("core.actions.delete")}</button>
      </li>)}</ol>
    </details>
    <div className="sectionDivider" />
    <div className="rowWrap">
      <button type="button" className="chipButton" onClick={close}>{t("core.actions.close")}</button>
      <button type="button" className="chipButton" onClick={remove}>{t("core.actions.delete")}</button>
    </div>
  </>;
}
