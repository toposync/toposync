import { useEffect, useRef, type MouseEvent, type PointerEvent } from "react";

type Point = { x: number; y: number };
type Motion = { from: Point; to: Point; factor: number };

function measure(points: Map<number, Point>) {
  const [first, second] = points.values();
  if (!second) return { center: first, distance: 0 };
  return {
    center: { x: (first.x + second.x) / 2, y: (first.y + second.y) / 2 },
    distance: Math.hypot(second.x - first.x, second.y - first.y),
  };
}

export function isViewportControl(target: EventTarget | null) {
  return target instanceof Element && !target.closest("[data-viewport-marker]") &&
    !!target.closest("button, input, select, textarea, a, summary, [role=button], [data-viewport-control]");
}

// Observe contacts before the marker's own event handlers. A stationary marker
// keeps its native click and focus. Navigation takes ownership only on drag/pinch.
export function useViewportGesture(move: (motion: Motion) => void, tap?: (event: PointerEvent<HTMLDivElement>) => void) {
  const contacts = useRef(new Map<number, Point>());
  const start = useRef<Point | null>(null);
  const marker = useRef(false);
  const navigating = useRef(false);
  const point = (event: PointerEvent<HTMLDivElement>) => {
    const rect = event.currentTarget.getBoundingClientRect();
    return { x: event.clientX - rect.left, y: event.clientY - rect.top };
  };
  useEffect(() => {
    const clear = () => { contacts.current.clear(); navigating.current = true; };
    window.addEventListener("blur", clear);
    return () => { window.removeEventListener("blur", clear); clear(); };
  }, []);

  function capture(root: HTMLDivElement) {
    for (const id of contacts.current.keys()) {
      try { root.setPointerCapture(id); } catch { contacts.current.delete(id); }
    }
  }
  function cancel(event: PointerEvent<HTMLDivElement>) {
    if (contacts.current.delete(event.pointerId)) navigating.current = true;
  }

  return {
    onPointerDownCapture(event: PointerEvent<HTMLDivElement>) {
      // React portals bubble through the viewport even when outside its DOM.
      if (event.button !== 0 || !event.currentTarget.contains(event.target as Node) || isViewportControl(event.target)) return;
      const position = point(event);
      contacts.current.set(event.pointerId, position);
      navigating.current = contacts.current.size > 1;
      marker.current = event.target instanceof Element && !!event.target.closest("[data-viewport-marker]");
      start.current = position;
      if (navigating.current || !marker.current) capture(event.currentTarget);
    },
    onPointerMoveCapture(event: PointerEvent<HTMLDivElement>) {
      const points = contacts.current;
      if (!points.has(event.pointerId)) return;
      const position = point(event);
      if (!navigating.current && start.current) {
        if (Math.hypot(position.x - start.current.x, position.y - start.current.y) <= 3) return;
        navigating.current = true;
        capture(event.currentTarget);
        if (!points.has(event.pointerId)) return;
      }
      const before = measure(points);
      points.set(event.pointerId, position);
      if (points.size > 2) return;
      const after = measure(points);
      move({ from: before.center, to: after.center,
        factor: Math.min(before.distance, after.distance) < 2 ? 1 : after.distance / before.distance });
    },
    onPointerUpCapture(event: PointerEvent<HTMLDivElement>) {
      if (!contacts.current.delete(event.pointerId) || navigating.current || !start.current) return;
      const end = point(event);
      if (Math.hypot(end.x - start.current.x, end.y - start.current.y) > 3) navigating.current = true;
      if (!navigating.current && !marker.current) tap?.(event);
    },
    onPointerCancelCapture: cancel,
    onLostPointerCaptureCapture(event: PointerEvent<HTMLDivElement>) {
      // Moving capture from a pressed marker to its viewport fires a loss on the marker.
      if (event.target === event.currentTarget) cancel(event);
    },
    onClickCapture(event: MouseEvent<HTMLDivElement>) {
      if (navigating.current && event.detail && event.currentTarget.contains(event.target as Node) &&
          event.target instanceof Element && event.target.closest("[data-viewport-marker]")) {
        event.preventDefault();
        event.stopPropagation();
      }
    },
  };
}

export function transformViewport(previous: { x: number; y: number; scale: number }, motion: Motion,
  fit: number, maximum: number) {
  const minimum = Math.min(fit, Math.max(0.05, fit * 0.5));
  const scale = Math.max(minimum, Math.min(fit * maximum, previous.scale * motion.factor));
  const ratio = scale / previous.scale;
  return { scale, x: motion.to.x - (motion.from.x - previous.x) * ratio,
    y: motion.to.y - (motion.from.y - previous.y) * ratio };
}
