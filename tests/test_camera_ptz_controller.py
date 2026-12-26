from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any

import pytest

from toposync_ext_cameras.onvif.client import OnvifError
from toposync_ext_cameras.ptz_controller import (
    PtzControlError,
    PtzController,
    PtzFailureCode,
    PtzFailureStage,
    PtzTransportBinding,
)


class _Clock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


class _Transport:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.active = 0
        self.max_active = 0
        self.release = asyncio.Event()
        self.block = False
        self.fail = False
        self.status_calls = 0
        self.move_status = "IDLE"
        self.block_status = False
        self.status_started = asyncio.Event()
        self.status_release = asyncio.Event()

    async def execute(self, **kwargs: Any) -> dict[str, Any]:
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            self.calls.append(dict(kwargs))
            if self.block:
                await self.release.wait()
            if self.fail:
                raise RuntimeError("transport failed")
            return {"ok": True}
        finally:
            self.active -= 1

    async def status(self, **_kwargs: Any) -> dict[str, Any]:
        self.status_calls += 1
        self.status_started.set()
        if self.block_status:
            await self.status_release.wait()
        return {
            "pan": 0.1,
            "tilt": -0.2,
            "zoom": 0.3,
            "move_status": self.move_status,
        }


def _controller(
    tmp_path: Path,
    *,
    transport: _Transport | None = None,
    clock: _Clock | None = None,
    monotonic_clock: _Clock | None = None,
    shutdown_timeout_s: float = 2.0,
) -> tuple[PtzController, _Transport, _Clock]:
    resolved_transport = transport or _Transport()
    resolved_clock = clock or _Clock()

    async def resolve(camera_id: str) -> str:
        return "shared-head" if camera_id in {"wide", "zoom"} else camera_id

    return (
        PtzController(
            state_path=tmp_path / "ptz-control.json",
            resolve_device=resolve,
            resolve_source=lambda _camera_id, source_id: (
                "" if source_id == "missing" else source_id or "main"
            ),
            execute_command=resolved_transport.execute,
            get_status=resolved_transport.status,
            get_automation_readiness=lambda _camera_id: {
                "ready": True,
                "reason": "exclusive_control_confirmed",
            },
            time_func=resolved_clock,
            monotonic_func=monotonic_clock or resolved_clock,
            shutdown_timeout_s=shutdown_timeout_s,
        ),
        resolved_transport,
        resolved_clock,
    )


def test_public_control_state_reads_real_snapshot_command_without_physical_poll(tmp_path):
    from toposync_ext_cameras.plugin import _public_ptz_control_state

    async def scenario():
        controller, transport, _ = _controller(tmp_path)
        initial = await controller.snapshot(camera_id="front", refresh_physical=False)
        assert _public_ptz_control_state(initial).last_command_kind == ""
        lease = await controller.acquire(camera_id="front", owner_kind="automation", owner_id="private-owner")
        for kind, command in (
            ("goto_preset", {"kind": "goto_preset", "preset_token": "private-preset"}),
            ("stop", {"kind": "stop", "pan_tilt": True, "zoom": True}),
        ):
            await controller.submit(lease_id=lease["lease_id"], fence=lease["fence"],
                command_id="private-" + kind, command=command)
            status_calls = transport.status_calls
            snapshot = await controller.snapshot(camera_id="front", refresh_physical=False)
            public = _public_ptz_control_state(snapshot).model_dump()
            assert public["last_command_kind"] == kind
            assert transport.status_calls == status_calls
            assert "private-" not in json.dumps(public)
            assert set(public) == {"state", "move_status", "motion_state", "motion_epoch", "last_command_kind", "geometry_safe"}
    asyncio.run(scenario())


@pytest.mark.parametrize("wait_at", ["queue", "readiness", "none"])
def test_dispatch_guard_rechecks_target_after_waits_without_faulting_or_blocking_stop(tmp_path, wait_at):
    async def scenario():
        controller, transport, _ = _controller(tmp_path)
        lease = await controller.acquire(camera_id="front", owner_kind="automation", owner_id="tracking")
        entered, release = asyncio.Event(), asyncio.Event()
        current = [wait_at != "none"]

        def guard():
            if not current[0]:
                raise PtzControlError("target observation expired")

        async def readiness(_camera_id):
            entered.set()
            await release.wait()
            return True

        device = controller._devices[lease["ptz_device_id"]]
        if wait_at == "queue":
            await device.command_lock.acquire()
        elif wait_at == "readiness":
            controller._get_automation_readiness = readiness
        pending = asyncio.create_task(controller.submit(lease_id=lease["lease_id"], fence=lease["fence"],
            command_id="stale-subject", command={"kind": "continuous_move", "pan": .1, "tilt": 0., "timeout_s": .1},
            dispatch_guard=guard))
        if wait_at == "queue":
            await asyncio.sleep(0)
            assert not pending.done()
            current[0] = False
            device.command_lock.release()
        elif wait_at == "readiness":
            await asyncio.wait_for(entered.wait(), 1)
            current[0] = False
            release.set()
        with pytest.raises(PtzControlError, match="target observation expired"):
            await pending
        assert transport.calls == [] and device.state == "acquired"
        stopped = await controller.submit(lease_id=lease["lease_id"], fence=lease["fence"], command_id="stop",
            command={"kind": "stop", "pan_tilt": True, "zoom": True}, dispatch_guard=guard)
        assert stopped["accepted"] and len(transport.calls) == 1
        assert transport.calls[0]["command"]["kind"] == "stop"
    asyncio.run(scenario())


@pytest.mark.parametrize("invalid", ["not_callable", "boolean", "async"])
def test_dispatch_guard_rejects_invalid_contract_before_transport(tmp_path, invalid):
    async def scenario():
        controller, transport, _ = _controller(tmp_path)
        lease = await controller.acquire(camera_id="front", owner_kind="automation", owner_id="tracking")
        async def asynchronous_guard():
            raise AssertionError("An asynchronous guard must not run under the controller lock")
        guard = {"not_callable": True, "boolean": lambda: False, "async": asynchronous_guard}[invalid]
        with pytest.raises(PtzControlError, match="dispatch guard must"):
            await controller.submit(lease_id=lease["lease_id"], fence=lease["fence"], command_id="bad-guard",
                command={"kind": "goto_preset", "preset_token": "one"}, dispatch_guard=guard)
        assert transport.calls == []
    asyncio.run(scenario())


def test_late_transport_guard_rejection_is_recorded_without_fault_or_repeated_dispatch(tmp_path):
    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()
        current, sent, attempts = [True], [], []
        rejection = RuntimeError("target changed during ONVIF preparation")
        def guard():
            if not current[0]:
                raise rejection
        async def execute(**kwargs):
            attempts.append(kwargs["command"]["kind"])
            if kwargs["command"]["kind"] != "stop":
                entered.set()
                await release.wait()
                kwargs["dispatch_guard"]()
            else:
                assert "dispatch_guard" not in kwargs
            sent.append(kwargs["command"]["kind"])
            return {"ok": True}
        transport = _Transport()
        transport.execute = execute
        controller, _, _ = _controller(tmp_path, transport=transport)
        lease = await controller.acquire(camera_id="front", owner_kind="automation", owner_id="tracking")
        arguments = dict(lease_id=lease["lease_id"], fence=lease["fence"], command_id="late-target",
            command={"kind": "continuous_move", "pan": .1, "tilt": 0., "timeout_s": .1}, dispatch_guard=guard)
        operation = asyncio.create_task(controller.submit(**arguments))
        await asyncio.wait_for(entered.wait(), 1)
        current[0] = False
        release.set()
        with pytest.raises(RuntimeError) as rejected:
            await operation
        assert rejected.value is rejection and sent == []
        device = controller._devices[lease["ptz_device_id"]]
        assert device.state == "holding" and device.geometry_safe is False
        current[0] = True
        with pytest.raises(PtzControlError):
            await controller.submit(**arguments)
        assert attempts == ["continuous_move"] and sent == []
        stopped = await controller.submit(lease_id=lease["lease_id"], fence=lease["fence"], command_id="stop-late",
            command={"kind": "stop", "pan_tilt": True, "zoom": True}, dispatch_guard=guard)
        assert stopped["accepted"] and sent == ["stop"]
    asyncio.run(scenario())


@pytest.mark.parametrize("next_command", [
    {"kind": "continuous_move", "pan": -.1, "timeout_s": .1},
    {"kind": "relative_move", "pan": -.1},
])
@pytest.mark.parametrize("deadline_elapsed", [False, True])
@pytest.mark.parametrize("stop_fails", [False, True])
def test_rejected_retarget_stops_an_already_running_continuous_move(tmp_path, next_command, deadline_elapsed, stop_fails):
    async def scenario():
        entered, release, stopped = asyncio.Event(), asyncio.Event(), asyncio.Event()
        sent = []
        current = [True]

        def guard():
            if not current[0]:
                raise RuntimeError("target expired during preparation")

        async def execute(**kwargs):
            if "dispatch_guard" in kwargs:
                entered.set()
                await release.wait()
                kwargs["dispatch_guard"]()
            sent.append(kwargs["command"]["kind"])
            if kwargs["command"]["kind"] == "stop":
                stopped.set()
                if stop_fails:
                    raise RuntimeError("stop failed")
            return {"ok": True}

        transport = _Transport()
        transport.execute = execute
        controller, _, _ = _controller(tmp_path, transport=transport)
        try:
            lease = await controller.acquire(camera_id="front", owner_kind="automation", owner_id="tracking")
            await controller.submit(lease_id=lease["lease_id"], fence=lease["fence"], command_id="moving",
                command={"kind": "continuous_move", "pan": .1, "timeout_s": .05})
            pending = asyncio.create_task(controller.submit(lease_id=lease["lease_id"], fence=lease["fence"],
                command_id="expired-retarget", command=next_command, dispatch_guard=guard))
            await asyncio.wait_for(entered.wait(), 1)
            if deadline_elapsed:
                await asyncio.sleep(.06)
                assert sent == ["continuous_move"]
            current[0] = False
            release.set()
            with pytest.raises(RuntimeError, match="target expired"):
                await pending
            await asyncio.wait_for(stopped.wait(), .3)
            assert sent == ["continuous_move", "stop"]
            snapshot = await controller.snapshot(camera_id="front", include_readiness=False)
            assert snapshot["active_lease"]["lease_id"] == lease["lease_id"]
            assert snapshot["state"] == ("fault" if stop_fails else "holding")
            assert snapshot["geometry_safe"] is False
            assert snapshot["last_automatic_stop"]["reason"] == "retarget_rejected"
            assert snapshot["last_automatic_stop"]["accepted"] is not stop_fails
        finally:
            await controller.shutdown()

    asyncio.run(scenario())


def test_continuous_updates_share_lease_and_stop_at_latest_command_deadline(tmp_path):
    async def scenario():
        controller, transport, _ = _controller(tmp_path)
        try:
            lease = await controller.acquire(camera_id="front", owner_kind="automation", owner_id="tracking")
            for index, (pan, timeout) in enumerate(((.1, 2.), (-.1, .05))):
                result = await controller.submit(lease_id=lease["lease_id"], fence=lease["fence"],
                    command_id=f"update-{index}", command={"kind": "continuous_move", "pan": pan, "timeout_s": timeout})
                assert result["accepted"] and result["lease_id"] == lease["lease_id"]
            watchdog = controller._devices[lease["ptz_device_id"]].continuous_watchdog_task
            await asyncio.wait_for(asyncio.shield(watchdog), .5)
            assert [call["command"]["kind"] for call in transport.calls] == ["continuous_move", "continuous_move", "stop"]
            assert [call["command"]["pan"] for call in transport.calls[:2]] == [.1, -.1]
            snapshot = await controller.snapshot(camera_id="front", include_readiness=False)
            assert snapshot["active_lease"]["lease_id"] == lease["lease_id"]
            assert snapshot["geometry_safe"] is False
        finally:
            await controller.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize("lost_control", ["expired", "fence"])
