import React, { useLayoutEffect, useMemo, useRef, useState } from "react";
import { captureId, type Capture, type CaptureGroup, type CapturePage } from "../../util/captures";
import { i18n } from "../../util/i18n";

export type CapturePosition = { top: number; anchor?: { id: string; offset: number } };

type Placement = { index: number; top: number; left: number; width: number; height: number };

function layout(page: CapturePage, width: number, timeline: boolean) {
  const gap = width < 660 ? 8 : 12;
  const single = timeline || width < 272 || (page.total === 1 && width < 510);
  const count = single ? 1 : Math.max(2, Math.floor((width + gap) / (width < 660 ? 162 : 224)));
  const size = (width - gap * (count - 1)) / count;
  const columns = Array.from({ length: count }, () => [] as Placement[]);
  const heights = columns.map(() => 0);
  const placements: Placement[] = [];
  // Reserve space before fetching media. Stored markers don't require image dimensions.
  const ratios = [0.7, 0.92, 0.63, 0.8, 0.67];
  const length = timeline ? page.groups.length : page.markers.length;
  for (let index = 0; index < length; ++index) {
    const top = Math.min(...heights);
    const column = heights.indexOf(top);
    const height = timeline
      ? page.groups[index].markers.length > 1 ? 162 : 120
      : Math.round(size * (page.total === 1 ? 9 / 16 : ratios[index % ratios.length])) + 64;
    const placement = { index, left: (size + gap) * column, width: size, top, height };
    columns[column].push(placement);
    placements.push(placement);
    heights[column] += height + gap;
  }
  return { columns, placements, height: Math.max(0, Math.max(...heights) - gap) };
}

function visibleTiles(columns: Placement[][], viewportTop: number, viewportHeight: number, focused: number | null) {
  const tiles: Placement[] = [];
  const start = viewportTop - 240;
  const end = viewportTop + viewportHeight + 240;
  for (const column of columns) {
    let low = 0, high = column.length;
    while (low < high) {
      const mid = (low + high) >>> 1;
      if (column[mid].top + column[mid].height < start) low = mid + 1;
      else high = mid;
    }
    for (let index = low; index < column.length && column[index].top <= end; ++index) tiles.push(column[index]);
    if (focused !== null && !tiles.some(item => item.index === focused)) {
      const item = column.find(entry => entry.index === focused);
      if (item) tiles.push(item);
    }
  }
  return tiles.sort((a, b) => a.index - b.index);
}

type Props = {
  page: CapturePage;
  timeline: boolean;
  preview: number | null;
  renderTile: (marker: Capture, index: number, tabIndex: number, group?: CaptureGroup) => React.ReactNode;
  position: React.MutableRefObject<CapturePosition>;
  origin?: { id: string; fallback: Element | null };
  onScrolled: (scrollTop: number) => void;
  busy: boolean;
  onMore: () => void;
  error?: React.ReactNode;
};

