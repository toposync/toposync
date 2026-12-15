import { useEffect, type RefObject } from "react";

// A wheel listener on the viewport must be able to suppress page scroll
// and the browser's pinch-to-zoom while the scene handles the gesture.
export function useViewportWheel(container: RefObject<HTMLElement>, handleWheel: (event: WheelEvent) => void) {
  useEffect(() => {
    const element = container.current;
    if (!element) return;
    element.addEventListener("wheel", handleWheel, { passive: false });
    return () => element.removeEventListener("wheel", handleWheel);
  }, [container, handleWheel]);
}
