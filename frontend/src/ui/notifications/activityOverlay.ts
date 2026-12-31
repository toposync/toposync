import { createScreenTrail } from "./screenTrail";
import type { Notification, Notification2DContext, Notification2DOverlay, Notification3DOverlay, Scene3DContext } from "@toposync/plugin-api";
import { activityIdentifier } from "../../util/activity";
import { hasPosition, imageHoldDuration, playback, sameImageScope, subscribePlayback, type PlaybackPoint } from "./activityPlayback";

export function spatialImage(image: PlaybackPoint, composition?: string): boolean {
  return image.coordinate_reference === composition && hasPosition(image);
}
function selected(notification: Notification, composition?: string) {
  const value = playback();
  if (!value || value.occurrence !== activityIdentifier(notification)) return null;
  const samples = [value, ...(value.companions || [])].filter(sample => spatialImage(sample.image, composition));
  if (!samples.length) return null;
  return { samples, trails: samples.flatMap(sample => imageTrails(sample.trail, sample.image)) };
}
export function imageTrails(images: PlaybackPoint[], reference?: PlaybackPoint): Array<Array<{ x: number; z: number }>> {
  const trails: Array<Array<{ x: number; z: number }>> = [];
  let previous: PlaybackPoint | null = null;
  for (const image of images) {
    if (!hasPosition(image) || !image.position || (reference && !sameImageScope(reference, image))) { previous = null; continue; }
    if (!previous || image.gap || image.selection_gap || !sameImageScope(previous, image)
      || image.observed_at < previous.observed_at || image.observed_at - previous.observed_at > imageHoldDuration(image)) trails.push([]);
    trails[trails.length - 1].push({ x: image.position[0], z: image.position[1] });
    previous = image;
  }
  return trails;
}
export function createActivity2DOverlay(ctx: Notification2DContext, notification: Notification): Notification2DOverlay {
  const dispose = subscribePlayback(() => ctx.requestRender?.());
  return { dispose, pin: () => {
    const value = selected(notification, ctx.compositionId);
    if (!value) return null;
    const [first, ...others] = value.samples;
    const pin = ({ image }: typeof first) => ({ x: image.position![0], z: image.position![1] });
    const photo = ({ image, url }: typeof first) => url ? { url, anchor: image.anchor || [0.5, 1] as [number, number] } : undefined;
    return { ...pin(first), image: photo(first), trails: value.trails, companions: others.flatMap(sample => {
      const image = photo(sample);
      return image ? [{ ...pin(sample), image }] : [];
    }) };
  } };
}
export function createActivity3DOverlay(ctx: Scene3DContext, notification: Notification): Notification3DOverlay {
  const { THREE } = ctx;
  const group = new THREE.Group();
  const sprites: import("three").Sprite[] = [];
  const clear = () => { for (const sprite of sprites) { sprite.material.map?.dispose(); sprite.material.dispose(); group.remove(sprite); } sprites.length = 0; };
  group.visible = false;
  const trail = createScreenTrail(THREE, 0xf59e0b);
  group.add(trail.line, trail.markers);
  let generation = 0;
  const update = () => {
    const revision = ++generation;
    group.visible = false;
    const value = selected(notification, ctx.compositionId);
    clear();
    if (value) {
      trail.update(value.trails);
      group.visible = true;
      for (const sample of value.samples) {
        if (!sample.url) continue;
        const material = new THREE.SpriteMaterial({ transparent: true, depthWrite: false });
        const sprite = new THREE.Sprite(material);
        // A floor route may pass behind another participant's face.
        sprite.renderOrder = trail.markers.renderOrder + 1;
        group.add(sprite); sprites.push(sprite); sprite.visible = false;
        const image = new Image();
        image.onload = () => {
          if (revision !== generation) return;
          const texture = new THREE.Texture(image); texture.colorSpace = THREE.SRGBColorSpace; texture.needsUpdate = true;
          material.map = texture; material.needsUpdate = true;
          sprite.center.set(sample.image.anchor?.[0] ?? 0.5, 1 - (sample.image.anchor?.[1] ?? 1));
          // Display size is symbolic; image pixels do not establish a person's world height.
          sprite.scale.set(1.4 * image.width / Math.max(1, image.height), 1.4, 1);
          sprite.position.set(sample.image.position![0], 0.02, sample.image.position![1]);
          sprite.visible = true; group.visible = true; ctx.requestRender?.();
        };
        image.src = sample.url;
      }
    }
    ctx.requestRender?.();
  };
  const unsubscribe = subscribePlayback(update); update();
  return { object: group, bounds: () => {
    const value = selected(notification, ctx.compositionId);
    if (!value) return null;
    const points = value.trails.flat();
    for (const { image } of value.samples) points.push({ x: image.position![0], z: image.position![1] });
    return { minX: Math.min(...points.map(point => point.x)), maxX: Math.max(...points.map(point => point.x)),
      minZ: Math.min(...points.map(point => point.z)), maxZ: Math.max(...points.map(point => point.z)) };
  }, dispose: () => { generation++; unsubscribe(); clear(); trail.dispose(); } };
}
