import React, { useCallback, useEffect, useRef, useState, useSyncExternalStore } from 'react';
import { fetchToposync, resolveToposyncUrl } from '@toposync/plugin-api';
import type { HostI18n, LiveViewFrame, NavigableViewportController, NavigableViewportState, RenderViewContext, ToposyncHost } from '@toposync/plugin-api';
import { createPanoramaVideoRenderer, createSessionPanoramaBackground, stationaryPhotoPair, sameRegisteredView, frameStillSharesRegisteredView, type RegisteredPhotoObservation, type VideoGeometry } from './panoramaVideo';
import { AutomationPauseControl } from './AutomationPauseControl';
import { FloatingVideoPanel } from './FloatingVideoPanel';
import { panoramaPreviewCrop } from '../settings/panoramaCrop';
import type { CameraSourcePanoramaArtifact } from '../types';
import { hasCompletedLiveResult, isExternalMotionEpoch, livePanoramaStyles } from './livePanorama';
import { PanoramaPresetMarkers, type PanoramaPresetPoint } from './PanoramaPresetMarkers';
import { useOpticalPointTrial } from './OpticalPointTrial';
const root = '/api/cameras/live-panorama';
async function request(path: string, method = 'GET', body?: unknown, signal?: AbortSignal) {
    const response = await fetchToposync(path, { method, credentials: 'same-origin', headers: body ? { 'Content-Type': 'application/json' } : undefined, body: body ? JSON.stringify(body) : undefined, signal, keepalive: method === 'DELETE' }).catch(error => {
        if (error instanceof TypeError)
            throw new Error('connection_interrupted');
        throw error;
    });
    const result = await response.json();
    if (!response.ok)
        throw new Error(result?.detail?.code ?? result?.detail?.message ?? `HTTP ${response.status}`);
    return result;
}
function api(path: string, method = 'GET', body?: unknown, signal?: AbortSignal) {
    return request(root + path, method, body, signal);
}
type Choice = {
    camera_id: string;
    camera_name: string;
    source_id: string;
    source_name: string;
    kind: string;
    artifact: CameraSourcePanoramaArtifact;
    reason: string | null;
    secondary_sources?: Array<{
        id: string;
        name: string;
    }>;
};
type Catalog = {
    choices: Choice[];
    selected: string;
    loading: boolean;
    error: string;
};
let catalog: Catalog = { choices: [], selected: '', loading: true, error: '' };
let catalogRequest: Promise<void> | null = null;
const catalogListeners = new Set<() => void>();
function selectableChoices(choices: Choice[]): Choice[] {
    const byCamera = new Map<string, Choice>();
    for (const item of choices) {
        if (item.reason)
            continue;
        const previous = byCamera.get(item.camera_id);
        if (!previous || previous.kind !== 'active' && item.kind === 'active')
            byCamera.set(item.camera_id, item);
    }
    return [...byCamera.values()].sort((left, right) => left.camera_name.localeCompare(right.camera_name));
}
function alertChoice(choices: Choice[], origins: NonNullable<RenderViewContext['notificationCameraSources']>): Choice | undefined {
    // Filter before grouping. Two sources of the same camera may each have their own panorama.
    for (const [camera, sources] of origins) {
        const [choice] = selectableChoices(choices.filter(item => item.camera_id === camera &&
            (!sources.size || sources.has(item.source_id))));
        if (!choice) continue;
        if (!sources.size) return choice;
        return { ...choice, secondary_sources: choice.secondary_sources?.filter(source => sources.has(source.id)) };
    }
}
function publishCatalog(next: Catalog) {
    catalog = next;
    catalogListeners.forEach(listener => listener());
}
function selectedArtifact(choices: Choice[]): string {
    const selectable = selectableChoices(choices);
    const saved = localStorage.getItem('toposync.livePanorama.reference');
    return selectable.find(item => item.artifact.id === saved)?.artifact.id
        ?? selectable[0]?.artifact.id
        ?? '';
}
async function loadCatalog({ force = false, rememberSelection = true } = {}): Promise<void> {
    if (catalogRequest && !force)
        return catalogRequest;
    publishCatalog({ ...catalog, loading: true, error: '' });
    catalogRequest = api('', 'GET').then(data => {
        const choices = data.choices as Choice[];
        const selectable = selectableChoices(choices);
        const selected = selectable.some(item => item.artifact.id === catalog.selected)
            ? catalog.selected
            : selectedArtifact(choices);
        publishCatalog({ choices, selected, loading: false, error: '' });
        if (rememberSelection && selected)
            localStorage.setItem('toposync.livePanorama.reference', selected);
    }).catch(error => publishCatalog({ ...catalog, loading: false, error: String(error.message) })).finally(() => {
        catalogRequest = null;
    });
    return catalogRequest;
}
function chooseArtifact(id: string) {
    if (!selectableChoices(catalog.choices).some(item => item.artifact.id === id))
        return;
    localStorage.setItem('toposync.livePanorama.reference', id);
    publishCatalog({ ...catalog, selected: id, error: '' });
}
function useCatalog({ enabled = true, rememberSelection = true } = {}): Catalog {
    const value = useSyncExternalStore(
        listener => { catalogListeners.add(listener); return () => catalogListeners.delete(listener); },
        () => catalog,
        () => catalog,
    );
    useEffect(() => { if (enabled) void loadCatalog({ rememberSelection }); }, [enabled, rememberSelection]);
    return value;
}
type ClickTarget = { x: number; y: number; marker: { x: number; y: number }; point_id?: string; point_revision?: number };
type State = {
    can_control?: boolean;
    session_id: string;
    sequence: number;
    phase: string;
    error: string | null;
    moving: boolean;
    blocked: boolean;
    commands: number;
    result?: {
        sequence: number;
        verified: boolean;
        motion_epoch?: number;
        purpose?: string;
        state?: string;
    } | null;
};
function captureDate(value: unknown, locale: string): string {
    const date = new Date(typeof value === 'number' ? value * 1000 : String(value));
    return Number.isFinite(date.getTime()) ? date.toLocaleString(locale) : '';
}
/** Cheap per-presented-frame drift sample, independent of the pose estimator. */
function signature(image: CanvasImageSource, canvas: HTMLCanvasElement): Uint8ClampedArray {
    const context = canvas.getContext('2d', { willReadFrequently: true })!;
    context.drawImage(image, 0, 0, canvas.width, canvas.height);
    return context.getImageData(0, 0, canvas.width, canvas.height).data;
}
function usePanoramaChoice(origins: RenderViewContext['notificationCameraSources']) {
    const { choices, selected, loading, error } = useCatalog({ enabled: origins?.size !== 0, rememberSelection: !origins });
    const choice = origins ? alertChoice(choices, origins) : choices.find(item => item.artifact.id === selected);
    return { choice, loading, error };
}

