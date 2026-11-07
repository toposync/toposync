import React from 'react';
import type { HostI18n, NavigableViewportController } from '@toposync/plugin-api';

export type PanoramaPresetPoint = { id: string; revision: number; name: string | null; u: number; v: number };

export function PanoramaPresetMarkers({ t, points, width, height, center, navigation, disabled, onSelect, onFocus }: {
  t: HostI18n["t"];
  points: PanoramaPresetPoint[]; width: number; height: number; center: number; disabled: boolean;
  navigation: NavigableViewportController | null;
  onSelect: (point: PanoramaPresetPoint, position: { x: number; y: number }) => void;
  onFocus: (position: { x: number; y: number }) => void;
}): React.ReactElement {
  return <div className="livePanoramaPresetLayer">{navigation && points.map((point, index) => {
    const canonical = point.u * width;
    const x = Math.abs(canonical + width - center) < Math.abs(canonical - center) ? canonical + width : canonical;
    const position = { x, y: point.v * height };
    const screen = navigation.contentToScreen(position);
    const label = t('ext.cameras.live_panorama.preset_go', { name: point.name || t('ext.cameras.live_panorama.preset_name', { number: index + 1 }) });
    return <button key={point.id} className="livePanoramaPreset" type="button" data-viewport-control=""
      style={{ left: screen.x, top: screen.y }} title={label} aria-label={label} disabled={disabled}
      onFocus={event => { if (event.currentTarget.matches(':focus-visible')) onFocus(position); }}
      onClick={event => { event.stopPropagation(); onSelect(point, position); }} />;
  })}</div>;
}
