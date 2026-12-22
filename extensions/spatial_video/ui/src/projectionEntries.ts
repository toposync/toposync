import * as THREE from "three";
import { areaClipSignature, controlPointSetIntersectsAreaClip } from "./areaClip";
import { controlPointSetProjectionSignature, mediaContentRectSignature, type ProjectionMeshDensity, type ProjectionStrategyId } from "./projection";
import { createProjectionGeometry } from "./projectionGeometry";
import { StreamTextureSource } from "./streamTexture";
import type { ActiveProjectionPose, CameraControlPointSet, ProjectionCandidate, WorldPoint } from "./types";

export type ProjectionEntry = {
  candidateId: string;
  source: StreamTextureSource;
  unsubscribe: () => void;
  mesh: THREE.Mesh;
  material: THREE.MeshBasicMaterial;
  set: CameraControlPointSet;
  clipPolygon: WorldPoint[] | null;
  setId: string;
  setSignature: string;
  areaClipSignature: string;
  uvRectSignature: string;
  strategyId: ProjectionStrategyId;
  meshDensity: ProjectionMeshDensity;
};

export function releaseProjection(entry: ProjectionEntry): void {
  entry.mesh.removeFromParent();
  entry.unsubscribe();
  entry.source.destroy();
  entry.mesh.geometry.dispose();
  entry.material.dispose();
}

export function reconcileProjections({
  group, entries, candidates, activePoses, projectionStrategyId, meshDensity,
  requestRender, movingOpacity, stillOpacity, polygonOffsetUnits,
}: {
  group: THREE.Group;
  entries: Map<string, ProjectionEntry>;
  candidates: ProjectionCandidate[];
  activePoses: Map<string, ActiveProjectionPose>;
  projectionStrategyId: ProjectionStrategyId;
  meshDensity: ProjectionMeshDensity;
  requestRender: () => void;
  movingOpacity: number;
  stillOpacity: number;
  polygonOffsetUnits: number;
}): void {
  const nextIds = new Set(candidates.map((candidate) => candidate.id));
  for (const [id, entry] of entries) {
    if (nextIds.has(id)) continue;
    releaseProjection(entry);
    entries.delete(id);
  }

  for (const candidate of candidates) {
    const pose = activePoses.get(candidate.id);
    const opacity = pose?.moving ? movingOpacity : stillOpacity;
    const set = pose?.set ?? candidate.initialControlPointSet;
    const setSignature = controlPointSetProjectionSignature(set);
    const clipSignature = areaClipSignature(candidate.areaClip);
    const clipPolygon = candidate.areaClip?.polygon ?? null;
    const visible = pose?.status !== "unmatched" && controlPointSetIntersectsAreaClip(set, candidate.areaClip);
    const existing = entries.get(candidate.id);
    const currentContentRect = existing?.source.getSnapshot().contentRect ?? null;
    const uvRectSignature = mediaContentRectSignature(currentContentRect);
    if (
      existing &&
      (existing.setId !== set.id ||
        existing.setSignature !== setSignature ||
        existing.areaClipSignature !== clipSignature ||
        existing.uvRectSignature !== uvRectSignature ||
        existing.strategyId !== projectionStrategyId ||
        existing.meshDensity !== meshDensity)
    ) {
      const geometry = createProjectionGeometry(set, projectionStrategyId, meshDensity, { clipPolygon, uvRect: currentContentRect });
      if (geometry) {
        existing.mesh.geometry.dispose();
        existing.mesh.geometry = geometry;
        existing.set = set;
        existing.clipPolygon = clipPolygon;
        existing.setId = set.id;
        existing.setSignature = setSignature;
        existing.areaClipSignature = clipSignature;
        existing.uvRectSignature = uvRectSignature;
        existing.strategyId = projectionStrategyId;
        existing.meshDensity = meshDensity;
      } else {
        releaseProjection(existing);
        entries.delete(candidate.id);
        continue;
      }
    }
    if (existing) {
      existing.set = set;
      existing.clipPolygon = clipPolygon;
      existing.mesh.userData.spatialPoseVisible = visible;
      existing.mesh.visible = visible && Boolean(existing.material.map);
      existing.material.opacity = opacity;
      continue;
    }

    const geometry = createProjectionGeometry(set, projectionStrategyId, meshDensity, { clipPolygon });
    if (!geometry) continue;
    const material = new THREE.MeshBasicMaterial({
      color: 0xffffff,
      transparent: true,
      opacity,
      depthTest: true,
      depthWrite: false,
      side: THREE.DoubleSide,
      polygonOffset: true,
      polygonOffsetFactor: -1,
      polygonOffsetUnits,
    });
    const mesh = new THREE.Mesh(geometry, material);
    mesh.renderOrder = 8;
    mesh.visible = false;
    mesh.userData.spatialPoseVisible = visible;
    const source = new StreamTextureSource(candidate);
    const unsubscribe = source.subscribe(() => {
      const snapshot = source.getSnapshot();
      const entry = entries.get(candidate.id);
      if (entry?.source !== source) return;
      const nextUvRectSignature = mediaContentRectSignature(snapshot.contentRect);
      if (entry.uvRectSignature !== nextUvRectSignature) {
        const nextGeometry = createProjectionGeometry(entry.set, entry.strategyId, entry.meshDensity, {
          clipPolygon: entry.clipPolygon,
          uvRect: snapshot.contentRect ?? null,
        });
        if (nextGeometry) {
          entry.mesh.geometry.dispose();
          entry.mesh.geometry = nextGeometry;
          entry.uvRectSignature = nextUvRectSignature;
        }
      }
      material.map = snapshot.texture;
      material.needsUpdate = true;
      mesh.visible = Boolean(mesh.userData.spatialPoseVisible) && Boolean(snapshot.texture);
      requestRender();
    });
    entries.set(candidate.id, {
      candidateId: candidate.id,
      source,
      unsubscribe,
      mesh,
      material,
      set,
      clipPolygon,
      setId: set.id,
      setSignature,
      areaClipSignature: clipSignature,
      uvRectSignature: mediaContentRectSignature(source.getSnapshot().contentRect),
      strategyId: projectionStrategyId,
      meshDensity,
    });
    group.add(mesh);
    source.start();
  }
}