export function LivePanoramaView({ host, notificationCameraSources }: {
    host: ToposyncHost;
    notificationCameraSources?: RenderViewContext['notificationCameraSources'];
}): React.ReactElement {
    const { t } = host.i18n.useI18n();
    const noCamera = notificationCameraSources?.size === 0;
    const rememberSelection = !notificationCameraSources;
    const { choice, loading, error } = usePanoramaChoice(notificationCameraSources);
    const refreshReferences = useCallback(() => { void loadCatalog({ force: true, rememberSelection }); }, [rememberSelection]);
    const emptyLabel = noCamera ? 'core.ui.streams.focus.no_camera'
        : loading ? 'ext.cameras.live_panorama.loading_cameras'
        : notificationCameraSources ? 'core.ui.streams.focus.unavailable'
        : 'ext.cameras.live_panorama.choose_compatible';
    return <section className="livePanorama" aria-label={t('ext.cameras.live_panorama.title')}>
    <style>{livePanoramaStyles}</style>
    {!noCamera && error && <p className="livePanoramaEmpty" role="alert">{t(`ext.cameras.live_panorama.reason.${error}`, {}, error)}</p>}
    {choice && !choice.reason ? <LiveSession readOnly={!!notificationCameraSources} key={`${rememberSelection}:${choice.camera_id}:${choice.source_id}:${choice.artifact.id}:${choice.artifact.revision}:${choice.artifact.crop_revision}`} host={host} choice={choice} refreshReferences={refreshReferences}/> : <p className="livePanoramaEmpty" role="status">{t(emptyLabel)}</p>}
  </section>;
}

export function LivePanoramaSelectorTrigger({ open, i18n, notificationCameraSources }: {
    open: () => void;
    i18n: HostI18n;
    notificationCameraSources?: RenderViewContext['notificationCameraSources'];
}): React.ReactElement | null {
    const { t } = i18n.useI18n();
    const { choice, loading } = usePanoramaChoice(notificationCameraSources);
    if (notificationCameraSources && !choice) return null;
    const label = choice?.camera_name ?? (loading ? t('ext.cameras.live_panorama.loading_cameras') : t('ext.cameras.live_panorama.select_camera'));
    const title = t('ext.cameras.live_panorama.camera_label', { name: label });
    return <>
      {notificationCameraSources
        ? <span className="mainSelectorButton" title={title}><strong className="mainSelectorButtonText">{label}</strong></span>
        : <button className="chipButton mainSelectorButton" type="button" aria-label={title} title={title} onClick={open}>
            <span className="mainSelectorButtonText">{label}</span>
          </button>}
      {choice && !notificationCameraSources && <AutomationPauseControl key={choice.camera_id} cameraId={choice.camera_id} i18n={i18n} />}
    </>;
}