def test_transport_guard_rechecks_control_after_preparation(tmp_path, lost_control):
    async def scenario():
        clock, sent = _Clock(), []
        async def execute(**kwargs):
            if kwargs["command"]["kind"] == "stop":
                return {"ok": True}
            if lost_control == "expired":
                clock.now += 60
            else:
                controller._devices[lease["ptz_device_id"]].fence += 1
            kwargs["dispatch_guard"]()
            sent.append(kwargs["command"])
            return {"ok": True}
        transport = _Transport()
        transport.execute = execute
        controller, _, _ = _controller(tmp_path, transport=transport, clock=clock)
        lease = await controller.acquire(camera_id="front", owner_kind="automation", owner_id="tracking")
        with pytest.raises(PtzControlError, match="control changed before dispatch"):
            await controller.submit(lease_id=lease["lease_id"], fence=lease["fence"], command_id="late-control",
                command={"kind": "continuous_move", "pan": .1, "tilt": 0., "timeout_s": .1}, dispatch_guard=lambda: None)
        assert sent == []
    asyncio.run(scenario())


@pytest.mark.parametrize('change', ['none', 'configuration_before', 'configuration_after', 'expired', 'cancelled'])
def test_continuous_preparation_is_lease_bound_read_only_and_does_not_block_stop(tmp_path, change):
    async def scenario():
        transport, clock = _Transport(), _Clock()
        entered, release, drained = asyncio.Event(), asyncio.Event(), asyncio.Event()
        revision = ['one']
        context = object()

        async def prepare(**kwargs):
            assert kwargs['transport_context'] is context
            assert kwargs['camera_id'] == 'camera' and kwargs['camera_source_id'] == 'main'
            entered.set()
            try:
                await release.wait()
                return True
            finally:
                drained.set()

        controller = PtzController(
            state_path=tmp_path / 'ptz.json', resolve_device=lambda value: value,
            resolve_source=lambda camera, source: source or 'main',
            execute_command=transport.execute, get_status=transport.status,
            get_automation_readiness=lambda camera: True,
            resolve_transport_binding=lambda camera, source: PtzTransportBinding(revision[0], context),
            validate_transport_binding=lambda camera, source, binding: (binding.revision == revision[0], 'changed'),
            prepare_continuous_transport=prepare, time_func=clock, monotonic_func=clock)
        try:
            lease = await controller.acquire(camera_id='camera', owner_kind='manual', owner_id='test', ttl_s=15)
            transport.calls.clear()
            if change == 'configuration_before':
                revision[0] = 'two'
                with pytest.raises(PtzControlError):
                    await controller.prepare_continuous_move(lease_id=lease['lease_id'], fence=lease['fence'])
                assert not entered.is_set() and not transport.calls
                return
            task = asyncio.create_task(controller.prepare_continuous_move(
                lease_id=lease['lease_id'], fence=lease['fence']))
            await asyncio.wait_for(entered.wait(), .5)
            assert not transport.calls
            # The metadata request remains blocked while a real controller Stop
            # crosses the command queue. Preparation must never own that queue.
            receipt = await asyncio.wait_for(controller.submit(
                lease_id=lease['lease_id'], fence=lease['fence'], command_id='stop-during-prepare',
                command={'kind': 'stop', 'pan_tilt': True, 'zoom': True}), .5)
            assert receipt['accepted'] and not task.done()
            assert [call['command']['kind'] for call in transport.calls] == ['stop']
            if change == 'configuration_after':
                revision[0] = 'two'
            elif change == 'expired':
                clock.now += 16
            elif change == 'cancelled':
                task.cancel()
            release.set()
            if change in {'configuration_after', 'expired'}:
                with pytest.raises(PtzControlError):
                    await task
            elif change == 'cancelled':
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                assert await task == {'prepared': True}
            assert drained.is_set()
        finally:
            release.set()
            await controller.shutdown()
    asyncio.run(scenario())


def test_ptz_controller_manual_preempts_shared_device_automation_and_fences_old_lease(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        controller, transport, _clock = _controller(tmp_path)
        automation = await controller.acquire(
            camera_id="wide",
            camera_source_id="main",
            owner_kind="automation",
            owner_id="attention:event-1",
            ttl_s=30,
        )
        manual = await controller.acquire(
            camera_id="zoom",
            camera_source_id="zoom",
            owner_kind="manual",
            owner_id="manual:user",
            ttl_s=15,
        )

        assert automation["ptz_device_id"] == manual["ptz_device_id"] == "shared-head"
        assert int(manual["fence"]) > int(automation["fence"])
        with pytest.raises(PtzControlError, match="does not match"):
            await controller.snapshot(camera_id="wide", ptz_device_id="another-head")
        with pytest.raises(PtzControlError, match="Unknown or expired|Stale"):
            await controller.submit(
                lease_id=automation["lease_id"],
                fence=automation["fence"],
                command_id="old-command",
                command={"kind": "goto_preset", "preset_token": "door"},
            )

        result = await controller.submit(
            lease_id=manual["lease_id"],
            fence=manual["fence"],
            command_id="manual-command",
            command={"kind": "continuous_move", "pan": 0.5, "timeout_s": 0.25},
        )
        assert result["ok"] is True
        assert transport.calls[-1]["camera_id"] == "zoom"

    asyncio.run(scenario())


@pytest.mark.parametrize("command_kind", ["continuous_move", "relative_move"])
def test_ptz_controller_manual_preemption_stops_movement_before_grant(
    tmp_path: Path,
    command_kind: str,
) -> None:
    async def scenario() -> None:
        controller, transport, _clock = _controller(tmp_path)
        automation = await controller.acquire(
            camera_id="wide",
            owner_kind="automation",
            owner_id="attention:event-1",
            ttl_s=30,
        )
        await controller.submit(
            lease_id=automation["lease_id"],
            fence=automation["fence"],
            command_id="automation-movement",
            command={
                "kind": command_kind,
                "pan": 0.5,
                **({"timeout_s": 2.0} if command_kind == "continuous_move" else {}),
            },
        )

        transport.block = True
        manual_acquire = asyncio.create_task(
            controller.acquire(
                camera_id="zoom",
                owner_kind="manual",
                owner_id="manual:user",
                ttl_s=30,
            )
        )
        for _ in range(100):
            if transport.active:
                break
            await asyncio.sleep(0)
        assert transport.active == 1
        assert manual_acquire.done() is False
        during_stop = await controller.snapshot(
            ptz_device_id="shared-head",
            include_readiness=False,
        )
        assert during_stop["state"] == "stopping"
        assert during_stop["active_lease"] is None
        with pytest.raises(PtzControlError, match="stopping"):
            await controller.acquire(
                camera_id="wide",
                owner_kind="manual",
                owner_id="manual:other",
            )

        transport.release.set()
        manual = await manual_acquire
        assert [call["command"]["kind"] for call in transport.calls] == [
            command_kind,
            "stop",
        ]
        assert int(manual["fence"]) > int(automation["fence"])
        granted = await controller.snapshot(
            ptz_device_id="shared-head",
            include_readiness=False,
        )
        assert granted["state"] == "manual_override"
        assert granted["active_lease"]["lease_id"] == manual["lease_id"]

    asyncio.run(scenario())


@pytest.mark.parametrize("command_kind", ["continuous_move", "relative_move"])
def test_ptz_controller_manual_preemption_stop_failure_faults_without_grant(
    tmp_path: Path,
    command_kind: str,
) -> None:
    async def scenario() -> None:
        controller, transport, _clock = _controller(tmp_path)
        automation = await controller.acquire(
            camera_id="wide",
            owner_kind="automation",
            owner_id="attention:event-1",
            ttl_s=30,
        )
        await controller.submit(
            lease_id=automation["lease_id"],
            fence=automation["fence"],
            command_id="automation-movement",
            command={
                "kind": command_kind,
                "pan": 0.5,
                **({"timeout_s": 2.0} if command_kind == "continuous_move" else {}),
            },
        )
        transport.fail = True

        with pytest.raises(PtzControlError, match="transport failed"):
            await controller.acquire(
                camera_id="zoom",
                owner_kind="manual",
                owner_id="manual:user",
                ttl_s=30,
            )
        snapshot = await controller.snapshot(
            ptz_device_id="shared-head",
            include_readiness=False,
        )
        assert snapshot["state"] == "fault"
        assert snapshot["active_lease"] is None
        assert snapshot["fault"] == {"message": "manual_preemption_stop: transport failed"}

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "command, conflicting_command",
    [
        (
            {"kind": "goto_preset", "preset_token": "home"},
            {"kind": "goto_preset", "preset_token": "door"},
        ),
        ({"kind": "relative_move", "pan": 0.1}, {"kind": "relative_move", "pan": 0.2}),
    ],
)
def test_ptz_controller_serializes_commands_and_deduplicates_command_id(
    tmp_path: Path, command: dict[str, Any], conflicting_command: dict[str, Any]
) -> None:
    async def scenario() -> None:
        controller, transport, _clock = _controller(tmp_path)
        lease = await controller.acquire(
            camera_id="wide",
            owner_kind="manual",
            owner_id="manual:user",
            ttl_s=30,
        )
        transport.block = True
        first = asyncio.create_task(
            controller.submit(
                lease_id=lease["lease_id"],
                fence=lease["fence"],
                command_id="same",
                command=command,
            )
        )
        second = asyncio.create_task(
            controller.submit(
                lease_id=lease["lease_id"],
                fence=lease["fence"],
                command_id="same",
                command=command,
            )
        )
        await asyncio.sleep(0)
        transport.release.set()
        first_result, second_result = await asyncio.gather(first, second)

        assert len(transport.calls) == 1
        assert transport.max_active == 1
        assert {first_result["idempotent"], second_result["idempotent"]} == {False, True}
        with pytest.raises(PtzControlError, match="different PTZ command"):
            await controller.submit(
                lease_id=lease["lease_id"],
                fence=lease["fence"],
                command_id="same",
                command=conflicting_command,
            )
        assert len(transport.calls) == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("renewal", ["renew", "reacquire", "reacquire_extended", "shorten"])
def test_maximum_lease_duration_cannot_be_extended(tmp_path, renewal):
    async def scenario():
        wall, monotonic = _Clock(), _Clock()
        controller, transport, _ = _controller(tmp_path, clock=wall, monotonic_clock=monotonic)
        arguments = dict(camera_id="wide", owner_kind="automation", owner_id="campaign", ttl_s=30)
        lease = await controller.acquire(**arguments, maximum_duration_s=10)
        assert lease["expires_at"] == wall.now + 10
        monotonic.now += 4
        wall.now -= 100
        if renewal == "renew":
            renewed = await controller.renew(lease_id=lease["lease_id"], fence=lease["fence"], ttl_s=30)
        else:
            options = {"maximum_duration_s": 30 if renewal == "reacquire_extended" else 2} if renewal != "reacquire" else {}
            renewed = await controller.acquire(**arguments, **options)
        remaining = 2 if renewal == "shorten" else 6
        assert renewed["expires_at"] == wall.now + remaining
        assert renewed["lease_id"] == lease["lease_id"] and renewed["fence"] == lease["fence"]
        monotonic.now += remaining
        with pytest.raises(PtzControlError, match="Unknown or expired"):
            await controller.submit(lease_id=lease["lease_id"], fence=lease["fence"],
                command_id="late-move", command={"kind": "goto_preset", "preset_token": "target"})
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert [call["command"]["kind"] for call in transport.calls] == ["stop"]
        await controller.shutdown()
    asyncio.run(scenario())


