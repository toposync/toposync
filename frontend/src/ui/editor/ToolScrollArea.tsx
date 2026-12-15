import React, { useRef } from "react";

/** Native scrolling plus a persistent, draggable thumb on systems with overlay scrollbars. */
export function ToolScrollArea({ children, label }: { children: React.ReactNode; label: string }) {
  const panel = useRef<HTMLDivElement>(null);
  const track = useRef<HTMLDivElement>(null);
  const thumb = useRef<HTMLDivElement>(null);
  const dragOffset = useRef(0);

  React.useLayoutEffect(() => {
    const scroll = panel.current!;
    const rail = track.current!;
    const handle = thumb.current!;
    const update = () => {
      const range = scroll.scrollHeight - scroll.clientHeight;
      rail.hidden = range <= 0 || !scroll.clientHeight;
      if (rail.hidden) return;
      const size = Math.min(rail.clientHeight, Math.max(30, rail.clientHeight * scroll.clientHeight / scroll.scrollHeight));
      handle.style.height = size + "px";
      handle.style.transform = `translateY(${(rail.clientHeight - size) * Math.max(0, Math.min(1, scroll.scrollTop / range))}px)`;
    };
    const observer = new ResizeObserver(update);
    observer.observe(scroll);
    if (scroll.firstElementChild) observer.observe(scroll.firstElementChild);
    scroll.addEventListener("scroll", update, { passive: true });
    update();
    return () => { observer.disconnect(); scroll.removeEventListener("scroll", update); };
  }, []);

  function scrollToPointer(clientY: number) {
    const scroll = panel.current!;
    const rail = track.current!;
    const distance = rail.clientHeight - thumb.current!.offsetHeight;
    if (distance <= 0) return;
    const offset = clientY - rail.getBoundingClientRect().top - dragOffset.current;
    scroll.scrollTop = offset / distance * (scroll.scrollHeight - scroll.clientHeight);
  }

  return (
    <div className="toolScrollArea">
      <div ref={panel} role="region" tabIndex={0} aria-label={label} className="railScroll railScrollTools">
        {children}
      </div>
      <div ref={track} aria-hidden="true" className="toolScrollTrack" hidden
        onPointerDown={event => {
          if (event.button !== 0) return;
          event.currentTarget.setPointerCapture(event.pointerId);
          const bounds = thumb.current!.getBoundingClientRect();
          dragOffset.current = event.target === thumb.current ? event.clientY - bounds.top : bounds.height / 2;
          scrollToPointer(event.clientY);
        }}
        onPointerMove={event => {
          if (event.currentTarget.hasPointerCapture(event.pointerId)) scrollToPointer(event.clientY);
        }}>
        <div ref={thumb} />
      </div>
    </div>
  );
}
