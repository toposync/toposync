"""Local command attribution, physical observations and gaps are independent evidence."""

import json
from types import SimpleNamespace

import pytest

from test_camera_optical_visit import setup as setup
from test_camera_ptz_controller import _controller
from test_camera_temporary_guard import clock as clock, sample
from test_cameras_mapping_api import _create_client_with_cameras
from toposync_ext_cameras.optical_observations import ParkingObservations
from toposync_ext_cameras.ptz_motion_log import PtzMotionLog, reference


def events(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


@pytest.mark.anyio
@pytest.mark.parametrize("owner,kind,expected", [
    ("ptz_attention:private", "automation", "automation"),
    ("panorama:job", "manual", "panorama"),
    ("manual:private:front", "manual", "manual_api"),
])
async def test_receipt_never_claims_movement_or_exposes_request_data(tmp_path, owner, kind, expected):
    path = tmp_path / "events.jsonl"
    control, transport, _ = _controller(tmp_path)
    control.motion_log = PtzMotionLog(path)
    try:
        lease = await control.acquire(camera_id="front", owner_kind=kind, owner_id=owner)
        request = dict(lease_id=lease["lease_id"], fence=lease["fence"], command_id="secret-key",
                       command=dict(kind="goto_preset", preset_token="secret-preset"))
        if expected == "manual_api":
            request.update(account="account", assisted=True)
        receipt = await control.submit(**request)
        await control.submit(**request)
        assert len(transport.calls) == 1
    finally:
        await control.motion_log.close()
    request_event, result = events(path)
    assert request_event["event"] == "command_requested"
    assert result["event"] == "command_result" and result["outcome"] == "accepted"
    assert result["command_ref"] == reference("secret-key")
    assert result["channel"] == expected and result["epoch"] == receipt["motion_epoch"]
    assert result["parameters"] == {"preset_ref": reference("secret-preset")}
    assert all(text not in path.read_text() for text in ("secret", "private", lease["lease_id"]))
    if expected == "manual_api":
        assert result["authentication"] == "account" and result["declared_client"] == "assisted"
    if expected == "panorama":
        assert result["operation_ref"] == reference("job")


@pytest.mark.anyio
async def test_reports_motion_between_idle_reads_without_an_owner_guess(tmp_path):
    control, transport, clock = _controller(tmp_path)
    path = tmp_path / "events.jsonl"
    control.motion_log = PtzMotionLog(path)
    position = 1314.

    async def status(**_):
        return dict(move_status=transport.move_status, pan=position, zoom=6000.)

    control._get_status = status

    async def read():
        clock.now += .5
        return await control.snapshot(camera_id="front", refresh_physical=True, include_readiness=False)

    try:
        for _ in range(6):
            await read()
        position = 1303.
        observed = await read()
        assert observed["motion_epoch"] == 0 and observed["geometry_safe"]
        transport.move_status = "MOVING"
        await read()
        await read()
    finally:
        await control.motion_log.close()
    changes = events(path)
    assert [e["change"] for e in changes] == [
        "baseline", "stable", "unattributed_pose_change", "unattributed_motion",
    ]
    assert changes[2]["previous_pose"]["pan"] == 1314 and changes[2]["pose"]["pan"] == 1303
    assert not transport.calls and all("owner_kind" not in e for e in changes)


@pytest.mark.anyio
async def test_proof_joins_a_visit_and_does_not_promote_unconfirmed_return(tmp_path, setup):
    head, trip = setup("trial")
    path = tmp_path / "events.jsonl"
    head.motion_log = PtzMotionLog(path)
    head.return_lost = True
    try:
        result = await trip.run()
    finally:
        await head.motion_log.close()
    rows = events(path)
    assert rows and all(row["operation_ref"] == reference(trip.operation) for row in rows)
    assert rows[-1]["origin"] == "trial" and rows[-1]["recovery_required"]
    assert not rows[-1]["return_verified"] and result["status"] == "failed"
    assert {row["leg"] for row in rows if row["reservation"]} == {"outbound", "return"}


@pytest.mark.anyio
@pytest.mark.parametrize("epoch,generation,relation", [
    (2, 1, "same_epoch"), (3, 1, "epoch_changed"), (2, 2, "continuity_changed"),
])
async def test_visual_change_needs_repeat_observations_and_same_reference(clock, tmp_path, epoch, generation, relation):
    path = tmp_path / "events.jsonl"
    log = PtzMotionLog(path)
    store = ParkingObservations(SimpleNamespace(panorama=SimpleNamespace(motion_log=log)), None)
    try:
        view = None
        for tick in range(9):
            options = {} if tick < 2 else dict(epoch=epoch, generation=generation, angle=.03)
            if tick >= 6:
                options.update(reference="new", angle=.09)
            view = sample(clock, view, tick, **options)
            store._record_view(("front", "wide"), view)
    finally:
        await log.close()
    change, = events(path)
    assert change["event"] == "view_changed" and change["relation"] == relation
    assert change["previous_epoch"] == 2 and change["epoch"] == epoch
    assert change["sequence"] == 4 and 1.7 < change["axis_delta_degrees"] < 1.8
    assert "owner_kind" not in change and not store._views


def test_http_client_declaration_does_not_identify_an_authenticated_agent(tmp_path, monkeypatch):
    with _create_client_with_cameras(tmp_path, monkeypatch) as client:
        submitted = []

        async def acquire(**_):
            return {"lease_id": "test", "fence": 1}

        async def submit(**options):
            submitted.append(options)
            return {"ok": True}

        services = client.app.state.services
        services.register("cameras.control.acquire", acquire)
        services.register("cameras.control.submit", submit)
        for value in ("", "agent", "assisted"):
            response = client.post("/api/cameras/cameras/cam1/ptz/move",
                json=dict(pan=.1, tilt=0., zoom=0., timeout_s=.19),
                headers={"X-Toposync-PTZ-Client": value})
            assert response.status_code == 200
        assert [item["assisted"] for item in submitted] == [False, False, True]
        assert all(item["account"] == "local" for item in submitted)


@pytest.mark.anyio
async def test_expiry_needs_new_stable_pose_before_comparing_with_old_measurement(tmp_path):
    control, _, clock = _controller(tmp_path)
    path = tmp_path / "gap.jsonl"
    control.motion_log = PtzMotionLog(path)
    position = 1314

    async def status(**_):
        return dict(move_status="IDLE", pan=position)

    control._get_status = status

    async def observe(seconds):
        clock.now += seconds
        return await control.snapshot(camera_id="front", refresh_physical=True, include_readiness=False)

    try:
        await observe(.5)
        assert (await observe(1))["geometry_safe"]
        position = 1301
        assert not (await observe(7))["geometry_safe"]
        position = 1303
        assert (await observe(1))["geometry_safe"]
    finally:
        await control.motion_log.close()
    changes = events(path)
    assert [row["change"] for row in changes] == [
        "baseline", "stable", "stability_lost", "unattributed_pose_change",
    ]
    assert changes[-1]["pose"]["pan"] == 1303 and changes[-1]["previous_pose"]["pan"] == 1314


@pytest.mark.anyio
async def test_controller_emergency_stop_and_guard_rejection_are_not_movement(tmp_path):
    control, transport, _ = _controller(tmp_path)
    path = tmp_path / "stop.jsonl"
    control.motion_log = PtzMotionLog(path)

    def veto():
        raise RuntimeError("sensitive reason")

    try:
        lease = await control.acquire(camera_id="front", owner_kind="automation", owner_id="private")
        with pytest.raises(RuntimeError, match="sensitive reason"):
            await control.submit(lease_id=lease["lease_id"], fence=lease["fence"],
                                 command_id="hidden", command=dict(kind="goto_preset", preset_token="target"),
                                 dispatch_guard=veto)
        await control.emergency_stop(camera_id="front")
    finally:
        await control.motion_log.close()
    blocked, request, result = events(path)
    assert blocked["event"] == "command_blocked" and len(transport.calls) == 1
    assert result["kind"] == "stop" and result["reason"] == "emergency"
    assert result["channel"] == "controller" and result["command_ref"] == request["command_ref"]
    assert "sensitive" not in path.read_text()


@pytest.mark.anyio
async def test_journal_rotates_and_drains_without_reusing_previous_epoch(tmp_path):
    path = tmp_path / "journal.jsonl"
    for i in range(2):
        log = PtzMotionLog(path)
        log._writer.handlers[0].maxBytes = 85
        log.record("sample", epoch=0, marker=i)
        await log.close()
    previous, = events(path.with_suffix(".jsonl.1"))
    current, = events(path)
    assert previous["marker"] == 0 and current["marker"] == 1
    assert previous["instance"] != current["instance"]


def test_service_writes_a_sanitized_motion_log_for_real_http_route(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from test_camera_ptz_idempotency import _configure_camera, _create_client

    with _create_client(tmp_path, monkeypatch) as client:
        controller = client.app.state.camera_ptz_controller
        controller._execute_command = AsyncMock(return_value={"ok": True})
        controller._get_status = AsyncMock(return_value={"move_status": "IDLE"})
        _configure_camera(client)
        response = client.post("/api/cameras/cameras/cam1/ptz/goto-preset",
                               json={"preset_token": "test-preset"},
                               headers={"X-Toposync-PTZ-Client": "assisted", "X-Idempotency-Key": "private-key"})
        assert response.status_code == 200, response.text
        path = client.app.state.config_store.paths.data_dir / "runtime/cameras/ptz-motion.jsonl"
    records = [row for row in events(path) if row.get("command_ref") == reference("private-key")]
    assert [row["event"] for row in records] == ["command_requested", "command_result"]
    assert records[-1]["declared_client"] == "assisted"
    assert records[-1]["outcome"] == "accepted" and records[-1]["channel"] == "manual_api"
    assert all(secret not in path.read_text() for secret in ("test-preset", "camera-pass", "private-key"))
