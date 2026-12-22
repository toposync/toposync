import React, { useEffect, useRef, useState } from 'react';
import { fetchToposync, resolveToposyncUrl, type HostI18n } from '@toposync/plugin-api';

type Suspension = {
    mode: 'active' | 'timed' | 'held' | 'manual'; revision: number;
    resume_at: number | null; server_time: number; configured: boolean;
    maintenance_paused: boolean; blocked_reason: string; manual_moving: boolean; can_control: boolean;
};
export function AutomationPauseControl({ cameraId, i18n }: { cameraId: string; i18n: HostI18n }) {
    const { t } = i18n.useI18n();
    const [state, setState] = useState<Suspension | null>(null);
    const [pending, setPending] = useState('');
    const [error, setError] = useState('');
    const [now, setNow] = useState(Date.now() / 1000);
    const offset = useRef(0), generation = useRef(0);
    const actionButton = useRef<HTMLButtonElement>(null);
    const restoreFocus = useRef(false);
    useEffect(() => {
        if (!pending && restoreFocus.current) { actionButton.current?.focus(); restoreFocus.current = false; }
    }, [pending]);
    const label = (key: string) => t(`ext.cameras.live_panorama.automation.${key}`);
    const url = resolveToposyncUrl(`/api/ptz-attention/cameras/${encodeURIComponent(cameraId)}/suspension`);
    async function request(action?: string) {
        const response = await fetchToposync(url, { credentials: 'same-origin',
            ...(action ? { method: 'POST', headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ action, revision: state?.revision }) } : {}) });
        const value = await response.json();
        if (!response.ok) throw new Error(typeof value.detail === 'string' ? value.detail : 'unavailable');
        return value as Suspension;
    }
    function accept(value: Suspension) {
        offset.current = value.server_time - Date.now() / 1000;
        setState(previous => !previous || value.revision >= previous.revision ? value : previous);
        setError('');
    }
    useEffect(() => {
        const current = ++generation.current;
        let timer: ReturnType<typeof setTimeout>;
        setState(null); setError(''); setPending('');
        async function poll() {
            try { const value = await request(); if (generation.current === current) accept(value); }
            catch { if (generation.current === current) setError('unavailable'); }
            if (generation.current === current) timer = setTimeout(poll, 1000);
        }
        void poll();
        const clock = setInterval(() => setNow(Date.now() / 1000 + offset.current), 1000);
        return () => { generation.current++; clearTimeout(timer); clearInterval(clock); };
    }, [cameraId]);
    async function change(action: string) {
        if (pending) return;
        const current = generation.current;
        restoreFocus.current = true;
        setPending(action);
        try { const value = await request(action); if (current === generation.current) accept(value); }
        catch { if (current === generation.current) setError('unavailable'); }
        finally { if (current === generation.current) setPending(''); }
    }
    const blocked = !!state?.blocked_reason || state?.maintenance_paused;
    const remaining = Math.max(0, Math.ceil((state?.resume_at ?? now) - now));
    const countdown = `${Math.floor(remaining / 60)}:${String(remaining % 60).padStart(2, '0')}`;
    const key = error ? 'unavailable' : !state ? 'loading' : pending ? pending === 'resume' ? 'resuming' : 'pausing'
        : state.manual_moving || state.mode === 'manual' ? 'manual' : blocked ? 'blocked'
        : state.mode === 'held' ? 'held' : state.mode === 'timed' ? 'timed'
        : state.configured ? 'active' : 'unconfigured';
    return <div className="automationPauseControl" role="group" aria-label={label('title')}
        style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap', minWidth: 0 }}>
        <style>{`.automationPauseControl details { position: relative; }
            .automationPauseControl summary { display: inline-flex; align-items: center; cursor: pointer; list-style: none; }
            .automationPauseControl summary::-webkit-details-marker { display: none; }
            .automationPauseControl details > :not(summary) { position: absolute; right: 0; top: calc(100% + 8px); z-index: 100;
                padding: 12px; width: max-content; max-width: min(280px, 80vw); background: var(--panelSolid);
                border: 1px solid var(--border); border-radius: 8px; font-size: 12px; }
            .automationPauseControl summary:focus-visible { outline: 2px solid var(--color-focus-ring); outline-offset: 2px; }
        `}</style>
        <span style={{ fontVariantNumeric: 'tabular-nums', fontSize: 12 }}>
            {label(key)}{key === 'timed' ? ` ${countdown}` : ''}
        </span>
        {state?.configured && state.can_control && !blocked && !state.manual_moving && state.mode !== 'manual' &&
            <button ref={actionButton} type="button" className="chipButton" disabled={!!pending || !!error}
                onClick={() => void change(state.mode === 'active' ? 'pause' : 'resume')}>
                <i className={`fa-solid fa-${state.mode === 'active' ? 'pause' : 'play'}`} aria-hidden="true" />{' '}
                {label(state.mode === 'active' ? 'pause' : 'resume')}
            </button>}
        {state?.can_control && state.mode === 'timed' && !blocked && <details onKeyDown={event => { if (event.key === 'Escape') {
            event.currentTarget.open = false; event.currentTarget.querySelector('summary')?.focus();
        } }}>
            <summary className="chipButton" aria-label={label('options')}><i className="fa-solid fa-ellipsis" aria-hidden="true" /></summary>
            <button type="button" className="chipButton" disabled={!!pending || !!error} onClick={event => {
                event.currentTarget.closest('details')?.removeAttribute('open'); void change('hold');
            }}>{label('hold')}</button>
        </details>}
        {blocked && <details onKeyDown={event => { if (event.key === 'Escape') {
            event.currentTarget.open = false; event.currentTarget.querySelector('summary')?.focus();
        } }}><summary className="chipButton">{label('reason')}</summary>
            <span>{label(state?.maintenance_paused ? 'maintenance' : 'recovery')}</span>
        </details>}
    </div>;
}