export function LivePanoramaSelectorContent({ close, i18n }: { close: () => void; i18n: HostI18n }): React.ReactElement {
    const { t } = i18n.useI18n();
    const { choices, selected, loading, error } = useCatalog();
    const selectable = selectableChoices(choices);
    return <div className="choiceList">
      {error ? <div className="errorText">{t(`ext.cameras.live_panorama.reason.${error}`, {}, error)}</div> : null}
      {loading && choices.length === 0 ? <div className="choiceItem" aria-disabled="true"><div className="choiceTitle">{t('ext.cameras.live_panorama.loading')}</div></div> : null}
      {!loading && selectable.length === 0 ? <div className="choiceItem" aria-disabled="true"><div className="choiceTitle">{t('ext.cameras.live_panorama.none_available')}</div><div className="choiceDesc">{t('ext.cameras.live_panorama.configure')}</div></div> : null}
      {choices.filter(item => item.reason).map(item => <div className="choiceItem" key={`${item.camera_id}:${item.source_id}:${item.artifact.id}`} aria-disabled="true">
        <div className="choiceTitle">{item.camera_name} · {item.source_name}</div>
        <div className="choiceDesc">{t(`ext.cameras.live_panorama.reason.${item.reason}`, {}, t('ext.cameras.live_panorama.unavailable'))}</div>
      </div>)}
      {selectable.map(item => {
        const select = () => { chooseArtifact(item.artifact.id); close(); };
        return <div key={item.camera_id} className={["choiceItem", selected === item.artifact.id ? "isSelected" : ""].filter(Boolean).join(" ")} role="button" tabIndex={0} onClick={select} onKeyDown={event => { if (event.key === 'Enter' || event.key === ' ') select(); }}>
          <div className="choiceTitle">{item.camera_name}</div>
          <div className="choiceDesc">{item.source_name}{item.kind === 'candidate' ? t('ext.cameras.live_panorama.candidate_suffix') : ''}</div>
        </div>;
      })}
    </div>;
}
function LiveSession({ host, choice, readOnly, refreshReferences }: {
    readOnly: boolean;
    host: ToposyncHost;
    choice: Choice;
    refreshReferences: () => void;
}): React.ReactElement {
    const { t, locale } = host.i18n.useI18n();
    const initialVisibility = typeof document === 'undefined' || document.visibilityState === 'visible';
    const [state, setState] = useState<State | null>(null), [error, setError] = useState(''), [aligned, setAligned] = useState(false), [connected, setConnected] = useState(false), [externalMoving, setExternalMoving] = useState(false), [visible, setVisible] = useState(initialVisibility), [telephotoMinimized, setTelephotoMinimized] = useState(false);
    const [controlling, setControlling] = useState(false);
    const [showDetails, setShowDetails] = useState(false);
    const detailsButton = useRef<HTMLButtonElement>(null);
    const canControl = !readOnly && visible && state?.can_control === true && !state.blocked;
    const armed = controlling && canControl;
    const [view, setView] = useState<NavigableViewportState | null>(null);
    const [points, setPoints] = useState<PanoramaPresetPoint[]>([]);
    const [pointsMessage, setPointsMessage] = useState('shortcuts_loading');
    const [marker, setMarker] = useState<{
        x: number;
        y: number;
    } | null>(null), [restart, setRestart] = useState(0);
    const stateRef = useRef<State | null>(null), sequence = useRef(0), alive = useRef(false), session = useRef('');
    const renderer = useRef<ReturnType<typeof createPanoramaVideoRenderer> | null>(null), canvas = useRef<HTMLCanvasElement | null>(null);
    const backgroundCanvas = useRef<HTMLCanvasElement | null>(null);
    const background = useRef<ReturnType<typeof createSessionPanoramaBackground> | null>(null);
    const photoCandidate = useRef<RegisteredPhotoObservation | null>(null);
    const photoGeneration = useRef(0);
    const lastPhotoView = useRef<VideoGeometry | null>(null);
    const lastPhotoAt = useRef(0);
    const [backgroundUpdatedAt, setBackgroundUpdatedAt] = useState<Date | null>(null);
    const [backgroundError, setBackgroundError] = useState('');
    const mask = useRef<ImageData | null>(null), navigation = useRef<NavigableViewportController | null>(null);
    const frame = useRef<LiveViewFrame | null>(null), registration = useRef<{
        geometry: VideoGeometry;
        signature: Uint8ClampedArray;
        epoch: string;
        verifiedAt: number;
    } | null>(null);
    const pendingStop = useRef<Promise<void> | null>(null);
    const estimator = useRef(false), lastEstimate = useRef(0), lastFrame = useRef(0), epoch = useRef(''), externalMovingRef = useRef(false), visibleRef = useRef(initialVisibility), hiddenAt = useRef(0);
    const localizationMisses = useRef(0);
    const observationGeneration = useRef(0);
    const analysis = useRef(document.createElement('canvas')), probe = useRef(document.createElement('canvas'));
    const [bounds] = useState(() => savedBounds());
    const { width, height } = choice.artifact;
    const trial = useOpticalPointTrial({
        t, request, cameraId: choice.camera_id, sourceId: choice.source_id, artifact: choice.artifact,
        secondary: choice.secondary_sources ?? [],
        showLandmark: (u, v) => {
            // Pan the local viewport to the nearest copy of the saved point across the panorama seam.
            const x = u * width;
            const marker = { x: view && view.center.x - x > width / 2 ? x + width : x, y: v * height };
            navigation.current?.centerOn(marker);
            return marker;
        },
        authorized: armed && choice.kind === 'active' && !choice.artifact.stale,
        stationary: Boolean(visible && connected && !state?.moving && !state?.blocked && !externalMoving && !telephotoMinimized),
    });
    const destination = trial.open ? trial.marker : marker;
    const zoom = choice.secondary_sources?.find(source => source.id === trial.zoomId) ?? choice.secondary_sources?.[0];
    // A second canonical copy lets seam-crossing saved crops remain contiguous.
    function savedBounds() { const c = panoramaPreviewCrop(choice.artifact); return { x: c.u_start * choice.artifact.width, y: c.v_start * choice.artifact.height, width: c.u_width * choice.artifact.width, height: c.v_height * choice.artifact.height }; }
    function clear() { photoGeneration.current += 1; photoCandidate.current = null; registration.current = null; renderer.current?.clear(); setAligned(false); }
    function accept(next: State) {
        if (!alive.current || next.session_id !== session.current || next.sequence < sequence.current)
            return;
        const current = stateRef.current;
        // A completed intention cannot start moving again. Keep delayed intent
        // responses from clearing its projection; new intents and safety blocks
        // still take precedence, as do reconciliation after uncertain requests.
        if (!next.blocked && next.moving && current?.session_id === next.session_id
            && current.sequence === next.sequence && !current.moving
            && hasCompletedLiveResult(current.result, next.sequence))
            return;
        if (next.sequence > sequence.current) {
            // Another authorized controller can stop this session. Its newer
            // sequence cancels local targets and becomes the next click's base.
            sequence.current = next.sequence;
            observationGeneration.current += 1;
            setMarker(null);
            clear();
        }
        if (next.can_control !== true || next.blocked) setControlling(false);
        stateRef.current = next;
        setState(next);
        if (next.moving || next.blocked)
            clear();
    }
    useEffect(() => {
        alive.current = true;
        setControlling(false);
        observationGeneration.current += 1;
        stateRef.current = null;
        setState(null);
        setPoints([]);
        setPointsMessage('shortcuts_loading');
        setMarker(null);
        clear();
        let identifier = '';
        let disposed = false;
        const controller = new AbortController();
        probe.current.width = 160;
        probe.current.height = 90;
        void api('/sessions', 'POST', { camera_id: choice.camera_id, source_id: choice.source_id, artifact_id: choice.artifact.id, revision: choice.artifact.revision }).then(data => {
            identifier = data.session_id;
            if (disposed) {
                void api(`/sessions/${identifier}`, 'DELETE');
                return;
            }
            session.current = identifier;
            sequence.current = 0;
            accept(data);
        }).catch(e => { if (!disposed)
            setError(e.message); });
        let statusPending = false, lastStatusRequest = 0;
        const interval = setInterval(() => {
            if (!visibleRef.current)
                return;
            const now = performance.now();
            if (identifier && !statusPending && (stateRef.current?.moving || now - lastStatusRequest >= 750)) {
                statusPending = true;
                lastStatusRequest = now;
                const requestedSequence = sequence.current;
                void api(`/sessions/${identifier}`, 'GET', undefined, controller.signal).then(accept).catch(e => { if (alive.current && !controller.signal.aborted && session.current === identifier && sequence.current === requestedSequence) {
                    clear();
                    setError(e.message);
                } }).finally(() => { statusPending = false; });
            }
            if (performance.now() - lastFrame.current > 1500) {
                setConnected(false);
                clear();
            }
        }, 250);
        return () => {
            disposed = true;
            alive.current = false;
            if (stateRef.current?.moving && stateRef.current.phase !== 'stopping') stop();
            session.current = '';
            clearInterval(interval);
            controller.abort();
            registration.current = null;
            renderer.current?.clear();
            // Keep the old identifier until its final stop has reached the server.
            if (identifier) void Promise.resolve(pendingStop.current)
                .then(() => api(`/sessions/${identifier}`, 'DELETE')).catch(() => {});
            pendingStop.current = null;
        };
    }, [restart]);
    useEffect(() => {
        const change = (event: Event) => {
            const next = event.type !== 'pagehide' && document.visibilityState === 'visible';
            if (visibleRef.current === next) return;
            observationGeneration.current += 1;
            visibleRef.current = next;
            setVisible(next);
            if (!next) {
                setControlling(false);
                hiddenAt.current = performance.now();
                setMarker(null);
                setConnected(false);
                clear();
                if (stateRef.current?.moving && stateRef.current.phase !== 'stopping')
                    stop();
                return;
            }
            if (hiddenAt.current && performance.now() - hiddenAt.current > 12000) {
                setError('session_resuming');
                setRestart(value => value + 1);
            }
            hiddenAt.current = 0;
        };
        document.addEventListener('visibilitychange', change);
        window.addEventListener('pagehide', change);
        window.addEventListener('pageshow', change);
        return () => {
            document.removeEventListener('visibilitychange', change);
            window.removeEventListener('pagehide', change);
            window.removeEventListener('pageshow', change);
        };
    }, []);
    useEffect(() => {
        if (!visible)
            return;
        const controller = new AbortController();
        let disposed = false;
        let motionEpoch: number | null = null;
        let inspecting = false;
        const inspect = () => {
            if (disposed || inspecting)
                return;
            inspecting = true;
            const query = new URLSearchParams({ source_id: choice.source_id, refresh_physical: 'true' });
            void request(`/api/cameras/cameras/${encodeURIComponent(choice.camera_id)}/ptz/control-status?${query}`, 'GET', undefined, controller.signal).then(result => {
                if (disposed)
                    return;
                const physical = String(result?.control?.move_status ?? '').toUpperCase();
                const controlled = String(result?.control?.motion_state ?? '').toLowerCase();
                const moving = physical.includes('MOVING') || controlled === 'moving';
                const external = moving && !stateRef.current?.moving;
                const nextEpoch = result?.control?.motion_epoch;
                const completed = stateRef.current?.result;
                const completedEpoch = hasCompletedLiveResult(completed, stateRef.current?.sequence ?? -1)
                    ? completed?.motion_epoch ?? null : null;
                const epochChanged = isExternalMotionEpoch(motionEpoch, nextEpoch, completedEpoch);
                if (typeof nextEpoch === 'number')
                    motionEpoch = nextEpoch;
                // A short external pulse may finish between status polls. Its
                // controller epoch still invalidates any earlier registration.
                if (epochChanged && !stateRef.current?.moving) {
                    observationGeneration.current += 1;
                    setMarker(null);
                    clear();
                }
                if (external !== externalMovingRef.current) {
                    observationGeneration.current += 1;
                    externalMovingRef.current = external;
                    setExternalMoving(external);
                    clear();
                    if (external) {
                        setMarker(null);
                        setError('external_motion');
                    }
                }
            }).catch(() => { /* Visual localization remains the fallback when PTZ status is unavailable. */ })
                .finally(() => { inspecting = false; });
        };
        inspect();
        const interval = window.setInterval(inspect, 1500);
        return () => { disposed = true; controller.abort(); window.clearInterval(interval); externalMovingRef.current = false; };
    }, [choice.camera_id, choice.source_id, restart, visible]);
    useEffect(() => {
        let cancelled = false;
        const image = new Image();
        image.src = resolveToposyncUrl(choice.artifact.coverage_url ?? "");
        image.onload = () => {
            if (cancelled || !canvas.current)
                return;
            const scratch = document.createElement('canvas');
            scratch.width = width;
            scratch.height = height;
            const context = scratch.getContext('2d')!;
            context.drawImage(image, 0, 0);
            mask.current = context.getImageData(0, 0, width, height);
            try {
                renderer.current = createPanoramaVideoRenderer(canvas.current, image, 2);
            }
            catch (e) {
                setError(String(e));
            }
            try {
                if (backgroundCanvas.current)
                    background.current = createSessionPanoramaBackground(backgroundCanvas.current, image, width, height);
            } catch { setBackgroundError('background_unavailable'); }
        };
        image.onerror = () => setError('coverage_unavailable');
        return () => { cancelled = true; renderer.current?.dispose(); renderer.current = null; background.current?.dispose(); background.current = null; photoCandidate.current = null; mask.current = null; };
    }, [choice.artifact.id]);
    const onFrame = useCallback((value: LiveViewFrame | null) => {
        if (!alive.current)
            return;
        if (!visibleRef.current) {
            frame.current = null;
            clear();
            return;
        }
        if (!value || value.sourceId !== choice.source_id || value.cameraId !== choice.camera_id) {
            frame.current = null;
            clear();
            return;
        }
        frame.current = value;
        lastFrame.current = performance.now();
        setConnected(true);
        if (externalMovingRef.current) {
            clear();
            return;
        }
        if (epoch.current !== value.epoch) {
            epoch.current = value.epoch;
            localizationMisses.current = 0;
            clear();
        }
        let currentSignature: Uint8ClampedArray;
        try {
            currentSignature = signature(value.image, probe.current);
        }
        catch {
            clear();
            setError('frames_unreadable');
            return;
        }
        const observed = registration.current;
        if (observed && observed.epoch === value.epoch && performance.now() - observed.verifiedAt < 2500 && !stateRef.current?.moving && !stateRef.current?.blocked && frameStillSharesRegisteredView(observed.signature, currentSignature, probe.current.width, probe.current.height)) {
            try {
                renderer.current?.draw(value.image, observed.geometry);
                setAligned(!!renderer.current);
            }
            catch (e) {
                clear();
                setError(String(e));
            }
        }
        else if (observed) {
            clear();
        }
        if (!value.opticalSourceSize || !value.contentRect) {
            clear();
            setError('transport_unqualified');
            return;
        }
        // Retry two rejected observations with a new presented frame, without
        // extending registration freshness or building an analysis backlog.
        // Persistent failure returns to the ordinary cadence.
        const estimateInterval = localizationMisses.current > 0 && localizationMisses.current <= 2 ? 200 : 800;
        if (!session.current || estimator.current || stateRef.current?.moving || performance.now() - lastEstimate.current < estimateInterval)
            return;
        estimator.current = true;
        lastEstimate.current = performance.now();
        const identifier = session.current, intentionSequence = sequence.current, submitted = value;
        const generation = observationGeneration.current;
        const photographGeneration = photoGeneration.current;
        const observationIsCurrent = () => alive.current && visibleRef.current
            && session.current === identifier && sequence.current === intentionSequence
            && epoch.current === submitted.epoch && observationGeneration.current === generation
            && !externalMovingRef.current;
        const sourceSize = value.opticalSourceSize, rect = value.contentRect;
        const sample = analysis.current;
        sample.width = Math.max(1, Math.round(sourceSize.width * Math.min(1, 960 / Math.max(sourceSize.width, sourceSize.height))));
        sample.height = Math.round(sample.width * sourceSize.height / sourceSize.width);
        sample.getContext('2d')!.drawImage(value.image, rect.x * value.width, rect.y * value.height, rect.width * value.width, rect.height * value.height, 0, 0, sample.width, sample.height);
        // This request owns its optical image. Never photograph the mutable player
        // when the asynchronous registration arrives. Only one request is in flight.
        const photograph = document.createElement('canvas');
        photograph.width = sample.width;
        photograph.height = sample.height;
        photograph.getContext('2d')!.drawImage(sample, 0, 0);
        const started = performance.now();
        void api(`/sessions/${identifier}/observe`, 'POST', { sequence: value.sequence, epoch: value.epoch, media_time: value.mediaTime, width: sourceSize.width, height: sourceSize.height, image: sample.toDataURL('image/jpeg', .86).split(',')[1] }).then(result => {
            if (!observationIsCurrent())
                return;
            if (result.sequence !== intentionSequence) {
                accept(result);
                return;
            }
            if (result.status === 'localized' && result.geometry && performance.now() - started < 1500 && !stateRef.current?.moving) {
                localizationMisses.current = 0;
                registration.current = { geometry: { ...result.geometry, content_rect: rect }, signature: currentSignature, epoch: submitted.epoch, verifiedAt: performance.now() };
                setError('');
                if (photographGeneration === photoGeneration.current
                    && !result.moving && !result.blocked && !stateRef.current?.blocked
                    && result.observation_sequence === submitted.sequence && result.epoch === submitted.epoch
                    && typeof submitted.mediaTime === 'number' && frame.current
                    && frameStillSharesRegisteredView(currentSignature, signature(frame.current.image, probe.current), probe.current.width, probe.current.height)) {
                    // The photograph is already cropped to optical content. Applying
                    // the transport rectangle again would crop it a second time.
                    const geometry = { ...result.geometry, content_rect: { x: 0, y: 0, width: 1, height: 1 } } as VideoGeometry;
                    const candidate: RegisteredPhotoObservation = { geometry, epoch: submitted.epoch,
                        sequence: submitted.sequence, mediaTime: submitted.mediaTime, receivedAt: performance.now() };
                    if (stationaryPhotoPair(photoCandidate.current, candidate) && background.current
                        && (!lastPhotoView.current || !sameRegisteredView(lastPhotoView.current, geometry)
                            || performance.now() - lastPhotoAt.current >= 30000)) {
                        try {
                            background.current.commit(photograph, geometry);
                            lastPhotoView.current = geometry;
                            lastPhotoAt.current = performance.now();
                            setBackgroundUpdatedAt(new Date());
                        } catch {
                            background.current.dispose();
                            background.current = null;
                            setBackgroundUpdatedAt(null);
                            setBackgroundError('background_unavailable');
                        }
                    }
                    photoCandidate.current = candidate;
                } else photoCandidate.current = null;
            }
            else {
                photoCandidate.current = null;
                localizationMisses.current += 1;
                const observed = registration.current;
                const stillSharesRegisteredView = !!observed
                    && observed.epoch === submitted.epoch
                    && performance.now() - observed.verifiedAt < 2500
                    && frameStillSharesRegisteredView(observed.signature, currentSignature, probe.current.width, probe.current.height);
                // One missed localization is not evidence that a recently
                // verified stationary pose changed. Keep drawing only while
                // the existing freshness and whole-frame motion veto agree;
                // neither condition renews the pose by itself.
                if (!stillSharesRegisteredView)
                    clear();
                if (result.reason && !stillSharesRegisteredView)
                    setError(result.reason);
            }
            accept(result);
        }).catch(e => { if (observationIsCurrent()) {
            localizationMisses.current = 3;
            clear();
            setError(e.message);
        } }).finally(() => { photograph.width = photograph.height = 1; estimator.current = false; });
    }, [choice.camera_id, choice.source_id]);
    useEffect(() => {
        const identifier = state?.session_id;
        if (!identifier || !visible) return;
        const controller = new AbortController();
        let pending = false;
        const update = async () => {
            if (pending) return;
            pending = true;
            try {
                const result = await api(`/sessions/${identifier}/points`, 'GET', undefined, controller.signal);
                if (controller.signal.aborted) return;
                setPoints(result.points);
                setPointsMessage(result.reason ? result.reason : result.points.length ? '' : 'shortcuts_empty');
            } catch {
                if (!controller.signal.aborted) {
                    setPoints([]);
                    setPointsMessage('shortcuts_unavailable');
                }
            } finally { pending = false; }
        };
        void update();
        const pointsInterval = setInterval(update, 5000);
        return () => { controller.abort(); clearInterval(pointsInterval); };
    }, [state?.session_id, visible]);
    function click(point: {
        x: number;
        y: number;
    }, preset?: PanoramaPresetPoint, select?: (target: ClickTarget) => void) {
        if (!armed || !visibleRef.current || document.visibilityState !== 'visible') return;
        const current = stateRef.current;
        if (!current) {
            setError('control_starting');
            return;
        }
        if (current.phase === 'stopping') return;
        if (current.can_control !== true) {
            setError('camera_control_permission_required');
            return;
        }
        if (current.blocked) {
            setError('physical_requalification');
            return;
        }
        const x = ((point.x / width) % 1 + 1) % 1, y = point.y / height;
        if (y < 0 || y > 1 || point.x < 0 || point.x > 2 * width) {
            setError('outside_panorama');
            return;
        }
        const coverage = mask.current;
        if (!coverage || coverage.data[(Math.min(height - 1, Math.floor(y * height)) * width + Math.min(width - 1, Math.floor(x * width))) * 4] === 0) {
            setError('outside_coverage');
            return;
        }
        const target: ClickTarget = { x, y, marker: { x: point.x, y: point.y },
            ...(preset ? { point_id: preset.id, point_revision: preset.revision } : {}) };
        if (select) {
            setError('');
            select(target);
            return;
        }
        setMarker(target.marker);
        dispatchIntent(target);
    }
    function dispatchIntent(target: ClickTarget) {
        if (!session.current || !stateRef.current)
            return;
        setError('');
        setMarker(target.marker);
        clear();
        const next = ++sequence.current;
        const identifier = session.current;
        stateRef.current = { ...stateRef.current, moving: true, sequence: next, phase: 'moving' };
        setState(stateRef.current);
        void api(`/sessions/${identifier}/intent`, 'POST', { sequence: next, x: target.x, y: target.y, point_id: target.point_id, point_revision: target.point_revision }).then(accept).catch(e => { if (alive.current && session.current === identifier && sequence.current === next) {
            // Polling may confirm arrival before the intent response fails.
            // A transport failure cannot undo that same intention's evidence.
            const current = stateRef.current;
            if (current?.session_id === identifier && current.sequence === next
                && !current.moving && hasCompletedLiveResult(current.result, next))
                return;
            stateRef.current = { ...stateRef.current!, moving: false, phase: 'error' };
            setState(stateRef.current);
            setError(e.message);
        } });
    }
    function stop() {
        const identifier = session.current;
        if (!identifier) return;
        clear();
        setMarker(null);
        if (stateRef.current) {
            stateRef.current = { ...stateRef.current, phase: 'stopping' };
            setState(stateRef.current);
        }
        const next = ++sequence.current;
        pendingStop.current = api(`/sessions/${identifier}/stop`, 'POST', { sequence: next }).then(accept).catch(e => {
            if (alive.current && session.current === identifier && sequence.current === next) setError(e.message);
        });
    }
    function leaveControl() {
        setControlling(false);
        setMarker(null);
        if (stateRef.current?.moving && stateRef.current.phase !== 'stopping') stop();
    }
    const phaseLabel = t(`ext.cameras.live_panorama.phase.${state?.phase ?? 'localizing'}`, {}, t('ext.cameras.live_panorama.phase.unlocalized'));
    const label = state?.moving ? phaseLabel : externalMoving ? t('ext.cameras.live_panorama.external_moving')
        : aligned ? t('ext.cameras.live_panorama.aligned')
        : state?.result?.purpose === 'recall' && hasCompletedLiveResult(state.result, state.sequence)
            ? t('ext.cameras.live_panorama.preset_recalled')
            : !connected ? t('ext.cameras.live_panorama.waiting_video') : phaseLabel;
    const failedIntention = !!state?.error && state.sequence > 0 && !state.moving && !state.blocked;
    const message = error || (failedIntention && aligned
        ? 'previous_failed'
        : state?.error || '');
    return <div style={{ position: 'relative', flex: 1, minHeight: 0, overflow: 'hidden' }}>
    <host.ui.NavigableViewport label={t('ext.cameras.live_panorama.viewport')} contentKey={choice.artifact.id} contentSize={{ width: width * 2, height }} initialBounds={bounds} controllerRef={navigation} onViewChange={setView} onContentClick={point => click(point, undefined, trial.choose)} style={{ width: '100%', height: '100%', minHeight: 0, background: '#151920' }}>
      <img draggable={false} src={resolveToposyncUrl(choice.artifact.image_url)} alt={t('ext.cameras.live_panorama.historical_panorama')} style={{ position: 'absolute', width, height, filter: 'grayscale(1) brightness(.65)', pointerEvents: 'none' }}/>
      <img draggable={false} src={resolveToposyncUrl(choice.artifact.image_url)} alt="" style={{ position: 'absolute', left: width, width, height, filter: 'grayscale(1) brightness(.65)', pointerEvents: 'none' }}/>
      <canvas ref={backgroundCanvas} aria-label={t('ext.cameras.live_panorama.session_photos')} style={{ position: 'absolute', width: width * 2, height, filter: 'grayscale(1) brightness(.65)', pointerEvents: 'none' }}/>
      <canvas ref={canvas} width={width * 2} height={height} style={{ position: 'absolute', width: width * 2, height, pointerEvents: 'none' }}/>
      {destination && <div aria-label={t('ext.cameras.live_panorama.destination')} style={{ position: 'absolute', left: destination.x, top: destination.y, transform: 'translate(-50%,-50%)', width: 24, height: 24, border: '2px solid #f6c95d', borderRadius: '50%', pointerEvents: 'none', boxShadow: '0 0 0 1px black' }}/>}
    </host.ui.NavigableViewport>
    <div className="livePanoramaControls">
      <span className="livePanoramaStatus" role="status" data-aligned={aligned}>{label}{!trial.open && aligned && marker && state?.result?.verified && state.result.sequence === sequence.current ? t('ext.cameras.live_panorama.center_confirmed') : ''}</span>
      <button className="iconButton" type="button" onClick={() => navigation.current?.zoomBy(1.4)} aria-label={t('ext.cameras.live_panorama.zoom_in')} title={t('ext.cameras.live_panorama.zoom_in')}><i className="fa-solid fa-plus" aria-hidden="true" /></button>
      <button className="iconButton" type="button" onClick={() => navigation.current?.zoomBy(1 / 1.4)} aria-label={t('ext.cameras.live_panorama.zoom_out')} title={t('ext.cameras.live_panorama.zoom_out')}><i className="fa-solid fa-minus" aria-hidden="true" /></button>
      {state?.moving ? <button className="iconButton iconButtonDanger livePanoramaStop" type="button" onClick={stop} aria-label={t('ext.cameras.live_panorama.stop')} title={t('ext.cameras.live_panorama.stop')}><i className="fa-solid fa-stop" aria-hidden="true" /></button> : null}
      {trial.trigger}
    </div>
    {armed && trial.panel}
    <FloatingVideoPanel t={t} title={t('ext.cameras.live_panorama.current_video', { state: label })} hidden={aligned} initialLeft={16} initialWidth={360}>
      {host.ui.LiveViewPlayer ? <host.ui.LiveViewPlayer key={restart} cameraId={choice.camera_id} sourceId={choice.source_id} active={visible} controls={false} context="ptz" onFrame={onFrame} style={{ height: '100%' }}/> : null}
    </FloatingVideoPanel>
    {zoom && host.ui.LiveViewPlayer ? <FloatingVideoPanel t={t} title={t('ext.cameras.live_panorama.telephoto', { name: zoom.name })} initialLeft={396} minimizable onMinimizedChange={setTelephotoMinimized}>
      <host.ui.LiveViewPlayer key={restart} cameraId={choice.camera_id} sourceId={zoom.id} active={visible && !telephotoMinimized} controls={false} context="pip" style={{ height: '100%' }}/>
    </FloatingVideoPanel> : null}
    {view && armed && !trial.open && <PanoramaPresetMarkers t={t} points={points} width={width} height={height} center={view.center.x}
      navigation={navigation.current} disabled={!state || state.blocked === true || state.phase === 'stopping' || state.can_control === false}
      onSelect={(point, position) => click(position, point)} onFocus={position => navigation.current?.centerOn(position)} />}
    <div className="livePanoramaFooter" onKeyDown={event => {
        if (showDetails && event.key === 'Escape') {
            event.preventDefault();
            event.stopPropagation();
            setShowDetails(false);
            detailsButton.current?.focus();
        }
    }}>
      {readOnly ? <span className="livePanoramaReadOnly">{t('ext.cameras.live_panorama.read_only')}</span>
        : state?.can_control && <button type="button" className="chipButton livePanoramaControlMode"
            aria-pressed={armed} disabled={!canControl}
            onClick={() => armed ? leaveControl() : setControlling(true)}>
            <i className={armed ? 'fa-solid fa-unlock' : 'fa-solid fa-lock'} aria-hidden="true" />
            {t(armed ? 'ext.cameras.live_panorama.leave_control' : 'ext.cameras.live_panorama.control')}
          </button>}
      <button className="chipButton livePanoramaDetailsButton" ref={detailsButton} type="button"
        aria-expanded={showDetails} aria-label={t('ext.cameras.live_panorama.details')} title={t('ext.cameras.live_panorama.details')}
        onClick={() => setShowDetails(previous => !previous)}>
        <i className="fa-solid fa-circle-info" aria-hidden="true" />
      </button>
      <div className="livePanoramaDetails">
        <span>{choice.artifact.created_at ? t('ext.cameras.live_panorama.captured_at', { date: captureDate(choice.artifact.created_at, locale) }) : t('ext.cameras.live_panorama.captured')} · {choice.kind === 'candidate' ? t('ext.cameras.live_panorama.candidate') : t('ext.cameras.live_panorama.active')} · {t('ext.cameras.live_panorama.revision', { revision: choice.artifact.revision })}</span>
        {pointsMessage && <span>{t(`ext.cameras.live_panorama.reason.${pointsMessage}`, {}, pointsMessage)}</span>}
        {backgroundError && <span>{t(`ext.cameras.live_panorama.reason.${backgroundError}`, {}, backgroundError)}</span>}
        {backgroundUpdatedAt && <>
          <span title={t('ext.cameras.live_panorama.historical_help')}>{t('ext.cameras.live_panorama.background_updated', { time: backgroundUpdatedAt.toLocaleTimeString(locale) })}</span>
          <button className="chipButton" type="button" onClick={() => { background.current?.clear(); photoGeneration.current += 1; photoCandidate.current = null; lastPhotoAt.current = performance.now(); setBackgroundUpdatedAt(null); }}>{t('ext.cameras.live_panorama.restore_background')}</button>
        </>}
      </div>
      {message && <span className="livePanoramaAlert" role="alert">{t(`ext.cameras.live_panorama.reason.${message}`, {}, message)}</span>}
      <button className="chipButton livePanoramaReconnect" type="button"
        aria-label={t('ext.cameras.live_panorama.reconnect')} title={t('ext.cameras.live_panorama.reconnect')}
        onClick={() => { leaveControl(); setError(''); setState(null); stateRef.current = null; setRestart(value => value + 1); refreshReferences(); }}>
        <i className="fa-solid fa-rotate-right" aria-hidden="true" />
        <span>{t('ext.cameras.live_panorama.reconnect')}</span>
      </button>
    </div>
  </div>;
}
