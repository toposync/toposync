"""A suggested guard cannot silently migrate an existing approval or override a pause."""

from unittest.mock import AsyncMock, Mock

import test_camera_optical_points as access

host, rig, scene, record, bench = access.host, access.rig, access.scene, access.record, access.bench


def test_guard_replacement_requires_stability_and_restarts_qualification(bench, record, monkeypatch):
    scope = access._qualify(bench, record)
    previous = bench.points._record("one", "wide", scope["binding_id"], scope["revision"])
    position = dict(status="settling", seconds=119, epoch=7, ray=(0., .6, .8), origin="unknown")
    monkeypatch.setattr(bench.points.visual.parking, "temporary_guard", Mock(return_value=position))
    request = dict(zoom_source_id="tele", reference=previous["reference"],
                   replace_binding_id=scope["binding_id"], replace_revision=scope["revision"])
    client = bench.host
    status = AsyncMock()
    bench.services.register("cameras.control.automation_suspension", status)
    active = dict(mode="active", manual_in_progress=False, blocked_reason="")
    status.return_value = active
    assert client.post(access.BASE, json=request).status_code == 409
    position.update(status="ready", seconds=120)
    for change in ({"mode": "held"}, {"mode": "timed"}, {"blocked_reason": "stopping"},
                   {"manual_in_progress": True}):
        status.return_value = active | change
        assert client.post(access.BASE, json=request).status_code == 409
    status.return_value = active
    choice = client.get(access.BASE).json()["bindings"][0]
    assert choice["qualified"] and choice["temporary_guard"] == dict(
        status="ready", seconds=120, origin="unknown")
    response = client.post(access.BASE, json=request)
    assert response.status_code == 200, response.text
    fresh = response.json()
    assert not fresh["qualified"] and not fresh["trials"] and fresh["binding_id"] != scope["binding_id"]
    assert client.post(access.BASE, json=request).json() == fresh
    assert bench.points._record("one", "wide", scope["binding_id"], scope["revision"]) == previous
    new = bench.points._record("one", "wide", fresh["binding_id"], fresh["revision"])
    assert new["candidate_epoch"] == 7 and new["candidate_ray"] == [0., .6, .8]
    assert "guard" not in new and "candidate_ray" not in fresh and not bench.visits