@pytest.mark.parametrize("duration", [0, -1, True, float("nan"), float("inf"), "invalid"])
def test_maximum_lease_duration_rejects_invalid_input_before_control(tmp_path, duration):
    async def scenario():
        controller, transport, _ = _controller(tmp_path)
        with pytest.raises(PtzControlError, match="maximum_duration_s"):
            await controller.acquire(camera_id="wide", owner_kind="automation", owner_id="campaign",
                maximum_duration_s=duration)
        assert not transport.calls
        assert (await controller.snapshot(camera_id="wide"))["active_lease"] is None
        await controller.shutdown()
    asyncio.run(scenario())


def test_maximum_lease_duration_includes_discovery_delay(tmp_path):
    async def scenario():
        controller, transport, clock = _controller(tmp_path)
        async def delayed_readiness(camera_id):
            clock.now += 11
            return True
        controller._get_automation_readiness = delayed_readiness
        with pytest.raises(PtzControlError, match="maximum lease duration"):
            await controller.acquire(camera_id="wide", owner_kind="automation", owner_id="campaign",
                maximum_duration_s=10)
        assert not transport.calls
        assert (await controller.snapshot(camera_id="wide"))["active_lease"] is None
        await controller.shutdown()
    asyncio.run(scenario())


def test_lease_renewal_rechecks_expiry_after_waiting_for_control_lock(tmp_path):
    async def scenario():
        controller, transport, clock = _controller(tmp_path)
        lease = await controller.acquire(camera_id="wide", owner_kind="automation", owner_id="campaign",
            ttl_s=30, maximum_duration_s=10)
        async with controller._lock:
            pending = asyncio.create_task(controller.renew(
                lease_id=lease["lease_id"], fence=lease["fence"], ttl_s=30))
            await asyncio.sleep(0)
            assert not pending.done()
            clock.now += 10
        with pytest.raises(PtzControlError, match="Unknown or expired"):
            await pending
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert [call["command"]["kind"] for call in transport.calls] == ["stop"]
        await controller.shutdown()
    asyncio.run(scenario())


def test_maximum_lease_duration_expiring_during_preemption_grants_no_new_control(tmp_path):
    async def scenario():
        controller, transport, clock = _controller(tmp_path)
        lease = await controller.acquire(camera_id="wide", owner_kind="automation", owner_id="previous")
        await controller.submit(lease_id=lease["lease_id"], fence=lease["fence"],
            command_id="previous-move", command={"kind": "goto_preset", "preset_token": "target"})
        transport.block = True
        pending = asyncio.create_task(controller.acquire(camera_id="wide", owner_kind="manual",
            owner_id="campaign", maximum_duration_s=2))
        for _ in range(20):
            if len(transport.calls) == 2:
                break
            await asyncio.sleep(0)
        assert [call["command"]["kind"] for call in transport.calls] == ["goto_preset", "stop"]
        assert not pending.done()
        clock.now += 3
        transport.release.set()
        with pytest.raises(PtzControlError, match="maximum lease duration"):
            await pending
        snapshot = await controller.snapshot(camera_id="wide")
        assert snapshot["active_lease"] is None
        assert snapshot["state"] == "fault"
        await controller.shutdown()
    asyncio.run(scenario())


def test_ptz_controller_expiry_and_restart_invalidate_leases_without_replay(tmp_path: Path) -> None:
    async def scenario() -> None:
        controller, transport, clock = _controller(tmp_path)
        lease = await controller.acquire(
            camera_id="wide",
            owner_kind="automation",
            owner_id="attention:event-1",
            ttl_s=1,
        )
        clock.now += 2
        with pytest.raises(PtzControlError, match="Unknown or expired"):
            await controller.renew(lease_id=lease["lease_id"], fence=lease["fence"], ttl_s=10)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert [call["command"]["kind"] for call in transport.calls] == ["stop"]

        next_controller, _same_transport, _same_clock = _controller(
            tmp_path, transport=transport, clock=clock
        )
        replacement = await next_controller.acquire(
            camera_id="wide",
            owner_kind="automation",
            owner_id="attention:event-2",
            ttl_s=10,
        )
        assert int(replacement["fence"]) > int(lease["fence"])
        with pytest.raises(PtzControlError, match="Unknown or expired"):
            await next_controller.submit(
                lease_id=lease["lease_id"],
                fence=lease["fence"],
                command_id="stale-after-restart",
                command={"kind": "goto_preset", "preset_token": "home"},
            )

    asyncio.run(scenario())


def test_ptz_controller_restart_refuses_to_replay_recorded_command_id(tmp_path: Path) -> None:
    async def scenario() -> None:
        controller, transport, clock = _controller(tmp_path)
        lease = await controller.acquire(
            camera_id="wide",
            owner_kind="automation",
            owner_id="attention:event-1",
            ttl_s=30,
        )
        await controller.submit(
            lease_id=lease["lease_id"],
            fence=lease["fence"],
            command_id="durable-command-id",
            command={"kind": "goto_preset", "preset_token": "door"},
        )
        assert len(transport.calls) == 1

        restarted, _transport, _clock = _controller(
            tmp_path,
            transport=transport,
            clock=clock,
        )
        replacement = await restarted.acquire(
            camera_id="wide",
            owner_kind="automation",
            owner_id="attention:event-2",
            ttl_s=30,
        )
        with pytest.raises(PtzControlError, match="will not be replayed"):
            await restarted.submit(
                lease_id=replacement["lease_id"],
                fence=replacement["fence"],
                command_id="durable-command-id",
                command={"kind": "goto_preset", "preset_token": "door"},
            )
        assert len(transport.calls) == 1

    asyncio.run(scenario())


def test_ptz_controller_faults_closed_and_emergency_stop_recovers(tmp_path: Path) -> None:
    async def scenario() -> None:
        controller, transport, _clock = _controller(tmp_path)
        lease = await controller.acquire(
            camera_id="wide",
            owner_kind="automation",
            owner_id="attention:event-1",
            ttl_s=30,
        )
        transport.fail = True
        with pytest.raises(PtzControlError, match="transport failed"):
            await controller.submit(
                lease_id=lease["lease_id"],
                fence=lease["fence"],
                command_id="fails",
                command={"kind": "goto_preset", "preset_token": "door"},
            )
        snapshot = await controller.snapshot(camera_id="wide")
        assert snapshot["state"] == "fault"
        assert snapshot["fault"] == {"message": "transport failed"}
        assert snapshot["move_status"] == "UNKNOWN"
        assert snapshot["geometry_safe"] is False
        with pytest.raises(PtzControlError, match="faulted"):
            await controller.acquire(
                camera_id="wide",
                owner_kind="manual",
                owner_id="manual:user",
            )

        refreshed = await controller.snapshot(camera_id="wide", refresh_physical=True)
        assert refreshed["move_status"] == "IDLE"
        assert refreshed["pose"] == {"pan": 0.1, "tilt": -0.2, "zoom": 0.3}
        assert refreshed["geometry_safe"] is False

        transport.fail = False
        stopped = await controller.emergency_stop(camera_id="wide")
        assert stopped["ok"] is True
        recovered = await controller.snapshot(camera_id="wide")
        assert recovered["state"] == "idle"
        assert recovered["active_lease"] is None
        assert recovered["fault"] is None

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["timeout", "device_fault"])
def test_emergency_stop_logs_classified_failure_without_transport_secrets(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, failure: str,
) -> None:
    async def scenario() -> None:
        class FailedStop(_Transport):
            async def execute(self, **kwargs: Any) -> dict[str, Any]:
                self.calls.append(dict(kwargs))
                if failure == "timeout":
                    await asyncio.Event().wait()
                raise OnvifError("SOAP Fault at http://private-user:private-password@camera")

        transport = FailedStop()
        controller, _, _ = _controller(tmp_path, transport=transport)
        controller._stop_command_timeout_s = 0.1
        with pytest.raises(PtzControlError):
            await controller.emergency_stop(camera_id="wide")
        snapshot = await controller.snapshot(camera_id="wide")
        assert snapshot["state"] == "fault"
        assert snapshot["geometry_safe"] is False
        assert len(transport.calls) == 1
        records = [record for record in caplog.records if record.message.startswith("PTZ Stop failed:")]
        assert len(records) == 1
        record = records[0]
        code, stage, elapsed, timeout = record.args
        assert code == (
            "transport_timeout" if failure == "timeout" else "onvif_fault"
        )
        assert stage == (
            "command_dispatch" if failure == "timeout" else "device_response"
        )
        assert elapsed >= 0
        assert timeout == 0.1
        assert record.exc_info is None
        assert "private-password" not in repr(record.__dict__)

    asyncio.run(scenario())


class _HttpFailure(RuntimeError):
    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code


@pytest.mark.parametrize(
    ("failure_factory", "expected_code", "expected_stage"),
    [
        (
            lambda: TimeoutError("http://admin:secret@camera/timeout"),
            PtzFailureCode.TRANSPORT_TIMEOUT,
            PtzFailureStage.COMMAND_DISPATCH,
        ),
        (
            lambda: _HttpFailure(503, "http://admin:secret@camera/http"),
            PtzFailureCode.HTTP_ERROR,
            PtzFailureStage.DEVICE_RESPONSE,
        ),
        (
            lambda: OnvifError("ter:InvalidArgVal http://admin:secret@camera/onvif"),
            PtzFailureCode.ONVIF_FAULT,
            PtzFailureStage.DEVICE_RESPONSE,
        ),
        (
            lambda: ConnectionError("http://admin:secret@camera/transport"),
            PtzFailureCode.TRANSPORT_ERROR,
            PtzFailureStage.COMMAND_DISPATCH,
        ),
        (
            lambda: _HttpFailure(400, "http://admin:secret@camera/rejected"),
            PtzFailureCode.DEVICE_REJECTED,
            PtzFailureStage.DEVICE_RESPONSE,
        ),
        (
            lambda: PtzControlError("http://admin:secret@camera/controller"),
            PtzFailureCode.CONTROLLER_ERROR,
            PtzFailureStage.CONTROLLER_VALIDATION,
        ),
        (
            lambda: ValueError("http://admin:secret@camera/unknown"),
            PtzFailureCode.UNKNOWN,
            PtzFailureStage.COMMAND_DISPATCH,
        ),
    ],
)
def test_ptz_controller_persists_only_sanitized_execution_failure_diagnostics(
    tmp_path: Path,
    failure_factory,
    expected_code: PtzFailureCode,
    expected_stage: PtzFailureStage,
) -> None:
    async def scenario() -> None:
        class FailingTransport(_Transport):
            async def execute(self, **kwargs: Any) -> dict[str, Any]:
                self.calls.append(dict(kwargs))
                raise failure_factory()

        transport = FailingTransport()
        controller, _transport, _clock = _controller(tmp_path, transport=transport)
        lease = await controller.acquire(
            camera_id="wide",
            owner_kind="automation",
            owner_id="panorama:test",
            ttl_s=30,
        )
        command = {"kind": "goto_preset", "preset_token": "door"}
        with pytest.raises(PtzControlError) as raised:
            await controller.submit(
                lease_id=lease["lease_id"],
                fence=lease["fence"],
                command_id="classified-failure",
                command=command,
            )
        assert raised.value.failure_code == expected_code.value
        assert raised.value.failure_stage == expected_stage.value

        persisted = json.loads((tmp_path / "ptz-control.json").read_text(encoding="utf-8"))
        receipt = persisted["command_ids"]["shared-head"]["classified-failure"]
        assert receipt["failure_code"] == expected_code.value
        assert receipt["failure_stage"] == expected_stage.value
        serialized = json.dumps(persisted)
        assert "admin" not in serialized
        assert "secret" not in serialized
        assert "http://" not in serialized

        with pytest.raises(PtzControlError) as repeated:
            await controller.submit(
                lease_id=lease["lease_id"],
                fence=lease["fence"],
                command_id="classified-failure",
                command=command,
            )
        assert repeated.value.failure_code == expected_code.value
        assert repeated.value.failure_stage == expected_stage.value

    asyncio.run(scenario())


