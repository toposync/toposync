"""Local persistence and dispatch regressions. No transport or camera connection."""

import asyncio
import json
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from toposync_ext_cameras import panorama_scan as scan
from toposync_ext_cameras.panorama_capture import PanoramaCaptureError
from toposync_ext_cameras.panorama_navigation import VisualNavigator


def make_scan(tmp_path):
    return scan._Scan(SimpleNamespace(), tmp_path, AsyncMock(), lambda: False, {})


def test_manifest_snapshot_does_not_block_stop_or_reorder_progress(tmp_path, monkeypatch):
    release = threading.Event()
    writing = threading.Event()
    original = scan._write_json
    observed = []

    def slow_disk(path, value):
        if not observed:
            writing.set()
            released = release.wait(1)
            observed.append((value["payload"]["index"], released))
        else:
            observed.append((value["payload"]["index"], True))
        original(path, value)

    monkeypatch.setattr(scan, "_write_json", slow_disk)

    async def exercise():
        scanner = make_scan(tmp_path)
        scanner.checkpoint["payload"] = {"index": 1}
        start = time.perf_counter()
        first = asyncio.create_task(scanner._persist())
        try:
            assert await asyncio.to_thread(writing.wait, 2)
            elapsed = time.perf_counter() - start
            print("independent task delay", elapsed)
            assert elapsed < 0.5
            scanner.checkpoint["payload"]["index"] = 2
            second = asyncio.create_task(scanner._persist())
            await asyncio.sleep(0)
            assert not second.done()
        finally:
            release.set()
        await asyncio.gather(first, second)
        assert observed == [(1, True), (2, True)]
        assert [call.args[0]["checkpoint"]["payload"]["index"]
                for call in scanner.progress.await_args_list] == [1, 2]
        assert json.loads((tmp_path / "scan-manifest.json").read_text())["payload"]["index"] == 2

    asyncio.run(exercise())


def test_failed_intent_latches_motion_but_allows_cleanup_checkpoint(tmp_path, monkeypatch):
    async def exercise():
        scanner = make_scan(tmp_path)
        command = AsyncMock()
        with monkeypatch.context() as patch:
            def disk_full(*args):
                raise OSError("disk full")

            patch.setattr(scan, "_write_json", disk_full)
            with pytest.raises(PanoramaCaptureError, match="checkpoint_write_failed"):
                await scanner._persist()
        await scanner._persist()
        with pytest.raises(PanoramaCaptureError, match="checkpoint_write_failed"):
            await scanner._move(command)
        command.assert_not_awaited()
        snapshot = json.loads((tmp_path / "scan-manifest.json").read_text())
        resumed = scan._Scan(SimpleNamespace(), tmp_path, AsyncMock(), lambda: False, snapshot)
        with pytest.raises(PanoramaCaptureError, match="checkpoint_write_failed"):
            await resumed._move(command)
        command.assert_not_awaited()

    asyncio.run(exercise())


def test_navigation_does_not_reuse_a_new_optical_generation_after_waiting(tmp_path):
    async def exercise():
        scanner = make_scan(tmp_path)
        scanner.last_frame = {"received_monotonic": time.monotonic(), "capture_instance": "camera", "generation": 1}
        scanner.capabilities = {"velocity_supported": True}
        scanner.physical_state = "stopped"
        scanner._pulse = AsyncMock(side_effect=AssertionError("stale frame sent"))
        navigator = VisualNavigator(scanner, None)

        async def changed(event):
            scanner.last_frame["generation"] = 2

        scanner.progress = changed
        with pytest.raises(PanoramaCaptureError):
            await navigator._pulse("pan", .12)
        scanner._pulse.assert_not_awaited()
        assert navigator.commands == 1
        assert navigator.trace[-1]["state"] == "rejected_before_transport"

    asyncio.run(exercise())


def test_cancelling_a_slow_checkpoint_stops_before_drain_and_never_overwrites_successor(tmp_path, monkeypatch):
    release = threading.Event()
    writing = threading.Event()
    original = scan._write_json
    order = []

    def slow_disk(path, value):
        if value["index"] == 1:
            writing.set()
            assert release.wait(2)
        original(path, value)
        order.append(value["index"])

    monkeypatch.setattr(scan, "_write_json", slow_disk)

    async def exercise():
        scanner = make_scan(tmp_path)
        scanner.camera.stop = AsyncMock(return_value={"command_id": "stop"})
        scanner.checkpoint["index"] = 1
        first = asyncio.create_task(scanner._persist())
        try:
            assert await asyncio.to_thread(writing.wait, 1)
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(first, .5)
            assert await scanner._stop()
            scanner.camera.stop.assert_awaited_once()
            assert order == []
            successor = make_scan(tmp_path)
            successor.checkpoint["index"] = 2
            second = asyncio.create_task(successor._persist())
            await asyncio.sleep(.02)
            assert not second.done()
        finally:
            release.set()
        await second
        assert order == [1, 2]
        assert json.loads((tmp_path / "scan-manifest.json").read_text())["index"] == 2
        print("writer seconds", successor._writer.last_timings)
        assert set(successor._writer.last_timings) == {"copy", "queue", "serialize", "write", "confirm", "total"}

    asyncio.run(exercise())


@pytest.mark.parametrize("change", ["none", "age", "generation", "stop", "target", "lost_reply"])
def test_feedback_revalidates_after_durable_reservation_without_replay(change):
    from toposync_ext_cameras.panorama_motion_session import MotionSession

    async def exercise():
        clock = [10.]
        frame = {"capture_instance": "video", "generation": 2}
        checkpoint = {}
        reservations = []
        live = [True]

        async def commit():
            assert len(reservations) == 1
            assert checkpoint["region_commands"] == reservations
            await asyncio.sleep(0)
            clock[0] += .351 if change == "age" else .34
            if change == "generation":
                frame["generation"] += 1
            if change == "stop":
                live[0] = False

        def check_target():
            if change == "target":
                raise PanoramaCaptureError("attention_target_changed_before_dispatch")

        session = MotionSession(target=None, generation=("video", 2), clock=lambda: clock[0],
                                started=clock[0], checkpoint=checkpoint, result={}, check=lambda: None,
                                persist=commit, stop_started=lambda: not live[0], current_frame=lambda: frame,
                                velocity_deadline=12.)
        submit = AsyncMock(return_value={"command_id": "one"})
        if change == "lost_reply":
            submit.side_effect = PanoramaCaptureError("movement_unconfirmed")
        entry = {"velocity": {"pan": .05, "tilt": 0.}, "capture_evidence": frame.copy(),
                 "frame_received_monotonic": clock[0]}
        attempt = session.update_velocity(
            {"reserve": reservations.append, "dispatch_guard": check_target}, entry,
            region_policy={"maximum_commands": 2, "return_commands_reserved": 1},
            move_velocity=submit, velocity_context={},
        )
        if change == "none":
            await attempt
            assert entry["acceptance_confirmed"]
        else:
            with pytest.raises(PanoramaCaptureError):
                await attempt
            assert not entry["acceptance_confirmed"]
        assert len(reservations) == 1
        assert submit.await_count == int(change in {"none", "lost_reply"})
        assert (checkpoint.get("motion_blocked") == "movement_unconfirmed") == (change == "lost_reply")
        if change == "age":
            assert entry["failure_constraint"] == "frame_age"
            print("rejected frame age", entry["last_guard_frame_age_seconds"])

    asyncio.run(exercise())