export function CaptureShelf({ page, timeline, preview, renderTile, position, origin, onScrolled, busy, onMore, error }: Props) {
  const { t } = i18n.useI18n();
  const viewport = useRef<HTMLDivElement>(null);
  const shelf = useRef<HTMLDivElement>(null);
  const [focused, setFocused] = useState<number | null>(null);
  const previousPreview = useRef<number | null>(null);
  const [size, setSize] = useState({ width: 0, height: 0 });
  const [top, setTop] = useState(position.current.top);
  const [requested, setRequested] = useState<number | null>(() => {
    if (!origin || (document.activeElement !== document.body && document.activeElement !== origin.fallback)) return null;
    const index = timeline ? page.groups.findIndex(group => group.id === origin.id)
      : page.markers.findIndex(item => captureId(item) === origin.id);
    return index < 0 ? null : index;
  });

  useLayoutEffect(() => {
    const element = viewport.current!;
    const list = shelf.current!;
    const measure = () => setSize({ width: list.clientWidth, height: element.clientHeight });
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    measure();
    return () => observer.disconnect();
  }, []);

  const { columns, height, placements } = useMemo(() => layout(page, size.width, timeline), [page, size.width, timeline]);
  const visible = size.width > 0 ? visibleTiles(columns, top, size.height, requested ?? focused) : [];
  const firstVisible = (tiles: Placement[], y: number) => tiles.find(tile =>
    tile.top + tile.height >= y + 40 && tile.top < y + size.height);
  const tabStop = focused ?? firstVisible(visible, top)?.index ?? visible[0]?.index;
  const idAt = (index: number) => timeline ? page.groups[index].id : captureId(page.markers[index]);

  // Keep the same photo at the same offset across changes of column count and refreshed pages.
  // Programmatic scroll events must not replace the original anchor on the way back to portrait.
  useLayoutEffect(() => {
    if (!size.width || !size.height) return;
    const { anchor, top } = position.current;
    const tile = anchor && placements.find(item => idAt(item.index) === anchor.id);
    const element = viewport.current!;
    element.scrollTop = tile && anchor ? tile.top + Math.min(tile.height - 40, anchor.offset) : top;
    position.current = { anchor, top: element.scrollTop };
    setTop(element.scrollTop);
  }, [placements, position, size.height]);

  // Only the active tile and its own alert participate in Tab navigation.
  // Move focus after virtualization mounts the target, including after a page boundary.
  useLayoutEffect(() => {
    if (requested == null) return;
    if (requested >= placements.length) {
      if (error || !page.next_cursor) setRequested(null);
      return;
    }
    const tile = shelf.current?.querySelector<HTMLButtonElement>(`[aria-posinset="${requested + 1}"] .captureTile`);
    if (!tile || !viewport.current) return;
    const bounds = viewport.current.getBoundingClientRect();
    const card = tile.getBoundingClientRect();
    if (card.bottom <= bounds.top || card.top >= bounds.bottom) tile.scrollIntoView({ block: "nearest" });
    tile.focus({ preventScroll: true });
    setRequested(null);
  }, [requested, placements, page.next_cursor, error]);

  useLayoutEffect(() => {
    const index = previousPreview.current;
    previousPreview.current = preview;
    if (preview === null && index !== null) setRequested(index);
  }, [preview]);

  const navigate = (event: React.KeyboardEvent, index: number) => {
    if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
    const step = Math.max(1, visible.filter(item => item.top >= top && item.top < top + size.height).length);
    const targets: Record<string, number> = {
      ArrowLeft: index - 1, ArrowRight: index + 1, ArrowUp: index - columns.length, ArrowDown: index + columns.length,
      Home: 0, End: placements.length - 1, PageUp: index - step, PageDown: index + step,
    };
    if (!Object.hasOwn(targets, event.key)) return;
    event.preventDefault();
    event.stopPropagation();
    const target = Math.max(0, targets[event.key]);
    if (target >= placements.length && page.next_cursor && !error) {
      setRequested(placements.length);
      if (!busy) onMore();
    } else {
      setRequested(Math.min(target, placements.length - 1));
    }
  };

  return <div className="captureScroller" ref={viewport} onScroll={event => {
    const element = event.currentTarget;
    const y = element.scrollTop;
    if (y !== position.current.top) {
      const tile = firstVisible(visibleTiles(columns, y, size.height, null), y);
      position.current = { top: y, anchor: tile && { id: idAt(tile.index), offset: y - tile.top } };
      setTop(y);
    }
    onScrolled(y);
    if (page.next_cursor && !busy && !error && element.scrollTop > 0 && !element.querySelector(".captureLoad:focus") &&
      element.scrollHeight - element.scrollTop < element.clientHeight + 440) onMore();
  }}>
    <div className={timeline ? "captureShelf isTimeline" : page.total === 1 ? "captureShelf isSingle" : "captureShelf"}
      ref={shelf} style={{ height }} role="list"
      aria-label={t(timeline ? "core.ui.captures.timeline" : "core.ui.captures.gallery")}>
      {visible.map(({ index, ...placement }) => {
        const group = timeline ? page.groups[index] : undefined;
        const marker = group ? group.markers[0] : page.markers[index];
        if (!marker) return null;
        return <div key={group?.id ?? captureId(marker)} role="listitem" className="capturePosition"
          aria-posinset={index + 1} aria-setsize={timeline ? page.group_count : page.total}
          onFocus={() => setFocused(index)} onBlur={() => setFocused(null)}
          onKeyDown={event => navigate(event, index)}
          style={placement}>
          {renderTile(marker, index, index === tabStop ? 0 : -1, group)}
        </div>;
      })}
    </div>
    {error || (page.next_cursor && <button className="pillButton captureLoad" type="button" disabled={busy} onClick={onMore}>
      {t(busy ? "core.ui.captures.loading" : "core.ui.captures.older")}
    </button>)}
  </div>;
}
