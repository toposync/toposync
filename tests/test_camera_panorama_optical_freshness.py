"""Exercise the fixed-point preflight against a stopped camera and an aging pose."""

from types import SimpleNamespace

import pytest

import test_camera_panorama_optical_navigation as bench_module
from test_camera_panorama_optical_navigation import Bench, ray
from toposync_ext_cameras import panorama_navigation as navigation
from toposync_ext_cameras import panorama_optical_navigation as optical
from toposync_ext_cameras.panorama_capture import PanoramaCaptureError


@pytest.fixture
def clock(monkeypatch):
    # Keep asyncio's own clock independent. Simulated frames, pose checks and
    # transport use a single deterministic monotonic domain.
    clock = SimpleNamespace(value=200.)
    def monotonic():
        clock.value += .00001
        return clock.value
    clock.monotonic = monotonic
    for module in (navigation, optical, bench_module):
        monkeypatch.setattr(module, "time", clock)
    return clock


@pytest.mark.anyio
@pytest.mark.parametrize("delay", ["position", "measurement"])
async def test_fixed_return_renews_pose_before_reservation(monkeypatch, clock, delay):
    bench = Bench()
    async with bench.context(monkeypatch) as visit:
        await visit.prepare_guard()
        await visit.outbound(ray(.13))
        # The return pose was 671 ms old when planned. A further 362 ms
        # before transport cannot fit within the original one-second fence.
        aged = []
        def age():
            if not aged:
                aged.append(bench.last_frame["capture_evidence"]["sequence"])
                clock.value += .671
        async def position():
            if delay == "position":
                age()
            return {}
        def before_pulse():
            clock.value += .362
        bench.position = position
        bench.before_pulse = before_pulse
        if delay == "measurement":
            bench.measure_target = lambda *_: age()
        first = len(bench.commands)
        returned = await visit.return_to_guard()
        assert returned["wide_return_confirmed"]
        assert len(bench.commands) == len(bench.reservations) == visit.navigator.commands
        assert bench.reservations[first:] == ["return"] * returned["commands"]
        decision = visit.navigator.trace[first]["response_before"]
        assert decision["capture_evidence"]["sequence"] > aged[0]
        assert decision["recorded_monotonic"] - decision["frame_received_monotonic"] < .5
        assert visit.navigator.fixed_point_stop is None


@pytest.mark.anyio
@pytest.mark.parametrize(
    "change, reason",
    [
        ("epoch", "stop_unconfirmed"),
        ("owner", "control_lost"),
        ("stream", "frame_identity_unverified"),
        ("sequence", "frame_identity_unverified"),
        ("view", "visual_origin_changed"),
        ("future", "panorama_frame_not_recent"),
        ("stale", "panorama_frame_not_recent"),
        ("slow", "panorama_frame_not_recent"),
    ],
)
async def test_fixed_return_never_spends_reservation_on_unproven_refresh(monkeypatch, clock, change, reason):
    bench = Bench()
    async with bench.context(monkeypatch) as visit:
        await visit.prepare_guard()
        await visit.outbound(ray(.13))
        previous_count = len(bench.commands)
        refresh = bench.refresh_stopped_frame
        refreshes = []

        async def invalid_refresh():
            frame = await refresh()
            refreshes.append(frame)
            if change == "epoch":
                bench.epoch += 1
            elif change == "owner":
                bench.owner = False
            elif change == "stream":
                frame["capture_evidence"]["generation"] += 1
            elif change == "sequence":
                frame["capture_evidence"]["sequence"] -= 1
            elif change == "view":
                frame["image"] = bench.scene
            elif change == "future":
                frame["received_monotonic"] += 5
            elif change == "stale":
                clock.value += 1.01
            elif change == "slow":
                clock.value += .671
            return frame

        async def position():
            clock.value += .671
            bench.refresh_stopped_frame = invalid_refresh
            return {}

        bench.position = position
        with pytest.raises(PanoramaCaptureError, match=reason):
            await visit.return_to_guard()
        assert len(refreshes) == (3 if change == "slow" else 1)
        assert previous_count == len(bench.commands) == len(bench.reservations)
        assert visit.navigator.fixed_point_stop is None


@pytest.mark.anyio
@pytest.mark.parametrize("expiry", ["persist", "transport"])
async def test_fixed_return_never_retries_a_reserved_pulse(monkeypatch, clock, expiry):
    bench = Bench()
    async with bench.context(monkeypatch) as visit:
        await visit.prepare_guard()
        await visit.outbound(ray(.13))
        previous_count = len(bench.commands)
        persist = bench._persist

        def expire():
            clock.value += 1.01

        async def slow_write():
            await persist()
            expire()

        if expiry == "persist":
            bench._persist = slow_write
        else:
            bench.before_pulse = expire
        with pytest.raises(PanoramaCaptureError, match="panorama_frame_not_recent"):
            await visit.return_to_guard()
        assert bench.reservations.count("return") == 1
        assert previous_count == len(bench.commands)
        assert visit.navigator.fixed_point_stop is None
