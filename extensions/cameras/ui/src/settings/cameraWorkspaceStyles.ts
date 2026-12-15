export const cameraWorkspaceStyles = `
.cameraSettingsPanel { padding-bottom:var(--space-5); container: camera / inline-size; color:var(--color-text-primary); }
.cameraSettingsPanel .cameraOverview, .cameraSettingsPanel .cameraAdd, .cameraSettingsPanel .cameraPicker {
  width:100%; max-width: 900px; min-width:0; display:grid; gap:var(--space-4);
}
.cameraSettingsPanel .cameraAdd { padding:var(--space-5); gap:var(--space-3); }
.cameraSettingsPanel .cameraIdentity, .cameraSettingsPanel .cameraIdentityName,
.cameraSettingsPanel .cameraDetailTitle { display:flex; align-items:center; gap:var(--space-3); min-width:0; }
.cameraSettingsPanel .cameraIdentity { justify-content:space-between; flex-wrap:wrap; }
.cameraIdentityName > div { min-width:0; }
.cameraIdentity h2:focus { outline:none; }
.cameraSettingsPanel .cameraIdentity h2, .cameraSettingsPanel .cameraDetailTitle h2 {
  font:inherit; font-weight:750; line-height:1.25; font-size:18px; overflow-wrap:anywhere; margin:0;
}
.cameraSettingsPanel .cameraIdentityIcon { flex:none; width:46px; height:46px; border-radius:14px;
  display:grid; place-items:center; font-size:19px; background:var(--color-accent-background-strong); }
.cameraMenu { display:grid; border:1px solid var(--color-border-strong); border-radius:var(--radius-panel);
  background:var(--color-surface-frost); min-width:0; }
.cameraMenuItem {
  --tone:var(--color-text-muted); display:grid; align-items:center; min-width:0; cursor:pointer;
  grid-template-columns:24px minmax(0,1fr) auto 14px; column-gap:14px; padding:12px 18px; min-height:62px;
  font:inherit; color:inherit; border:0; background:transparent; text-align:left; width:100%;
}
.cameraMenuItem:first-child { border-radius:var(--radius-panel) var(--radius-panel) 0 0; }
.cameraMenuItem:last-child { border-radius:0 0 var(--radius-panel) var(--radius-panel); }
.cameraMenuItem + .cameraMenuItem { border-top:1px solid var(--color-border-subtle); }
.cameraMenuItem > i { text-align:center; color:var(--color-text-muted); }
.cameraMenuItem > i:last-child { font-size:12px; }
.cameraMenuItem:hover { background:var(--color-accent-background-soft); }
.cameraMenuItem:focus-visible, .cameraSettingsPanel button:focus-visible { outline:2px solid var(--color-accent-teal); outline-offset:-3px; }
.cameraMenuLabel { font-size:15px; font-weight:650; overflow-wrap:anywhere; }
.cameraBadge { display:inline-flex; align-items:center; justify-self:end; gap:6px; line-height:1.3;
  padding:5px 10px; border-radius:var(--radius-pill); font-size:12px; font-weight:650;
  background:color-mix(in srgb, var(--tone) 13%, transparent);
  color:color-mix(in srgb, var(--tone) 45%, var(--color-text-primary));
}
.cameraMenuItem[data-tone=ok] { --tone:var(--color-success); }
.cameraMenuItem[data-tone=pending] { --tone:var(--color-warning); }
.cameraMenuItem[data-tone=error] { --tone:var(--color-danger); }
.cameraMenuItem[data-tone=next] { background:var(--color-accent-background-soft); }
.cameraMenuItem[data-tone=next]:hover { background:var(--color-accent-background-strong); }
.cameraMenuItem[data-tone=next] .cameraBadge { background:var(--color-action-background); color:var(--color-action-text); }
.cameraSettingsPanel .cameraAligned { align-items:flex-end; gap:var(--space-3); }
.cameraSettingsPanel .cameraAligned > button { flex:none; }
.cameraSettingsPanel .rowWrap > .field, .cameraSettingsPanel .cameraIdentity .rowWrap { min-width:0; }
.cameraSettingsPanel .cameraForm { max-width:980px; }
.cameraSettingsPanel .cameraForm fieldset { display:grid; grid-template-columns:minmax(0,1fr); gap:var(--space-4); padding:0; }
.cameraSettingsPanel .cameraForm .sectionDivider { display:grid; gap:var(--space-3); margin-top:0; }
.cameraSettingsPanel .cameraForm .sectionDivider > button, .cameraSettingsPanel .cameraForm fieldset > button { justify-self:start; }
.cameraSettingsPanel .cameraForm .cameraAutomationConfirmation { margin:0; }
.cameraSettingsPanel .cameraTechnicalDetails[open] { display:grid; gap:var(--space-3); }
.cameraSettingsPanel .cameraControls { display:flex; align-items:center; gap:8px 14px; flex-wrap:wrap; }
.cameraSettingsPanel .cameraControls label { display:flex; align-items:center; gap:8px; min-height:36px; }
.cameraSettingsPanel .cameraControls input { accent-color:var(--color-action-background); }
.cameraSettingsPanel .cameraScan { display:inline-grid; place-items:center; grid-template-columns:auto 1fr; }
.cameraSettingsPanel .cameraScan span { grid-area:1/2; }
.cameraSettingsPanel .cameraSettingsSection .sectionDivider { display:grid; gap:var(--space-3); }
.cameraSettingsPanel .cameraMappingCompositionActions .chipButton { width:auto; padding-inline:12px; }
.cameraSettingsPanel .cameraMappingCompositionItem { flex-wrap:wrap; gap:var(--space-3); }
.cameraSettingsPanel details > summary { cursor:pointer; font-weight:650; }
.cameraSettingsPanel .cameraSafety { display:grid; gap:6px; padding:var(--space-4); border-top:1px solid var(--color-border-subtle); }
.cameraLayout { display:grid; grid-template-columns:minmax(0,1fr); gap:var(--space-4); align-items:start; }
.cameraLayout > * { min-width:0; }
.cameraRail { display:none; }
.cameraDetailTitle button { max-width:48%; }
.cameraDetailTitle { flex-wrap:wrap; }
.cameraDetailTitle h2 { flex:1 1 155px; min-width:0; }
.cameraDetailTitle button { overflow-wrap:anywhere; white-space:normal; }
.cameraSettingsPanel .cameraAdd .cameraActions button { min-height:44px; }
.cameraSettingsPanel .cameraAdd [role=status]:empty { display:none; }
.cameraSettingsPanel .cameraSourceDetails > .card > .cardBody { gap:var(--space-4); }
.cameraSettingsPanel .cameraMappingCompositionText { min-width:0; }
.cameraSettingsPanel .cameraMappingCompositionText span { overflow-wrap:anywhere; white-space:normal; }
@container camera (min-width:1360px) {
  .cameraLayout:has(.cameraRail) { grid-template-columns:360px minmax(0,1fr); gap:var(--space-4) var(--space-6); }
  .cameraRail { display:block; grid-row:1 / span 4; grid-column:1; position:sticky; top:0; }
  .cameraLayout:has(.cameraRail) > :not(.cameraRail) { grid-column:2; }
  .cameraRail .cameraMenuItem { grid-template-columns:24px minmax(0,1fr) 12px; gap:6px 12px; }
  .cameraRail .cameraMenuItem > i:first-child { grid-row:1 / 3; }
  .cameraRail .cameraMenuItem > i:last-child { grid-area:1 / 3 / 3 / 4; }
  .cameraRail .cameraBadge { grid-column:2; justify-self:start; }
  .cameraRail .cameraMenuItem[aria-current] { box-shadow:inset 3px 0 var(--color-action-background); }
}
.cameraSettingsPanel .cameraDanger { background:transparent; color:color-mix(in srgb,var(--color-danger) 65%,var(--color-text-primary)); border-color:var(--color-danger); }
.cameraSettingsPanel .cameraDetailTitle button { min-width:44px; min-height:44px; flex:none; }
.cameraSettingsPanel .cameraDetailTitle h2:focus { outline:none; }
.cameraSettingsPanel .cameraDetailTitle h2:focus-visible { outline:2px solid var(--color-accent-teal); outline-offset:3px; }
.cameraSettingsPanel .cameraMappingCompositionActions { flex-wrap:wrap; }
.cameraSettingsPanel .cameraSourceDetails summary { margin-block:8px; }
.cameraSettingsPanel .cameraSourceDetails { min-width:0; }
.cameraSettingsPanel .cameraTitleRow { display:flex; gap:var(--space-3); align-items:center; justify-content:space-between; flex-wrap:wrap; }
.cameraSettingsPanel .cameraTitleRow .field { flex:1 1 200px; }
.cameraSettingsPanel .cameraNotice { line-height:1.45; }
.cameraSettingsPanel .cameraNotice:empty { display:none; }
@container camera (max-width:720px) {
  .cameraSettingsPanel .settingsSourceGrid { grid-template-columns:minmax(0,1fr); }
  .cameraSettingsPanel .cameraForm .rowWrap > .field { flex:1 1 100% !important; }
  .cameraSettingsPanel .cameraAdd .cameraActions { display:grid; grid-template-columns:minmax(0,1fr); }
  .cameraSettingsPanel .cameraAdd { padding:var(--space-4); }
  .cameraSettingsPanel .cameraAdd button.cameraScan { grid-template-columns:auto minmax(0,max-content); justify-content:center; white-space:normal; }
  .cameraSettingsPanel .cameraAdd button.cameraScan span { white-space:normal; }
  .cameraSettingsPanel .cameraDetailTitle button { min-width:0; overflow:hidden; }
  .cameraSettingsPanel .settingsSectionHeader { flex-wrap:wrap; }
}
@container camera (max-width:510px) {
  .cameraMenuItem { grid-template-columns:22px minmax(0,1fr) 12px; padding:10px 14px; gap:4px 12px; }
  .cameraMenuItem > i:first-child { grid-row:1 / 3; }
  .cameraMenuItem > i:last-child { grid-area:1 / 3 / 3 / 4; }
  .cameraMenuLabel { font-size:14px; }
  .cameraBadge { grid-column:2; padding:3px 8px; justify-self:start; }
  .cameraSettingsPanel .cameraIdentity .rowWrap { gap:6px; }
  .cameraSettingsPanel .cameraIdentity .rowWrap > button { font-size:12px; padding-inline:10px; }
  .cameraSettingsPanel .cameraForm .sectionDivider > button { justify-self:stretch; }
}
`;
