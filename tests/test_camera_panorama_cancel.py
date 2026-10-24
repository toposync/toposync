import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from fastapi import HTTPException
import pytest

from toposync_ext_cameras.panorama import PanoramaService, Revision


def service_with_navigation():
    service = object.__new__(PanoramaService)
    job = {'id': 'job', 'state': 'ready', 'stop_confirmed': False,
           'navigation': {'phase': 'waiting_for_stability'}}
    scanner = SimpleNamespace()
    service._authorize = Mock()
    service._job = Mock(return_value=job)
    service.cancelled = set()
    service._navigation_scanners = {'job': scanner}
    service._save = Mock()
    service._public = AsyncMock(side_effect=lambda value: dict(value))
    service._finish = AsyncMock()
    return service, job, scanner


@pytest.mark.anyio
async def test_cancel_waits_for_navigation_cleanup_before_publishing_return_state():
    service, job, scanner = service_with_navigation()
    stop_sent = asyncio.Event()

    async def stop(current):
        current['stop_confirmed'] = True
        stop_sent.set()

    service._finish.side_effect = stop
    cancellation = asyncio.create_task(service.cancel(None, 'camera', 'job', Revision(revision=2)))
    try:
        await asyncio.wait_for(stop_sent.wait(), 1)
        await asyncio.sleep(0)
        assert not cancellation.done(), 'A Stop receipt is not completed navigation cleanup'
        service._public.assert_not_awaited()
        job['navigation'] = {'phase': 'failed', 'physical_state': 'stopped', 'can_return': True}
        service._navigation_scanners.pop('job')
        result = await asyncio.wait_for(cancellation, 1)
        assert result['navigation']['can_return'] is True
        assert result['stop_confirmed'] is True
        service._finish.assert_awaited_once_with(job)
    finally:
        if not cancellation.done():
            cancellation.cancel()
        await asyncio.gather(cancellation, return_exceptions=True)


@pytest.mark.anyio
async def test_cancel_reports_pending_cleanup_without_clearing_recovery(monkeypatch):
    service, job, scanner = service_with_navigation()
    timeout = asyncio.timeout
    monkeypatch.setattr(asyncio, 'timeout', lambda seconds: timeout(.01))
    with pytest.raises(HTTPException) as failure:
        await service.cancel(None, 'camera', 'job', Revision(revision=2))
    assert failure.value.detail['code'] == 'navigation_stop_pending'
    assert service._navigation_scanners['job'] is scanner
    assert 'job' in service.cancelled
    assert job['navigation']['phase'] == 'waiting_for_stability'
    service._public.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize('replacement', [False, True])
async def test_cancel_does_not_wait_for_absent_or_replacement_navigation(replacement):
    service, job, scanner = service_with_navigation()
    if replacement:
        async def stop(current):
            service._navigation_scanners['job'] = SimpleNamespace()
        service._finish.side_effect = stop
    else:
        service._navigation_scanners.clear()
    await asyncio.wait_for(service.cancel(None, 'camera', 'job', Revision(revision=2)), 1)
    service._finish.assert_awaited_once_with(job)