def test_ptz_controller_expected_emergency_stop_preserves_new_manual_lease(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        controller, transport, _clock = _controller(tmp_path)
        automation = await controller.acquire(
            camera_id="wide",
            owner_kind="automation",
            owner_id="attention:event-1",
            ttl_s=30,
        )
        observed_lease_id = str(automation["lease_id"])
        observed_fence = int(automation["fence"])

        manual = await controller.acquire(
            camera_id="zoom",
            owner_kind="manual",
            owner_id="manual:user",
            ttl_s=30,
        )
        assert transport.calls == []

        with pytest.raises(PtzControlError, match="ownership mismatch"):
            await controller.emergency_stop(
                camera_id="wide",
                expected_lease_id=observed_lease_id,
                expected_fence=observed_fence,
            )

        after = await controller.snapshot(
            ptz_device_id="shared-head",
            include_readiness=False,
        )
        assert transport.calls == []
        assert after["state"] == "manual_override"
        assert after["active_lease"] == manual
        assert int(after["active_lease"]["fence"]) > observed_fence

    asyncio.run(scenario())


def test_ptz_controller_expected_emergency_stop_revokes_matching_lease(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        controller, transport, _clock = _controller(tmp_path)
        automation = await controller.acquire(
            camera_id="wide",
            owner_kind="automation",
            owner_id="attention:event-1",
            ttl_s=30,
        )

        stopped = await controller.emergency_stop(
            camera_id="wide",
            expected_lease_id=automation["lease_id"],
            expected_fence=automation["fence"],
        )

        assert stopped["ok"] is True
        assert int(stopped["fence"]) > int(automation["fence"])
        assert [call["command"]["kind"] for call in transport.calls] == ["stop"]
        after = await controller.snapshot(
            ptz_device_id="shared-head",
            include_readiness=False,
        )
        assert after["state"] == "idle"
        assert after["active_lease"] is None

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("expected_lease_id", "expected_fence"),
    [("lease-only", None), (None, 1)],
)
def test_ptz_controller_expected_emergency_stop_requires_complete_ownership(
    tmp_path: Path,
    expected_lease_id: str | None,
    expected_fence: int | None,
) -> None:
    async def scenario() -> None:
        controller, transport, _clock = _controller(tmp_path)
        with pytest.raises(PtzControlError, match="must be provided together"):
            await controller.emergency_stop(
                camera_id="wide",
                expected_lease_id=expected_lease_id,
                expected_fence=expected_fence,
            )
        assert transport.calls == []

    asyncio.run(scenario())


def test_ptz_controller_expected_emergency_stop_rejects_empty_lease_identifier(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        controller, transport, _clock = _controller(tmp_path)
        with pytest.raises(PtzControlError, match="expected_lease_id is required"):
            await controller.emergency_stop(
                camera_id="wide",
                expected_lease_id="",
                expected_fence=1,
            )
        assert transport.calls == []

    asyncio.run(scenario())


def test_ptz_controller_expected_emergency_stop_unknown_lease_creates_no_runtime(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        controller, transport, _clock = _controller(tmp_path)
        with pytest.raises(PtzControlError, match="ownership mismatch"):
            await controller.emergency_stop(
                camera_id="wide",
                expected_lease_id="missing-lease",
                expected_fence=1,
            )
        assert transport.calls == []
        assert controller._devices == {}  # noqa: SLF001
        assert controller._camera_device_bindings == {}  # noqa: SLF001

    asyncio.run(scenario())


def test_ptz_controller_pins_transport_until_old_lease_is_stopped_and_released(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        transport = _Transport()
        configured = {
            "revision": "revision-A",
            "endpoint": "device-A",
            "password": "secret-A",
        }

        def resolve_binding(_camera_id: str, _source_id: str) -> PtzTransportBinding:
            return PtzTransportBinding(
                revision=str(configured["revision"]),
                context=dict(configured),
            )

        def validate_binding(
            _camera_id: str,
            _source_id: str,
            binding: PtzTransportBinding,
        ) -> tuple[bool, str]:
            current = binding.revision == configured["revision"]
            return current, "current" if current else "configuration_changed"

        controller = PtzController(
            state_path=tmp_path / "ptz-control.json",
            resolve_device=lambda camera_id: camera_id,
            resolve_source=lambda _camera_id, source_id: source_id or "main",
            resolve_transport_binding=resolve_binding,
            validate_transport_binding=validate_binding,
            execute_command=transport.execute,
            get_status=transport.status,
            get_automation_readiness=lambda _camera_id: True,
        )
        lease_a = await controller.acquire(
            camera_id="front",
            owner_kind="automation",
            owner_id="attention:event-1",
            ttl_s=30,
        )
        public_snapshot = await controller.snapshot(
            ptz_device_id="front",
            include_readiness=False,
        )
        assert "secret-A" not in json.dumps(lease_a)
        assert "secret-A" not in json.dumps(public_snapshot)
        assert "secret-A" not in (tmp_path / "ptz-control.json").read_text(encoding="utf-8")

        await controller.submit(
            lease_id=lease_a["lease_id"],
            fence=lease_a["fence"],
            command_id="continuous-on-a",
            command={"kind": "continuous_move", "pan": 0.25, "timeout_s": 2.0},
        )
        configured.update(
            revision="revision-B",
            endpoint="device-B",
            password="secret-B",
        )

        mismatched_snapshot = await controller.snapshot(
            camera_id="front",
            refresh_physical=True,
        )
        assert mismatched_snapshot["transport_binding_current"] is False
        assert mismatched_snapshot["transport_binding_reason"] == "configuration_changed"
        assert mismatched_snapshot["physical_status_validity"] == "transport_invalidated"
        assert mismatched_snapshot["last_physical_read"] is None
        assert mismatched_snapshot["geometry_safe"] is False
        assert mismatched_snapshot["automation_ready"] is False
        assert transport.status_calls == 0

        with pytest.raises(PtzControlError, match="transport configuration changed"):
            await controller.submit(
                lease_id=lease_a["lease_id"],
                fence=lease_a["fence"],
                command_id="blocked-move-on-b",
                command={"kind": "goto_preset", "preset_token": "door"},
            )
        assert [call["transport_context"]["endpoint"] for call in transport.calls] == ["device-A"]

        await controller.submit(
            lease_id=lease_a["lease_id"],
            fence=lease_a["fence"],
            command_id="stop-old-a",
            command={"kind": "stop"},
        )
        assert [call["transport_context"]["endpoint"] for call in transport.calls] == [
            "device-A",
            "device-A",
        ]
        await controller.release(
            lease_id=lease_a["lease_id"],
            fence=lease_a["fence"],
        )

        lease_b = await controller.acquire(
            camera_id="front",
            owner_kind="automation",
            owner_id="attention:event-2",
            ttl_s=30,
        )
        await controller.submit(
            lease_id=lease_b["lease_id"],
            fence=lease_b["fence"],
            command_id="move-new-b",
            command={"kind": "goto_preset", "preset_token": "door"},
        )
        assert [call["transport_context"]["endpoint"] for call in transport.calls] == [
            "device-A",
            "device-A",
            "device-B",
        ]

    asyncio.run(scenario())


def test_ptz_controller_emergency_stop_uses_known_context_after_camera_is_disabled(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        transport = _Transport()
        enabled = {"value": True}
        resolver_calls = {"device": 0, "source": 0}

        def resolve_device(camera_id: str) -> str:
            resolver_calls["device"] += 1
            if not enabled["value"]:
                raise PtzControlError("camera disabled")
            return camera_id

        def resolve_source(_camera_id: str, source_id: str) -> str:
            resolver_calls["source"] += 1
            if not enabled["value"]:
                raise PtzControlError("camera disabled")
            return source_id or "main"

        controller = PtzController(
            state_path=tmp_path / "ptz-control.json",
            resolve_device=resolve_device,
            resolve_source=resolve_source,
            execute_command=transport.execute,
            get_status=transport.status,
            get_automation_readiness=lambda _camera_id: True,
        )
        lease = await controller.acquire(
            camera_id="front",
            owner_kind="manual",
            owner_id="manual:user",
            ttl_s=30,
        )
        transport.fail = True
        with pytest.raises(PtzControlError, match="transport failed"):
            await controller.submit(
                lease_id=lease["lease_id"],
                fence=lease["fence"],
                command_id="fault-before-disable",
                command={"kind": "goto_preset", "preset_token": "door"},
            )
        resolver_count_before_disable = dict(resolver_calls)
        enabled["value"] = False
        transport.fail = False

        stopped = await controller.emergency_stop(camera_id="front")
        assert stopped["ok"] is True
        assert resolver_calls == resolver_count_before_disable
        assert [call["command"]["kind"] for call in transport.calls] == [
            "goto_preset",
            "stop",
        ]
        recovered = await controller.snapshot(
            ptz_device_id="front",
            include_readiness=False,
        )
        assert recovered["state"] == "idle"
        assert recovered["active_lease"] is None

    asyncio.run(scenario())


def test_ptz_controller_motion_gate_is_cached_settled_and_not_cleared_by_release(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        controller, transport, clock = _controller(tmp_path)
        lease = await controller.acquire(
            camera_id="wide",
            owner_kind="automation",
            owner_id="attention:event-1",
            ttl_s=30,
        )

        initial = await controller.snapshot(camera_id="wide")
        assert initial["move_status"] == "UNKNOWN"
        assert initial["geometry_safe"] is False
        assert transport.status_calls == 0

        settling = await controller.snapshot(camera_id="wide", refresh_physical=True)
        assert settling["move_status"] == "IDLE"
        assert settling["motion_state"] == "settling"
        assert settling["idle_observations"] == 1
        assert settling["geometry_safe"] is False
        assert transport.status_calls == 1

        clock.now += 0.3
        confirmed_idle = await controller.snapshot(camera_id="wide", refresh_physical=True)
        assert confirmed_idle["motion_state"] == "settling"
        assert confirmed_idle["idle_observations"] == 2
        assert confirmed_idle["geometry_safe"] is False
        assert transport.status_calls == 2

        clock.now += 0.8
        stable = await controller.snapshot(camera_id="wide")
        assert stable["motion_state"] == "stable"
        assert stable["geometry_safe"] is True
        assert transport.status_calls == 2

        submitted = await controller.submit(
            lease_id=lease["lease_id"],
            fence=lease["fence"],
            command_id="goto-door",
            command={"kind": "goto_preset", "preset_token": "door"},
        )
        assert submitted["accepted"] is True
        assert submitted["motion_epoch"] == 1
        moving = await controller.snapshot(camera_id="wide")
        assert moving["motion_epoch"] == 1
        assert moving["geometry_safe"] is False
        assert moving["physical_status_validity"] == "motion_invalidated"
        assert moving["last_physical_read"] == stable["last_physical_read"]
        assert moving["last_physical_read"]["motion_epoch"] == 0
        assert moving["last_command"] == {
            "command_id": "goto-door",
            "kind": "goto_preset",
            "preset_token": "door",
        }

        wide_refresh, zoom_refresh = await asyncio.gather(
            controller.snapshot(camera_id="wide", refresh_physical=True),
            controller.snapshot(camera_id="zoom", refresh_physical=True),
        )
        assert transport.status_calls == 3
        assert wide_refresh["ptz_device_id"] == zoom_refresh["ptz_device_id"] == "shared-head"
        assert wide_refresh["motion_state"] == zoom_refresh["motion_state"] == "settling"

        await controller.release(lease_id=lease["lease_id"], fence=lease["fence"])
        released = await controller.snapshot(camera_id="wide")
        assert released["state"] == "idle"
        assert released["geometry_safe"] is False
        assert released["motion_epoch"] == moving["motion_epoch"]
        assert submitted["ok"] is True

    asyncio.run(scenario())


def test_ptz_controller_explicit_device_fast_snapshot_skips_configuration_callbacks(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        calls = {"device": 0, "source": 0, "readiness": 0}
        transport = _Transport()

        def resolve_device(camera_id: str) -> str:
            calls["device"] += 1
            return f"head:{camera_id}"

        def resolve_source(_camera_id: str, source_id: str) -> str:
            calls["source"] += 1
            return source_id or "main"

        def readiness(_camera_id: str) -> bool:
            calls["readiness"] += 1
            return True

        controller = PtzController(
            state_path=tmp_path / "ptz-control.json",
            resolve_device=resolve_device,
            resolve_source=resolve_source,
            execute_command=transport.execute,
            get_status=transport.status,
            get_automation_readiness=readiness,
        )

        local = await controller.snapshot(
            camera_id="wide",
            source_id="main",
            ptz_device_id="shared-head",
            include_readiness=False,
        )
        assert calls == {"device": 0, "source": 0, "readiness": 0}
        assert transport.status_calls == 0
        assert local["automation_ready"] is None
        assert local["automation_ready_reason"] == "not_requested"

        await controller.snapshot(
            camera_id="wide",
            source_id="main",
            ptz_device_id="shared-head",
            refresh_physical=True,
            include_readiness=False,
        )
        assert calls == {"device": 0, "source": 0, "readiness": 0}
        assert transport.status_calls == 1

    asyncio.run(scenario())


def test_ptz_controller_requires_explicit_exclusive_control_for_automation(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        transport = _Transport()

        controller = PtzController(
            state_path=tmp_path / "ptz-control.json",
            resolve_device=lambda camera_id: camera_id,
            resolve_source=lambda _camera_id, source_id: (
                "" if source_id == "missing" else source_id or "main"
            ),
            execute_command=transport.execute,
            get_status=transport.status,
            get_automation_readiness=lambda _camera_id: {
                "ready": False,
                "reason": "native_tracking_and_automatic_return_not_confirmed_disabled",
            },
        )
        with pytest.raises(PtzControlError, match="not ready"):
            await controller.acquire(
                camera_id="front",
                owner_kind="automation",
                owner_id="attention:event-1",
            )
        with pytest.raises(PtzControlError, match="camera_source_id is required"):
            await controller.acquire(
                camera_id="front",
                source_id="missing",
                owner_kind="manual",
                owner_id="manual:user",
            )

        manual = await controller.acquire(
            camera_id="front",
            owner_kind="manual",
            owner_id="manual:user",
        )
        assert manual["owner_kind"] == "manual"
        snapshot = await controller.snapshot(camera_id="front")
        assert snapshot["automation_ready"] is False
        assert snapshot["automation_ready_reason"] == (
            "native_tracking_and_automatic_return_not_confirmed_disabled"
        )

    asyncio.run(scenario())


def test_ptz_controller_revalidates_automation_readiness_before_transport(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        transport = _Transport()
        readiness = {"ready": True, "reason": "exclusive_control_confirmed"}
        controller = PtzController(
            state_path=tmp_path / "ptz-control.json",
            resolve_device=lambda camera_id: camera_id,
            resolve_source=lambda _camera_id, source_id: source_id or "main",
            execute_command=transport.execute,
            get_status=transport.status,
            get_automation_readiness=lambda _camera_id: dict(readiness),
        )
        lease = await controller.acquire(
            camera_id="front",
            camera_source_id="main",
            owner_kind="automation",
            owner_id="attention:event-1",
        )

        readiness.update(
            ready=False,
            reason="native_tracking_and_automatic_return_not_confirmed_disabled",
        )
        with pytest.raises(PtzControlError, match="Automation PTZ control is not ready"):
            await controller.submit(
                lease_id=lease["lease_id"],
                fence=lease["fence"],
                command_id="goto-after-revocation",
                command={"kind": "goto_preset", "preset_token": "driveway"},
            )

        assert transport.calls == []
        snapshot = await controller.snapshot(camera_id="front", include_readiness=False)
        assert snapshot["state"] == "acquired"
        assert snapshot["active_lease"]["lease_id"] == lease["lease_id"]
        assert snapshot["last_command"] is None

        stopped = await controller.submit(
            lease_id=lease["lease_id"],
            fence=lease["fence"],
            command_id="stop-after-revocation",
            command={"kind": "stop"},
        )
        assert stopped["accepted"] is True
        assert [call["command"]["kind"] for call in transport.calls] == ["stop"]

    asyncio.run(scenario())


def test_ptz_controller_queued_duplicate_returns_cached_after_readiness_revocation(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        transport = _Transport()
        readiness = {"ready": True, "reason": "exclusive_control_confirmed"}
        readiness_calls = 0

        def get_readiness(_camera_id: str) -> dict[str, Any]:
            nonlocal readiness_calls
            readiness_calls += 1
            return dict(readiness)

        controller = PtzController(
            state_path=tmp_path / "ptz-control.json",
            resolve_device=lambda camera_id: camera_id,
            resolve_source=lambda _camera_id, source_id: source_id or "main",
            execute_command=transport.execute,
            get_status=transport.status,
            get_automation_readiness=get_readiness,
        )
        lease = await controller.acquire(
            camera_id="front",
            camera_source_id="main",
            owner_kind="automation",
            owner_id="attention:event-1",
        )
        transport.block = True
        first = asyncio.create_task(
            controller.submit(
                lease_id=lease["lease_id"],
                fence=lease["fence"],
                command_id="same-after-revocation",
                command={"kind": "goto_preset", "preset_token": "driveway"},
            )
        )
        for _ in range(100):
            if transport.active:
                break
            await asyncio.sleep(0)
        assert transport.active == 1

        duplicate = asyncio.create_task(
            controller.submit(
                lease_id=lease["lease_id"],
                fence=lease["fence"],
                command_id="same-after-revocation",
                command={"kind": "goto_preset", "preset_token": "driveway"},
            )
        )
        await asyncio.sleep(0)
        readiness.update(
            ready=False,
            reason="native_tracking_and_automatic_return_not_confirmed_disabled",
        )
        transport.release.set()
        first_result, duplicate_result = await asyncio.gather(first, duplicate)

        assert len(transport.calls) == 1
        assert readiness_calls == 2
        assert first_result["idempotent"] is False
        assert duplicate_result["idempotent"] is True

    asyncio.run(scenario())


def test_ptz_controller_rejects_runtime_camera_device_rebinding(tmp_path: Path) -> None:
    async def scenario() -> None:
        binding = {"front": "head-one"}
        transport = _Transport()
        controller = PtzController(
            state_path=tmp_path / "ptz-control.json",
            resolve_device=lambda camera_id: binding[camera_id],
            resolve_source=lambda _camera_id, source_id: source_id or "main",
            execute_command=transport.execute,
            get_status=transport.status,
            get_automation_readiness=lambda _camera_id: True,
        )

        await controller.snapshot(camera_id="front")
        binding["front"] = "head-two"
        with pytest.raises(PtzControlError, match="restart is required"):
            await controller.snapshot(camera_id="front")

    asyncio.run(scenario())


def test_ptz_controller_discards_physical_status_read_from_an_old_motion_epoch(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        controller, transport, _clock = _controller(tmp_path)
        lease = await controller.acquire(
            camera_id="wide",
            owner_kind="manual",
            owner_id="manual:user",
            ttl_s=30,
        )
        transport.block_status = True
        refresh = asyncio.create_task(controller.snapshot(camera_id="wide", refresh_physical=True))
        await asyncio.wait_for(transport.status_started.wait(), timeout=1)

        await controller.submit(
            lease_id=lease["lease_id"],
            fence=lease["fence"],
            command_id="move-during-status-read",
            command={"kind": "goto_preset", "preset_token": "door"},
        )
        transport.status_release.set()
        snapshot = await refresh

        assert transport.status_calls == 1
        assert snapshot["motion_epoch"] == 1
        assert snapshot["move_status"] == "UNKNOWN"
        assert snapshot["pose"] is None
        assert snapshot["last_physical_read"] is None
        assert snapshot["geometry_safe"] is False

    asyncio.run(scenario())


def test_ptz_controller_physical_status_expires_after_maximum_age(tmp_path: Path) -> None:
    async def scenario() -> None:
        controller, transport, clock = _controller(tmp_path)
        await controller.acquire(
            camera_id="wide",
            owner_kind="manual",
            owner_id="manual:user",
            ttl_s=30,
        )
        await controller.snapshot(camera_id="wide", refresh_physical=True)
        clock.now += 0.3
        await controller.snapshot(camera_id="wide", refresh_physical=True)
        clock.now += 0.8
        stable = await controller.snapshot(camera_id="wide")
        assert stable["geometry_safe"] is True

        clock.now += 0.8
        stale = await controller.snapshot(camera_id="wide")
        assert stale["move_status"] == "UNKNOWN"
        assert stale["motion_state"] == "unknown"
        assert stale["idle_observations"] == 0
        assert stale["physical_status_validity"] == "expired"
        assert stale["last_physical_read"] == stable["last_physical_read"]
        assert stale["last_physical_read"]["move_status"] == "IDLE"
        assert stale["geometry_safe"] is False
        assert transport.status_calls == 2

    asyncio.run(scenario())


class _DelayedStatusTransport(_Transport):
    def __init__(self, clock: _Clock) -> None:
        super().__init__()
        self.clock = clock
        self.delay_s = 0.0

    async def status(self, **kwargs: Any) -> dict[str, Any]:
        sample = await super().status(**kwargs)
        self.clock.now += self.delay_s
        return sample


def test_ptz_status_expires_from_read_start_but_settles_and_throttles_from_completion(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        clock = _Clock()
        transport = _DelayedStatusTransport(clock)
        controller, _, _ = _controller(tmp_path, transport=transport, monotonic_clock=clock)
        transport.delay_s = 0.5
        await controller.snapshot(camera_id="wide", refresh_physical=True)
        clock.now += 0.125
        await controller.snapshot(camera_id="wide", refresh_physical=True)
        assert transport.status_calls == 1

        clock.now += 0.125
        second_started = clock.now
        second = await controller.snapshot(camera_id="wide", refresh_physical=True)
        assert second["idle_observations"] == 2
        assert second["geometry_safe"] is False
        clock.now = second_started + 1.5
        assert (await controller.snapshot(camera_id="wide"))["geometry_safe"] is True
        clock.now += 0.001
        expired = await controller.snapshot(camera_id="wide")
        assert expired["move_status"] == "UNKNOWN"
        assert expired["geometry_safe"] is False
        assert expired["idle_observations"] == 0
        assert transport.status_calls == 2

    asyncio.run(scenario())


def test_ptz_status_restarts_settling_when_previous_sample_expires_during_refresh(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        clock = _Clock()
        transport = _DelayedStatusTransport(clock)
        controller, _, _ = _controller(tmp_path, transport=transport, monotonic_clock=clock)
        await controller.snapshot(camera_id="wide", refresh_physical=True)
        clock.now += 0.75
        transport.delay_s = 0.5
        assert (await controller.snapshot(camera_id="wide", refresh_physical=True))["geometry_safe"]
        clock.now += 0.875
        transport.delay_s = 0.25
        result = await controller.snapshot(camera_id="wide", refresh_physical=True)
        assert result["move_status"] == "IDLE"
        assert result["idle_observations"] == 1
        assert result["geometry_safe"] is False

    asyncio.run(scenario())


def test_ptz_status_rejects_idle_returned_past_timeout_before_cancellation_runs(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        clock = _Clock()
        transport = _DelayedStatusTransport(clock)
        controller, _, _ = _controller(tmp_path, transport=transport, monotonic_clock=clock)
        await controller.snapshot(camera_id="wide", refresh_physical=True)
        clock.now += 0.5
        transport.delay_s = 0.76
        result = await controller.snapshot(camera_id="wide", refresh_physical=True)
        assert result["move_status"] == "UNKNOWN"
        assert result["idle_observations"] == 0
        assert result["geometry_safe"] is False
        assert result["motion_epoch"] == 0
        assert result["last_physical_read"]["outcome"] == "timeout"

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("response", "outcome"),
    [
        (RuntimeError("private-provider-details"), "provider_failure"),
        (TimeoutError("private-timeout-details"), "timeout"),
        (["private-malformed-reply"], "invalid_response"),
        ({}, "invalid_response"),
        ({"move_status": "IDLE", "error": "private-error"}, "reported_error"),
        ({"move_status": "UNKNOWN"}, "unknown_movement"),
        ({"move_status": "private-unrecognized-value"}, "unknown_movement"),
        ({"move_status": "NOT_IDLE"}, "unknown_movement"),
        ({"move_status": "IDLE UNKNOWN"}, "unknown_movement"),
    ],
)
def test_ptz_status_diagnostic_sanitizes_unknown_and_survives_cached_reads(
    tmp_path: Path, response: Any, outcome: str,
) -> None:
    async def scenario() -> None:
        controller, _, _ = _controller(tmp_path)
        calls = 0

        async def status(**kwargs: Any) -> Any:
            nonlocal calls
            calls += 1
            if isinstance(response, Exception):
                raise response
            return response

        controller._get_status = status
        initial = await controller.snapshot(camera_id="wide")
        assert initial["physical_status_validity"] == "unobserved"
        assert initial["last_physical_read"] is None
        snapshot = await controller.snapshot(camera_id="wide", refresh_physical=True)
        assert snapshot["physical_status_validity"] == "unavailable"
        assert snapshot["geometry_safe"] is False
        last = snapshot["last_physical_read"]
        assert last["move_status"] == "UNKNOWN"
        assert last["outcome"] == outcome
        assert "private-" not in json.dumps(last)
        last["outcome"] = "corrupted"
        cached = await controller.snapshot(camera_id="wide", refresh_physical=True)
        assert cached["last_physical_read"]["outcome"] == outcome
        assert calls == 1

    asyncio.run(scenario())


def test_ptz_status_diagnostic_measures_queue_separately_from_read(tmp_path: Path) -> None:
    async def scenario() -> None:
        clock = _Clock()
        transport = _DelayedStatusTransport(clock)
        transport.delay_s = 0.25
        transport.move_status = "MOVING"
        controller, _, _ = _controller(tmp_path, transport=transport, clock=clock)
        initial = await controller.snapshot(camera_id="wide")
        device = controller._devices[initial["ptz_device_id"]]
        async with device.status_refresh_lock:
            pending = asyncio.create_task(controller.snapshot(camera_id="wide", refresh_physical=True))
            await asyncio.sleep(0)
            clock.now += 1.0
        snapshot = await pending
        assert transport.status_calls == 1
        assert snapshot["physical_status_validity"] == "current"
        assert snapshot["geometry_safe"] is False
        assert snapshot["last_physical_read"] == {
            "outcome": "observed",
            "move_status": "MOVING",
            "motion_epoch": 0,
            "published_at": clock.now,
            "queue_wait_seconds": 1.0,
            "provider_elapsed_seconds": 0.25,
            "read_elapsed_seconds": 0.25,
        }

    asyncio.run(scenario())


def test_ptz_status_diagnostic_includes_publication_wait_in_deadline(tmp_path: Path) -> None:
    async def scenario() -> None:
        controller, _, clock = _controller(tmp_path)
        provider_done = asyncio.Event()

        async def status(**kwargs: Any) -> dict[str, Any]:
            clock.now += 0.125
            await controller._lock.acquire()
            provider_done.set()
            return {"move_status": "IDLE"}

        controller._get_status = status
        pending = asyncio.create_task(controller.snapshot(camera_id="wide", refresh_physical=True))
        await asyncio.wait_for(provider_done.wait(), timeout=1)
        await asyncio.sleep(0)
        clock.now += 0.75
        controller._lock.release()
        result = await pending
        last = result["last_physical_read"]
        assert last["outcome"] == "timeout"
        assert last["provider_elapsed_seconds"] == 0.125
        assert last["read_elapsed_seconds"] == 0.875
        assert result["physical_status_validity"] == "unavailable"
        assert result["geometry_safe"] is False

    asyncio.run(scenario())


def test_ptz_controller_emergency_stop_blocks_acquire_and_fences_inflight_publish(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        controller, transport, _clock = _controller(tmp_path)
        lease = await controller.acquire(
            camera_id="wide",
            owner_kind="automation",
            owner_id="attention:event-1",
            ttl_s=30,
        )
        transport.block = True
        submit = asyncio.create_task(
            controller.submit(
                lease_id=lease["lease_id"],
                fence=lease["fence"],
                command_id="inflight-before-emergency",
                command={"kind": "goto_preset", "preset_token": "door"},
            )
        )
        for _ in range(100):
            if transport.active:
                break
            await asyncio.sleep(0)
        assert transport.active == 1

        emergency = asyncio.create_task(controller.emergency_stop(camera_id="wide"))
        for _ in range(100):
            state = await controller.snapshot(camera_id="wide")
            if state["state"] == "stopping":
                break
            await asyncio.sleep(0)
        assert state["state"] == "stopping"
        with pytest.raises(PtzControlError, match="stopping"):
            await controller.acquire(
                camera_id="zoom",
                owner_kind="manual",
                owner_id="manual:user",
            )

        transport.release.set()
        submitted, stopped = await asyncio.gather(submit, emergency)
        assert submitted["stale_after_execution"] is True
        assert stopped["state_published"] is True
        assert [call["command"]["kind"] for call in transport.calls] == [
            "goto_preset",
            "stop",
        ]
        recovered = await controller.snapshot(camera_id="wide")
        assert recovered["state"] == "idle"
        assert recovered["active_lease"] is None

    asyncio.run(scenario())


def test_ptz_controller_relative_move_preserves_fence_receipt_and_has_no_timed_stop(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        controller, transport, _clock = _controller(tmp_path)
        lease = await controller.acquire(
            camera_id="wide", owner_kind="manual", owner_id="manual:user", ttl_s=30
        )
        command = {"kind": "relative_move", "pan": -1.0, "zoom": 1.0}
        for lease_id, fence in (
            ("unknown", lease["fence"]),
            (lease["lease_id"], lease["fence"] + 1),
        ):
            with pytest.raises(PtzControlError, match="Unknown or expired|Stale"):
                await controller.submit(
                    lease_id=lease_id, fence=fence, command_id="rejected", command=command
                )
        assert transport.calls == []
        result = await controller.submit(
            lease_id=lease["lease_id"], fence=lease["fence"],
            command_id="relative", command=command,
        )
        assert result["accepted"] is True and result["stale_after_execution"] is False
        assert result["lease_id"] == lease["lease_id"] and result["fence"] == lease["fence"]
        assert result["command_id"] == "relative" and result["command_kind"] == "relative_move"
        assert transport.calls[0]["command"] == {**command, "tilt": 0.0}
        # Exceed the continuous command's default watchdog interval.
        await asyncio.sleep(0.6)
        assert len(transport.calls) == 1
        await controller.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize("axis", ["pan", "tilt", "zoom"])
@pytest.mark.parametrize("value", [-1.01, 1.01, float("nan"), float("inf"), "invalid"])
def test_ptz_controller_relative_move_rejects_invalid_axes_before_transport(
    tmp_path: Path, axis: str, value: Any,
) -> None:
    async def scenario() -> None:
        controller, transport, _clock = _controller(tmp_path)
        lease = await controller.acquire(
            camera_id="wide", owner_kind="manual", owner_id="manual:user", ttl_s=30
        )
        for command in (
            {"kind": "relative_move", axis: value},
            {"kind": "relative_move", "pan": 0.1, "timeout_s": 0.5},
        ):
            with pytest.raises(PtzControlError):
                await controller.submit(
                    lease_id=lease["lease_id"], fence=lease["fence"],
                    command_id="invalid-relative", command=command,
                )
        assert transport.calls == []
        await controller.shutdown()

    asyncio.run(scenario())


def test_ptz_controller_continuous_move_watchdog_preserves_finite_pulse_then_sends_stop(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        controller, transport, _clock = _controller(tmp_path)
        lease = await controller.acquire(
            camera_id="wide",
            owner_kind="manual",
            owner_id="manual:user",
            ttl_s=30,
        )
        await controller.submit(
            lease_id=lease["lease_id"],
            fence=lease["fence"],
            command_id="continuous",
            command={"kind": "continuous_move", "pan": 0.5, "timeout_s": 0.2},
        )
        # A client-side Stop immediately after the acknowledgement would cancel
        # this watchdog.  The controller itself must preserve the requested
        # finite pulse until its deadline before it submits the safety Stop.
        await asyncio.sleep(0.05)
        assert [call["command"]["kind"] for call in transport.calls] == ["continuous_move"]
        for _ in range(100):
            if len(transport.calls) >= 2:
                break
            await asyncio.sleep(0.01)

        assert [call["command"]["kind"] for call in transport.calls] == [
            "continuous_move",
            "stop",
        ]
        snapshot = await controller.snapshot(camera_id="wide")
        assert snapshot["state"] == "manual_override"
        assert snapshot["motion_epoch"] == 2
        assert snapshot["geometry_safe"] is False

    asyncio.run(scenario())


def test_ptz_controller_renews_lease_and_serializes_redundant_stop_behind_watchdog(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        class BlockingStopTransport(_Transport):
            def __init__(self) -> None:
                super().__init__()
                self.stop_started = asyncio.Event()
                self.stop_release = asyncio.Event()

            async def execute(self, **kwargs: Any) -> dict[str, Any]:
                command = kwargs["command"]
                if command["kind"] == "stop" and not self.stop_started.is_set():
                    self.calls.append(dict(kwargs))
                    self.active += 1
                    self.max_active = max(self.max_active, self.active)
                    self.stop_started.set()
                    try:
                        await self.stop_release.wait()
                        return {"ok": True}
                    finally:
                        self.active -= 1
                return await super().execute(**kwargs)

        transport = BlockingStopTransport()
        controller, _, _clock = _controller(tmp_path, transport=transport)
        lease = await controller.acquire(
            camera_id="wide", owner_kind="manual", owner_id="manual:user", ttl_s=15,
        )
        await controller.submit(
            lease_id=lease["lease_id"], fence=lease["fence"], command_id="finite-pulse",
            command={"kind": "continuous_move", "pan": 0.1, "timeout_s": 0.05},
        )
        await asyncio.wait_for(transport.stop_started.wait(), timeout=1)

        renewed = await controller.renew(
            lease_id=lease["lease_id"], fence=lease["fence"], ttl_s=15,
        )
        assert renewed["lease_id"] == lease["lease_id"]
        during = await controller.snapshot(camera_id="wide", include_readiness=False)
        assert during["state"] == "stopping"
        assert during["active_lease"]["lease_id"] == lease["lease_id"]

        redundant = asyncio.create_task(
            controller.submit(
                lease_id=lease["lease_id"], fence=lease["fence"],
                command_id="scanner-stop", command={"kind": "stop"},
            )
        )
        await asyncio.sleep(0)
        assert redundant.done() is False
        transport.stop_release.set()
        receipt = await asyncio.wait_for(redundant, timeout=1)

        assert receipt["accepted"] is True
        assert [call["command"]["kind"] for call in transport.calls] == [
            "continuous_move", "stop", "stop",
        ]
        assert transport.max_active == 1
        after = await controller.snapshot(camera_id="wide", include_readiness=False)
        assert after["state"] == "manual_override"
        assert after["active_lease"]["lease_id"] == lease["lease_id"]
        assert after["fault"] is None
        await controller.shutdown()

    asyncio.run(scenario())


def test_ptz_controller_same_owner_stop_recovers_transient_watchdog_fault(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        class FailFirstStopTransport(_Transport):
            def __init__(self) -> None:
                super().__init__()
                self.stop_calls = 0

            async def execute(self, **kwargs: Any) -> dict[str, Any]:
                self.calls.append(dict(kwargs))
                if kwargs["command"]["kind"] == "stop":
                    self.stop_calls += 1
                    if self.stop_calls == 1:
                        raise RuntimeError("transient stop failure")
                return {"ok": True}

        transport = FailFirstStopTransport()
        controller, _, _clock = _controller(tmp_path, transport=transport)
        lease = await controller.acquire(
            camera_id="wide", owner_kind="manual", owner_id="manual:user", ttl_s=15,
        )
        await controller.submit(
            lease_id=lease["lease_id"], fence=lease["fence"], command_id="finite-pulse",
            command={"kind": "continuous_move", "pan": 0.1, "timeout_s": 0.05},
        )
        for _ in range(100):
            state = await controller.snapshot(camera_id="wide", include_readiness=False)
            if state["state"] == "fault":
                break
            await asyncio.sleep(0.01)
        assert state["state"] == "fault"
        assert state["active_lease"]["lease_id"] == lease["lease_id"]

        with pytest.raises(PtzControlError, match="full stop"):
            await controller.submit(
                lease_id=lease["lease_id"], fence=lease["fence"],
                command_id="partial-stop-retry",
                command={"kind": "stop", "pan_tilt": False, "zoom": True},
            )
        assert [call["command"]["kind"] for call in transport.calls] == [
            "continuous_move", "stop",
        ]

        receipt = await controller.submit(
            lease_id=lease["lease_id"], fence=lease["fence"],
            command_id="scanner-stop-retry", command={"kind": "stop"},
        )

        assert receipt["accepted"] is True
        assert [call["command"]["kind"] for call in transport.calls] == [
            "continuous_move", "stop", "stop",
        ]
        recovered = await controller.snapshot(camera_id="wide", include_readiness=False)
        assert recovered["state"] == "manual_override"
        assert recovered["active_lease"]["lease_id"] == lease["lease_id"]
        assert recovered["fault"] is None
        await controller.shutdown()

    asyncio.run(scenario())


@pytest.mark.anyio
@pytest.mark.parametrize("delay", ["journal", "scheduling"])
async def test_pulse_deadline_includes_receipt_persistence_and_scheduling(tmp_path, monkeypatch, delay):
    clock = _Clock()
    controller, transport, _ = _controller(tmp_path, clock=clock)
    lease = await controller.acquire(camera_id="wide", owner_kind="manual", owner_id="manual:user", ttl_s=30)
    finish = controller._complete_command_intent_locked

    def persist(*args, **kwargs):
        finish(*args, **kwargs)
        if delay == "journal":
            clock.now += .2

    monkeypatch.setattr(controller, "_complete_command_intent_locked", persist)
    try:
        await controller.submit(
            lease_id=lease["lease_id"], fence=lease["fence"], command_id="short-pulse",
            command={"kind": "continuous_move", "pan": .1, "timeout_s": .1},
        )
        if delay == "scheduling":
            clock.now += .2
        for _ in range(12):
            await asyncio.sleep(0)
        assert [call["command"]["kind"] for call in transport.calls] == ["continuous_move", "stop"]
        assert transport.max_active == 1
    finally:
        await controller.shutdown()


@pytest.mark.parametrize("transport_elapsed", [None, 0.1, 0.4, float("nan"), -1, 10])
def test_ptz_controller_slow_move_response_does_not_restart_pulse_budget(tmp_path: Path, transport_elapsed) -> None:
    async def scenario() -> None:
        clock = _Clock()
        clock.now = 0.0  # Keep the 0.4 s boundary exact when subtracting the start time.

        class SlowResponse(_Transport):
            async def execute(self, **kwargs: Any) -> dict[str, Any]:
                value = await super().execute(**kwargs)
                if kwargs["command"]["kind"] == "continuous_move":
                    # Motor can already be moving while its response is delayed.
                    clock.now += 0.4
                    if transport_elapsed is not None:
                        value["transport_elapsed_seconds"] = transport_elapsed
                if kwargs["command"]["kind"] == "stop":
                    value.update(stop_lock_seconds=.05, stop_transport_seconds=.13, stop_resolution_seconds=-1,
                                 private_detail="never log")
                return value

        transport = SlowResponse()
        controller, _, _ = _controller(tmp_path, transport=transport, clock=clock)
        records = []
        controller.motion_log.record = lambda event, **fields: records.append((event, fields))
        lease = await controller.acquire(
            camera_id="wide", owner_kind="manual", owner_id="manual:user", ttl_s=30,
        )
        try:
            receipt = await controller.submit(
                lease_id=lease["lease_id"], fence=lease["fence"], command_id="slow-pulse",
                command={"kind": "continuous_move", "pan": 0.1, "timeout_s": 0.25},
            )
            # An exhausted budget must schedule Stop on the next event-loop turns,
            # not wait another full pulse after the command acknowledgement.
            for _ in range(12):
                await asyncio.sleep(0)
            expected = ["continuous_move"] if transport_elapsed == 0.1 else ["continuous_move", "stop"]
            assert [call["command"]["kind"] for call in transport.calls] == expected
            results = [fields for event, fields in records if event == "command_result"]
            pulse = results[0]
            assert pulse["pulse_remaining_seconds"] == receipt["pulse_remaining_seconds"]
            assert pulse["pulse_elapsed_seconds"] == pytest.approx(0.1 if transport_elapsed == 0.1 else 0.4)
            assert pulse["pulse_elapsed_source"] == ("transport" if transport_elapsed in (0.1, 0.4) else "command")
            if len(expected) == 2:
                stop_event = results[1]
                assert stop_event["stop_lock_seconds"] == .05 and stop_event["stop_transport_seconds"] == .13
                assert "stop_resolution_seconds" not in stop_event and "private_detail" not in stop_event
            assert receipt["command_elapsed_seconds"] == pytest.approx(0.4)
            assert receipt["command_finished_monotonic"] - receipt["command_started_monotonic"] == pytest.approx(0.4)
            if len(expected) == 2:
                snapshot = await controller.snapshot(camera_id="wide", refresh_physical=False, include_readiness=False)
                stop = snapshot["last_automatic_stop"]
                assert stop["reason"] == "continuous_move_timeout"
                assert stop["accepted"] is True
                assert stop["finished_monotonic"] >= stop["started_monotonic"]
                assert stop["stop_lock_seconds"] == .05 and stop["stop_transport_seconds"] == .13
                assert "stop_resolution_seconds" not in stop and "private_detail" not in stop
            assert receipt["pulse_remaining_seconds"] == pytest.approx(0.15 if transport_elapsed == 0.1 else 0)
            assert transport.max_active == 1
        finally:
            await controller.shutdown()

    asyncio.run(scenario())


def test_ptz_controller_cancelled_emergency_does_not_leave_stopping_state(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        controller, transport, _clock = _controller(tmp_path)
        lease = await controller.acquire(
            camera_id="wide",
            owner_kind="automation",
            owner_id="attention:event-1",
            ttl_s=30,
        )
        transport.block = True
        submit = asyncio.create_task(
            controller.submit(
                lease_id=lease["lease_id"],
                fence=lease["fence"],
                command_id="blocks-emergency",
                command={"kind": "goto_preset", "preset_token": "door"},
            )
        )
        for _ in range(100):
            if transport.active:
                break
            await asyncio.sleep(0)
        assert transport.active == 1

        emergency = asyncio.create_task(controller.emergency_stop(camera_id="wide"))
        for _ in range(100):
            state = await controller.snapshot(camera_id="wide")
            if state["state"] == "stopping":
                break
            await asyncio.sleep(0)
        emergency.cancel()
        with pytest.raises(asyncio.CancelledError):
            await emergency
        faulted = await controller.snapshot(camera_id="wide")
        assert faulted["state"] == "fault"
        assert "cancellation" in faulted["fault"]["message"]

        transport.release.set()
        submitted = await submit
        assert submitted["stale_after_execution"] is True

    asyncio.run(scenario())


@pytest.mark.parametrize("maximum_duration", [None, .1])
def test_ptz_controller_lease_expiry_watchdog_sends_stop_without_an_api_poll(
    tmp_path: Path, maximum_duration,
) -> None:
    async def scenario() -> None:
        transport = _Transport()
        controller = PtzController(
            state_path=tmp_path / "ptz-control.json",
            resolve_device=lambda camera_id: camera_id,
            resolve_source=lambda _camera_id, source_id: source_id or "main",
            execute_command=transport.execute,
            get_status=transport.status,
            get_automation_readiness=lambda _camera_id: True,
        )
        lease = await controller.acquire(
            camera_id="front",
            owner_kind="automation",
            owner_id="attention:event-1",
            ttl_s=1,
            maximum_duration_s=maximum_duration,
        )
        if maximum_duration is not None:
            await controller.renew(lease_id=lease["lease_id"], fence=lease["fence"], ttl_s=300)
        for _ in range(200):
            if transport.calls:
                break
            await asyncio.sleep(0.01)

        assert [call["command"]["kind"] for call in transport.calls] == ["stop"]
        snapshot = await controller.snapshot(camera_id="front")
        assert snapshot["state"] == "idle"
        assert snapshot["active_lease"] is None

    asyncio.run(scenario())


def test_ptz_controller_ttl_uses_monotonic_but_expires_at_remains_epoch(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        wall_clock = _Clock()
        monotonic_clock = _Clock()
        controller, transport, _clock = _controller(
            tmp_path,
            clock=wall_clock,
            monotonic_clock=monotonic_clock,
        )
        lease = await controller.acquire(
            camera_id="wide",
            owner_kind="automation",
            owner_id="attention:event-1",
            ttl_s=1,
        )
        assert lease["expires_at"] == 1_001.0

        wall_clock.now += 10_000
        renewed = await controller.renew(
            lease_id=lease["lease_id"],
            fence=lease["fence"],
            ttl_s=1,
        )
        assert renewed["expires_at"] == 11_001.0

        wall_clock.now -= 20_000
        monotonic_clock.now += 2
        with pytest.raises(PtzControlError, match="Unknown or expired"):
            await controller.renew(
                lease_id=lease["lease_id"],
                fence=lease["fence"],
                ttl_s=1,
            )
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert [call["command"]["kind"] for call in transport.calls] == ["stop"]

    asyncio.run(scenario())


def test_ptz_controller_rejects_oversized_command_id_before_transport(tmp_path: Path) -> None:
    async def scenario() -> None:
        controller, transport, _clock = _controller(tmp_path)
        lease = await controller.acquire(
            camera_id="wide",
            owner_kind="manual",
            owner_id="manual:user",
            ttl_s=30,
        )
        with pytest.raises(PtzControlError, match="at most 128"):
            await controller.submit(
                lease_id=lease["lease_id"],
                fence=lease["fence"],
                command_id="x" * 129,
                command={"kind": "goto_preset", "preset_token": "door"},
            )
        assert transport.calls == []

    asyncio.run(scenario())


def test_ptz_controller_shutdown_stops_active_device_and_is_idempotent(tmp_path: Path) -> None:
    async def scenario() -> None:
        controller, transport, _clock = _controller(tmp_path)
        lease = await controller.acquire(
            camera_id="wide",
            owner_kind="manual",
            owner_id="manual:user",
            ttl_s=30,
        )
        await controller.submit(
            lease_id=lease["lease_id"],
            fence=lease["fence"],
            command_id="continuous-before-shutdown",
            command={"kind": "continuous_move", "pan": 0.5, "timeout_s": 1.0},
        )

        await controller.shutdown()
        assert [call["command"]["kind"] for call in transport.calls] == [
            "continuous_move",
            "stop",
        ]
        snapshot = await controller.snapshot(
            ptz_device_id="shared-head",
            include_readiness=False,
        )
        assert snapshot["state"] == "idle"
        assert snapshot["active_lease"] is None
        assert snapshot["geometry_safe"] is False
        with pytest.raises(PtzControlError, match="shutting down"):
            await controller.renew(
                lease_id=lease["lease_id"],
                fence=lease["fence"],
            )

        await controller.shutdown()
        assert len(transport.calls) == 2

    asyncio.run(scenario())


def test_ptz_controller_shutdown_faults_when_stop_cannot_obtain_command_lock(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        controller, transport, _clock = _controller(
            tmp_path,
            shutdown_timeout_s=0.1,
        )
        lease = await controller.acquire(
            camera_id="wide",
            owner_kind="automation",
            owner_id="attention:event-1",
            ttl_s=30,
        )
        transport.block = True
        submit = asyncio.create_task(
            controller.submit(
                lease_id=lease["lease_id"],
                fence=lease["fence"],
                command_id="blocked-during-shutdown",
                command={"kind": "goto_preset", "preset_token": "door"},
            )
        )
        for _ in range(100):
            if transport.active:
                break
            await asyncio.sleep(0)
        assert transport.active == 1

        await controller.shutdown()
        snapshot = await controller.snapshot(
            ptz_device_id="shared-head",
            include_readiness=False,
        )
        assert snapshot["state"] == "fault"
        assert snapshot["fault"] == {"message": "shutdown_stop_not_confirmed"}
        assert [call["command"]["kind"] for call in transport.calls] == ["goto_preset"]

        transport.release.set()
        submitted = await submit
        assert submitted["stale_after_execution"] is True

    asyncio.run(scenario())


def test_ptz_controller_persists_fence_with_file_and_directory_fsync(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fsync_calls: list[int] = []
    real_fsync = os.fsync

    def tracked_fsync(descriptor: int) -> None:
        fsync_calls.append(descriptor)
        real_fsync(descriptor)

    monkeypatch.setattr(os, "fsync", tracked_fsync)

    async def scenario() -> dict[str, Any]:
        controller, _transport, _clock = _controller(tmp_path)
        return await controller.acquire(
            camera_id="wide",
            owner_kind="manual",
            owner_id="manual:user",
            ttl_s=30,
        )

    lease = asyncio.run(scenario())
    state_path = tmp_path / "ptz-control.json"
    persisted = json.loads(state_path.read_text(encoding="utf-8"))
    assert persisted["fences"]["shared-head"] == lease["fence"]
    assert len(fsync_calls) >= (1 if os.name == "nt" else 2)
    assert list(tmp_path.glob(".ptz-control.json.*.tmp")) == []


def test_ptz_controller_cleans_temporary_state_after_replace_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_replace(_source: Any, _target: Any) -> None:
        raise OSError("replace failed")

    monkeypatch.setattr(os, "replace", fail_replace)

    async def scenario() -> None:
        controller, _transport, _clock = _controller(tmp_path)
        with pytest.raises(OSError, match="replace failed"):
            await controller.acquire(
                camera_id="wide",
                owner_kind="manual",
                owner_id="manual:user",
                ttl_s=30,
            )

    asyncio.run(scenario())
    assert list(tmp_path.glob(".ptz-control.json.*.tmp")) == []


def test_continuous_fallback_policy_is_explicit_and_typed():
    from toposync_ext_cameras.ptz_controller import _normalize_command, PtzControlError
    strict = _normalize_command({'kind': 'continuous_move', 'pan': 0.1, 'allow_relative_fallback': False})
    assert strict['allow_relative_fallback'] is False
    assert 'allow_relative_fallback' not in _normalize_command({'kind': 'continuous_move', 'pan': 0.1})
    with pytest.raises(PtzControlError, match='boolean'):
        _normalize_command({'kind': 'continuous_move', 'allow_relative_fallback': 'false'})


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_automation_suspension_fences_both_existing_and_new_automation(tmp_path):
    controller, transport, clock = _controller(tmp_path)
    lease = await controller.acquire(camera_id="wide", owner_kind="automation", owner_id="pipeline")
    suspension = await controller.automation_suspension(camera_id="wide", action="manual")
    with pytest.raises(PtzControlError, match="automation_suspended"):
        await controller.submit(lease_id=lease["lease_id"], fence=lease["fence"], command_id="blocked",
                                command={"kind": "goto_preset", "preset_token": "1"})
    with pytest.raises(PtzControlError, match="automation_suspended"):
        await controller.acquire(camera_id="zoom", owner_kind="automation", owner_id="second-pipeline")
    await controller.submit(lease_id=lease["lease_id"], fence=lease["fence"], command_id="stop",
                            command={"kind": "stop"})
    await controller.release(lease_id=lease["lease_id"], fence=lease["fence"])
    finished = await controller.automation_suspension(camera_id="wide", action="finish",
                                                     revision=suspension["revision"], stopped=True)
    assert finished["resume_at"] == clock.now + 120
    other = await controller.acquire(camera_id="other", owner_kind="automation", owner_id="other")
    assert other["camera_id"] == "other"
    await controller.shutdown()


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_suspension_latest_intention_and_hold_survive_old_completion(tmp_path):
    controller, _, clock = _controller(tmp_path)
    first = await controller.automation_suspension(camera_id="wide", action="manual")
    latest = await controller.automation_suspension(camera_id="wide", action="manual")
    stale = await controller.automation_suspension(camera_id="wide", action="finish", revision=first["revision"], stopped=True)
    assert stale == latest and stale["resume_at"] is None
    with pytest.raises(PtzControlError, match="manual_movement_active"):
        await controller.automation_suspension(camera_id="wide", action="resume", revision=latest["revision"])
    latest = await controller.automation_suspension(camera_id="wide", action="finish", revision=latest["revision"], stopped=True)
    held = await controller.automation_suspension(camera_id="wide", action="hold", revision=latest["revision"])
    manual = await controller.automation_suspension(camera_id="wide", action="manual")
    finished = await controller.automation_suspension(camera_id="wide", action="finish", revision=manual["revision"], stopped=True)
    assert finished["mode"] == "held" and finished["resume_at"] is None
    with pytest.raises(PtzControlError, match="suspension_changed"):
        await controller.automation_suspension(camera_id="wide", action="resume", revision=held["revision"])
    await controller.shutdown()
    restored, _, _ = _controller(tmp_path, clock=clock)
    assert (await restored.automation_suspension(camera_id="wide"))["mode"] == "held"
    await restored.shutdown()


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_suspension_expiry_requires_fresh_stopped_camera(tmp_path):
    controller, transport, clock = _controller(tmp_path)
    first = await controller.automation_suspension(camera_id="wide", action="manual")
    done = await controller.automation_suspension(camera_id="wide", action="finish", revision=first["revision"], stopped=True)
    clock.now += 121
    transport.move_status = "MOVING"
    state = await controller.automation_suspension(camera_id="wide")
    assert state["mode"] == "timed" and state["blocked_reason"] == "stop_unconfirmed"
    transport.move_status = "IDLE"
    clock.now += 1
    await controller.automation_suspension(camera_id="wide")
    clock.now += 1
    state = await controller.automation_suspension(camera_id="wide")
    assert state["mode"] == "active" and state["revision"] > done["revision"]
    await controller.shutdown()


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_manual_suspension_restart_reconciles_before_starting_countdown(tmp_path):
    controller, _, clock = _controller(tmp_path)
    await controller.automation_suspension(camera_id="wide", action="manual")
    await controller.shutdown()
    restored, _, _ = _controller(tmp_path, clock=clock)
    first = await restored.automation_suspension(camera_id="wide")
    assert first["mode"] == "manual" and first["resume_at"] is None
    clock.now += 1
    state = await restored.automation_suspension(camera_id="wide")
    assert state["mode"] == "timed" and state["resume_at"] == clock.now + 120
    await restored.shutdown()


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_suspension_observation_preserves_optical_source_and_monotonic_duration(tmp_path):
    clock, monotonic = _Clock(), _Clock()
    controller, transport, _ = _controller(tmp_path, clock=clock, monotonic_clock=monotonic)
    lease = await controller.acquire(camera_id="wide", source_id="optical-wide", owner_kind="manual", owner_id="user")
    suspension = await controller.automation_suspension(camera_id="wide", action="manual")
    await controller.submit(lease_id=lease["lease_id"], fence=lease["fence"], command_id="stop", command={"kind":"stop"})
    await controller.release(lease_id=lease["lease_id"], fence=lease["fence"])
    await controller.automation_suspension(camera_id="wide", action="finish", revision=suspension["revision"], stopped=True)
    clock.now += 3600
    monotonic.now += 10
    state = await controller.automation_suspension(camera_id="wide")
    assert state["resume_at"] - clock.now == 110
    assert controller._devices["shared-head"].last_camera_source_id == "optical-wide"
    assert transport.status_calls == 0
    await controller.shutdown()


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_resume_waits_for_stop_evidence_in_one_request(tmp_path, monkeypatch):
    controller, transport, clock = _controller(tmp_path)
    state = await controller.automation_suspension(camera_id="wide", action="manual")
    state = await controller.automation_suspension(camera_id="wide", action="finish", revision=state["revision"], stopped=True)
    async def advance(seconds):
        clock.now += seconds
    monkeypatch.setattr(asyncio, "sleep", advance)
    resumed = await controller.automation_suspension(camera_id="wide", action="resume", revision=state["revision"])
    assert resumed["mode"] == "active" and clock.now >= 1001
    assert transport.status_calls >= 2
    await controller.shutdown()


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_resume_request_remains_pending_until_stop_then_resumes_without_new_click(tmp_path, monkeypatch):
    controller, transport, clock = _controller(tmp_path)
    state = await controller.automation_suspension(camera_id="wide", action="manual")
    state = await controller.automation_suspension(camera_id="wide", action="finish", revision=state["revision"], stopped=True)
    transport.move_status = 'MOVING'
    async def advance(seconds):
        clock.now += seconds
    monkeypatch.setattr(asyncio, 'sleep', advance)
    pending = await controller.automation_suspension(camera_id='wide', action='resume', revision=state['revision'])
    assert pending['mode'] == 'timed' and pending['reason'] == 'resume_requested'
    transport.move_status = 'IDLE'
    clock.now += 1
    await controller.automation_suspension(camera_id='wide')
    clock.now += 1
    result = await controller.automation_suspension(camera_id='wide')
    assert result['mode'] == 'active'
    await controller.shutdown()


def test_ptz_status_does_not_queue_a_read_ahead_of_pulse_stop(tmp_path: Path) -> None:
    async def scenario() -> None:
        controller, transport, _ = _controller(tmp_path)
        lease = await controller.acquire(
            camera_id="wide", owner_kind="manual", owner_id="manual:user", ttl_s=30,
        )
        try:
            async def send(kind, **args):
                return await controller.submit(
                    lease_id=lease["lease_id"], fence=lease["fence"], command_id=kind,
                    command={"kind": kind, **args},
                )

            async def refresh():
                return await controller.snapshot(camera_id="wide", refresh_physical=True, include_readiness=False)

            before = transport.status_calls
            await send("continuous_move", pan=.1, timeout_s=1.)
            assert not (await refresh())["geometry_safe"]
            assert transport.status_calls == before
            await send("stop", pan_tilt=True, zoom=True)
            assert not (await refresh())["geometry_safe"]
            assert transport.status_calls == before + 1
        finally:
            await controller.shutdown()

    asyncio.run(scenario())
