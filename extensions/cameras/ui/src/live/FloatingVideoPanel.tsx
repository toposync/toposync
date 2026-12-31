import type { HostI18n } from '@toposync/plugin-api';
import React, { useLayoutEffect, useRef, useState } from 'react';
/** Session-local panel. Its coordinates never enter panorama or motor geometry. */
export function FloatingVideoPanel({ t, title, children, hidden = false, initialLeft = 16, initialTop = 70, initialWidth = 320, minimizable = false, onMinimizedChange }: {
    t: HostI18n["t"];
    title: string;
    children: React.ReactNode;
    hidden?: boolean;
    initialLeft?: number;
    initialTop?: number;
    initialWidth?: number;
    minimizable?: boolean;
    onMinimizedChange?: (minimized: boolean) => void;
}) {
    const panel = useRef<HTMLDivElement | null>(null);
    const [box, setBox] = useState({ left: initialLeft, top: initialTop, width: initialWidth });
    const [compact, setCompact] = useState(false);
    const [minimizedChoice, setMinimizedChoice] = useState<boolean>();
    const minimized = minimizable && (minimizedChoice ?? compact);
    useLayoutEffect(() => { onMinimizedChange?.(minimized); }, [minimized, onMinimizedChange]);
    useLayoutEffect(() => { if (panel.current)
        panel.current.inert = hidden; }, [hidden]);
    const bounds = useRef({ width: 800, height: 600 });
    const gesture = useRef<{
        id: number;
        x: number;
        y: number;
        box: typeof box;
        resize: boolean;
    } | null>(null);
    const headerHeight = 46, topClearance = 60, bottomClearance = 66;
    function maximumWidth() {
        const available = bounds.current.height - headerHeight - topClearance - bottomClearance;
        return Math.max(120, Math.min(bounds.current.width - 16, available * 16 / 9));
    }
    function constrain(value: typeof box) {
        const maximum = maximumWidth();
        const width = Math.min(Math.max(Math.min(220, maximum), value.width), maximum);
        const height = headerHeight + (minimized ? 0 : width * 9 / 16);
        return {
            width,
            left: Math.max(8, Math.min(value.left, bounds.current.width - width - 8)),
            top: Math.max(topClearance, Math.min(value.top, bounds.current.height - height - bottomClearance)),
        };
    }
    useLayoutEffect(() => {
        const parent = panel.current?.parentElement;
        if (!parent) return;
        const update = () => {
            bounds.current = { width: parent.clientWidth, height: parent.clientHeight };
            // The secondary picture otherwise covers nearly the entire navigable area on small phones.
            setCompact(parent.clientWidth < 440 && parent.clientHeight < 480);
            setBox(previous => constrain(previous));
        };
        update();
        const observer = new ResizeObserver(update);
        observer.observe(parent);
        return () => observer.disconnect();
    }, [minimized]);
    function start(event: React.PointerEvent, resize = false) { if (event.button !== 0 || (event.target as Element).closest('button'))
        return; event.preventDefault(); event.stopPropagation(); gesture.current = { id: event.pointerId, x: event.clientX, y: event.clientY, box, resize }; event.currentTarget.setPointerCapture(event.pointerId); }
    function move(event: React.PointerEvent) { const current = gesture.current; if (!current || current.id !== event.pointerId)
        return; const dx = event.clientX - current.x, dy = event.clientY - current.y; const resizeDelta = Math.abs(dx) >= Math.abs(dy * 16 / 9) ? dx : dy * 16 / 9; setBox(constrain(current.resize ? { ...current.box, width: current.box.width + resizeDelta } : { ...current.box, left: current.box.left + dx, top: current.box.top + dy })); event.stopPropagation(); }
    function end() { gesture.current = null; }
    function toggleMinimized() { setMinimizedChoice(!minimized); }
    return <div ref={panel} className="livePanoramaFloatingPanel" data-viewport-control="" data-minimized={minimized} aria-label={title} aria-hidden={hidden} style={{ left: box.left, top: box.top, width: box.width, height: headerHeight + (minimized ? 0 : box.width * 9 / 16), opacity: hidden ? 0 : 1, pointerEvents: hidden ? 'none' : 'auto' }}>
    <div className="livePanoramaFloatingHeader" tabIndex={0} aria-label={t('ext.cameras.live_panorama.panel_move', { title })} onPointerDown={event => start(event)} onPointerMove={move} onPointerUp={end} onPointerCancel={end} onLostPointerCapture={end} onKeyDown={event => { const d = event.shiftKey ? 30 : 10; const delta = ({ ArrowLeft: [-d, 0], ArrowRight: [d, 0], ArrowUp: [0, -d], ArrowDown: [0, d] } as Record<string, number[]>)[event.key]; if (delta) {
        event.preventDefault();
        setBox(constrain({ ...box, left: box.left + delta[0], top: box.top + delta[1] }));
    } }}>
      <span className="livePanoramaFloatingTitle">{title}</span>{minimizable && <button className="iconButton livePanoramaPanelButton" type="button" aria-label={minimized ? t('ext.cameras.live_panorama.telephoto_restore') : t('ext.cameras.live_panorama.telephoto_minimize')} title={minimized ? t('ext.cameras.live_panorama.telephoto_restore') : t('ext.cameras.live_panorama.telephoto_minimize')} onClick={toggleMinimized}><i className={`fa-solid fa-${minimized ? 'window-maximize' : 'minus'}`} aria-hidden="true" /></button>}
    </div>
    <div className="livePanoramaFloatingBody" style={{ height: box.width * 9 / 16, visibility: minimized ? 'hidden' : 'visible' }}>{children}</div>
    {!minimized && <div className="livePanoramaResizeHandle" role="slider" tabIndex={0} aria-label={t('ext.cameras.live_panorama.panel_resize', { title })} aria-valuenow={Math.round(box.width)} aria-valuemin={Math.min(220, maximumWidth())} aria-valuemax={maximumWidth()} onKeyDown={event => { if (['ArrowLeft', 'ArrowRight'].includes(event.key)) {
        event.preventDefault();
        setBox(constrain({ ...box, width: box.width + (event.key === 'ArrowRight' ? 20 : -20) }));
    } }} onPointerDown={event => start(event, true)} onPointerMove={move} onPointerUp={end} onPointerCancel={end} onLostPointerCapture={end}/>}
  </div>;
}
