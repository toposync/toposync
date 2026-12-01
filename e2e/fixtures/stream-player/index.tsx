import React, { useState } from 'react';
import '@fortawesome/fontawesome-free/css/all.min.css';
import '../../../frontend/src/ui/styles/tokens.base.css';
import '../../../frontend/src/ui/styles/tokens.theme.topo-night.css';
import '../../../frontend/src/ui/styles.css';
document.documentElement.dataset.toposyncTheme = 'topo-night';
import { createRoot } from 'react-dom/client';
import { PipelineInspectionPanel } from '../../../frontend/src/ui/streams/PipelineInspectionPanel';
import { StreamTilePlayer } from '../../../frontend/src/ui/streams/StreamsDashboard';
import { createCamerasSettingsPanel } from '../../../extensions/cameras/ui/src/settings/CamerasSettingsPanel';
import { createStreamingSettingsPanel } from '../../../extensions/streaming/ui/src/settings/StreamingSettingsPanel';
import { camerasTranslations } from '../../../extensions/cameras/ui/src/translations';
import { streamingTranslations } from '../../../extensions/streaming/ui/src/translations';
import { i18n } from '../../../frontend/src/util/i18n';
i18n.registerTranslations(camerasTranslations);
i18n.registerTranslations(streamingTranslations);
const cameraSettings = { devices: [{ id: 'synthetic', name: 'Synthetic source', enabled: true,
 sources: [{ id: 'main', name: 'Relay', is_default: true, origin: { type: 'rtsp', rtsp_url: 'rtsp://example:secret@relay.invalid:8554/synthetic?token=hidden' }, ingest: { mode: 'direct', host_server_id: 'local' } }] }] };
function SettingsFixture({ kind }: { kind: string }) {
 const [settings, setSettings] = useState(kind === 'camera' ? cameraSettings : {});
 const panel = kind === 'camera' ? createCamerasSettingsPanel({ ImageMaskEditor: () => null, NavigableViewport: () => null, Viewport2DReplica: () => null }) : createStreamingSettingsPanel();
 return <div className="settingsModal" style={{ padding: 16, width: '100%', maxWidth: 1200, margin: 'auto' }}>{panel.render({ i18n, settings, updateSettings: setSettings } as any)}</div>;
}
function Fixture() {
 const [token,setToken]=useState('first'),[active,setActive]=useState(true),[source,setSource]=useState('main');
 const noop=()=>{};
 const settingsKind = new URLSearchParams(location.search).get("settings");
 if (settingsKind) return <SettingsFixture kind={settingsKind} />;
 const warmup = new URLSearchParams(location.search).has("warmup");
 const fallback=warmup || new URLSearchParams(location.search).has("fallback");
 if (new URLSearchParams(location.search).has("inspection")) return <PipelineInspectionPanel initialPipeline="observed" />;
 return <><button onClick={()=>setToken('renewed')}>Renovar credencial</button><button onClick={()=>setActive(v=>!v)}>Alternar atividade</button>
 <button onClick={()=>setSource('other')}>Trocar fonte</button>
 <StreamTilePlayer controls={fallback} transmissionId="fixture" outputId="main" mseOutputId="main" hlsOutputId="main" webrtcOutputId={null} jsmpegOutputId={fallback ? "main" : null} hlsQualityProfileId={null} label="Player real" overlayVisible={fallback} sourceHint={null} sourceHintTone="muted"
 runtimeHealth={warmup ? { outputs: [], status: "live", summary_status: "working", stale: false, selected_writer_id: "synthetic-writer", selected_frame_age_seconds: 0.1 } as any : undefined}
 mseUrl={warmup ? null : `/fixture-mse?source=${source}&media_token=${token}`} hlsUrl={`/fixture-hls?media_token=${token}`} hlsNativeUrl={`/fixture-hls?media_token=${token}`} hlsAuthHeader={null} webrtcUrl={`/fixture-webrtc?media_token=${token}`} webrtcAuthHeader={null} jsmpegUrl={fallback ? "/fixture-jsmpeg" : null} stillUrl={null}
 playbackPlan={{transmission_id:'fixture',client:'web',lease_seconds:30,heartbeat_interval_seconds:10,selected_transport:warmup ? 'hls' : 'mse',transports:[{transport:'mse',rank:1,available:!warmup},{transport:'webrtc',rank:2,available:false}, ...(fallback ? [{transport:'hls' as const,rank:3,available:true},{transport:'jsmpeg' as const,rank:4,available:true}] : [])]}}
 active={active} ptzEnabled={false} lowLatencyRequested={true} qualityPreference="auto" transportPreference="auto" variantOptions={[]} variantOverrideId="" currentVariantLabel="Principal" canSetVariantDefault={false} savingVariantDefault={false}
 onQualityPreferenceChange={noop} onTransportPreferenceChange={noop} onVariantOverrideChange={noop} onSetVariantDefault={async()=>{}} onRefreshUrls={async()=>{setToken('renewed')}} onOpenPtz={noop}/></>;
}
createRoot(document.getElementById('root')!).render(<Fixture/>);
