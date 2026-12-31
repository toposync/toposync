/** A completed operation owns its final epoch; later epochs remain external. */
export function isExternalMotionEpoch(previous: number | null, next: unknown, completed: number | null): boolean {
  return typeof next === 'number' && previous !== null && next !== previous && next !== completed;
}

export function hasCompletedLiveResult(result: { sequence: number; verified?: boolean; purpose?: string; state?: string } | null | undefined, sequence: number): boolean {
  return result?.sequence === sequence && (result.verified === true || result.purpose === 'recall' && result.state === 'observed');
}

export const livePanoramaStyles = `.livePanorama { container-type: size; color: var(--text); height: 100%; min-height: 0; display: flex; flex-direction: column; background: var(--bg); box-sizing: border-box; }
.livePanoramaEmpty { margin: auto; max-width: 440px; padding: 24px; color: var(--muted); text-align: center; }
.livePanoramaControls { position: absolute; z-index: 3; top: 14px; left: 14px; right: 14px; display: flex; flex-wrap: wrap; align-items: center; gap: 8px; pointer-events: none; }
.livePanoramaControls .iconButton { pointer-events: auto; }
.liveOpticalTrial { position: absolute; z-index: 6; top: 64px; right: 14px; width: min(310px, 100% - 28px); box-sizing: border-box; max-height: calc(100% - 130px); padding: 14px; display: grid; gap: 10px; overflow: auto; overflow-wrap: anywhere; background: var(--panelSolid); border: 1px solid var(--borderStrong); border-radius: 12px; font-size: 13px; }
.liveOpticalTrial header { display: flex; justify-content: space-between; align-items: center; gap: 10px; }
.liveOpticalTrial label, .liveOpticalTrial p { display: grid; gap: 4px; margin: 0; min-width: 0; }
.liveOpticalTrial select { width: 100%; min-width: 0; }
.liveOpticalTrial label.liveOpticalConsent { display: flex; gap: 6px; align-items: flex-start; }
.liveOpticalTrial [role="status"] { min-height: 1.3em; }
@media (max-width: 720px) { .liveOpticalTrial { top: auto; bottom: 80px; max-height: 48%; } }
.livePanoramaStatus { min-height: 36px; display: inline-flex; align-items: center; padding: 0 12px; border: 1px solid var(--border); border-radius: 999px; background: color-mix(in srgb, var(--panelSolid) 88%, transparent); box-shadow: 0 14px 38px rgba(0,0,0,.32), inset 0 1px 0 rgba(255,255,255,.10); backdrop-filter: blur(var(--glassBlur)) saturate(var(--glassSaturate)); }
.livePanoramaPresetLayer { position: absolute; inset: 0; overflow: clip; pointer-events: none; z-index: 2; }
.livePanoramaPreset { position: absolute; z-index: 2; width: 44px; height: 44px; padding: 0; border: 0; border-radius: 50%; background: transparent; display: grid; place-items: center; cursor: pointer; pointer-events: auto; touch-action: manipulation; transform: translate(-50%, -50%); }
.livePanoramaPreset::after { content: ''; width: 8px; height: 8px; box-sizing: border-box; border-radius: 50%; border: 1px solid white; background: var(--color-accent, #4fa6ff); box-shadow: 0 0 0 1px #151920; }
.livePanoramaPreset:hover::after, .livePanoramaPreset:focus-visible::after { width: 12px; height: 12px; }
.livePanoramaPreset:focus-visible { outline: 2px solid var(--color-focus-ring); outline-offset: -6px; }
.livePanoramaPreset:disabled { cursor: default; opacity: .5; }
.livePanoramaStop { margin-left: 4px; }
.livePanoramaFooter { position: absolute; z-index: 3; bottom: 0; left: 0; right: 0; min-height: 48px; display: flex; align-items: center; gap: 12px; padding: 6px 14px; box-sizing: border-box; border-top: 1px solid var(--border); background: color-mix(in srgb, var(--panelSolid) 88%, transparent); backdrop-filter: blur(var(--glassBlur)) saturate(var(--glassSaturate)); font-size: 12px; }
.livePanoramaControlMode { display: inline-flex; align-items: center; gap: 8px; flex: none; min-height: 44px; }
.livePanoramaControlMode[aria-pressed="true"] { color: var(--color-warning); border-color: currentColor; }
.livePanoramaReadOnly { font-weight: 600; }
.livePanoramaAlert { color: var(--color-warning); }
.livePanoramaReconnect { margin-left: auto; flex: 0 0 auto; display: inline-flex; align-items: center; justify-content: center; gap: 6px; }
.livePanoramaDetails { display: contents; }
.livePanoramaDetailsButton.chipButton { display: none; }
@container (max-width: 900px) or (max-height: 440px) {
  .livePanoramaFooter { flex-wrap: wrap; gap: 6px; padding-inline: 10px; }
  .livePanoramaReadOnly { flex: 1; }
  .livePanoramaDetailsButton.chipButton, .livePanoramaReconnect { min-height: 44px; min-width: 44px; }
  .livePanoramaDetailsButton.chipButton { display: grid; place-items: center; font-size: 16px; padding: 0; }
  .livePanoramaDetails { display: none; }
  .livePanoramaDetailsButton[aria-expanded="true"] + .livePanoramaDetails {
    position: absolute; bottom: 100%; left: 0; right: 0; padding: 12px;
    background: var(--panelSolid); border-top: 1px solid var(--border); display: grid; gap: 8px;
    max-height: max(48px, calc(100cqh - 160px)); overflow-y: auto; overscroll-behavior: contain;
  }
  .livePanoramaDetails .chipButton { min-height: 44px; justify-self: start; }
  .livePanoramaAlert { order: -1; flex-basis: 100%; }
}
@container (max-width: 390px) {
  .livePanoramaReconnect { padding-inline: 0; }
  .livePanoramaReconnect span { display: none; }
}
.livePanoramaFloatingPanel { position: absolute; overflow: hidden; border: 1px solid var(--borderStrong); border-radius: 12px; background: color-mix(in srgb, var(--panelSolid) 94%, transparent); box-shadow: 0 16px 42px rgba(0,0,0,.38), inset 0 1px 0 rgba(255,255,255,.08); backdrop-filter: blur(var(--glassBlur)) saturate(var(--glassSaturate)); transition: opacity .16s ease, box-shadow .16s ease; }
.livePanoramaFloatingPanel:focus-within { border-color: color-mix(in srgb, var(--color-focus-ring) 64%, var(--borderStrong)); }
.livePanoramaFloatingHeader { height: 44px; display: flex; align-items: center; justify-content: space-between; gap: 8px; padding: 0 0 0 12px; box-sizing: border-box; border-bottom: 1px solid var(--border); font-size: 12px; cursor: move; touch-action: none; user-select: none; }
.livePanoramaFloatingTitle { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.livePanoramaPanelButton.iconButton { width: 44px; height: 44px; flex: 0 0 44px; border-radius: 8px; box-shadow: none; }
.livePanoramaFloatingBody { background: #000; isolation: isolate; }
.livePanoramaResizeHandle { position: absolute; z-index: 1; right: 0; bottom: 0; width: 44px; height: 44px; cursor: nwse-resize; touch-action: none; }
.livePanoramaResizeHandle::after { content: ''; position: absolute; right: 5px; bottom: 5px; width: 14px; height: 14px; border-right: 2px solid color-mix(in srgb, var(--text) 66%, transparent); border-bottom: 2px solid color-mix(in srgb, var(--text) 66%, transparent); border-radius: 0 0 4px 0; box-sizing: border-box; }
.livePanoramaResizeHandle:focus-visible { outline: 2px solid var(--color-focus-ring); outline-offset: -3px; }
@media (max-width: 720px) {
  .livePanoramaControls { flex-wrap: nowrap; gap: 4px; top: 10px; left: 10px; right: 10px; }
  .livePanoramaControls .iconButton { flex: 0 0 44px; height: 44px; }
  .livePanoramaStatus { min-width: 0; font-size: 12px; line-height: 1.2; padding-inline: 8px; }
}
`;
