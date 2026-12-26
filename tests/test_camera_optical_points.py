"""Host authorization, qualification, replays and controller handoff before optical movement."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

import test_camera_attention_access as access
import test_camera_optical_decision as geometry
from test_agent_access import _bearer, _issue
from toposync.runtime.services import ServiceRegistry
from toposync_ext_cameras.panorama_capture import PanoramaCaptureError
from toposync_ext_cameras.panorama_optical_bindings import SCOPE
from toposync_ext_cameras.panorama_optical_points import DETECTOR_SERVICE, OpticalVisit
from toposync_ext_ptz_attention import optical_point
from toposync_ext_ptz_attention.controller import PtzAttentionController
from toposync_ext_ptz_attention.models import AttentionIntent, AttentionProfile
from toposync_ext_ptz_attention.store import AttentionStore


host, rig = access.host, access.rig
scene, record = geometry.scene, geometry.record
BASE = "/api/cameras/cameras/one/sources/wide/optical-points"
BIND = {"zoom_source_id": "tele", "reference": geometry.REFERENCE, "pipeline_id": "street"}


@pytest.fixture
def bench(host, monkeypatch, scene):
    points = host.app.state.camera_optical_points
    pipeline = geometry._pipeline()
    reference = dict(id="pano", revision=3, geometry={"projection": "equirectangular", "model_digest": "digest"})
    zoom = dict(id="tele", name="Detail", _identity="unpublished")
    monkeypatch.setattr(points.visual, "reference", AsyncMock(return_value=(reference, {})))
    monkeypatch.setattr(points.visual, "localizer", AsyncMock(return_value=scene["localizer"]))
    monkeypatch.setattr(points.panorama, "zoom_sources", AsyncMock(return_value=[zoom]))
    monkeypatch.setattr(points.panorama.store, "list_pipelines", AsyncMock(return_value=[pipeline]))
    services = ServiceRegistry()
    for name in optical_point.SERVICES:
        service = host.app.state.services._services[name]
        services.register(name, AsyncMock(wraps=service) if name == optical_point.RUN else service)
    for name in (DETECTOR_SERVICE, "occurrences.attach_capture"):
        services.register(name, AsyncMock())
    monkeypatch.setattr(points, "services", services)
    visits = []
    conditions = SimpleNamespace(lose_return=False, verifying=asyncio.Event())

    async def at_visit(visit):
        visits.append(visit)
        if visit.decision == "recover":
            visit.recovering = visit.service._read(visit.recovery)
            visit.nav = SimpleNamespace(scanner=SimpleNamespace(physical_state="stopped", checkpoint={}),
                                        navigator=SimpleNamespace(trace=[]))
            visit.result["return_verified"] = True
            conditions.verifying.set()
            return
        if not visit.plan:
            raise PanoramaCaptureError("synthetic_trial_stopped")
        assert visit.control == {"lease_id": "held", "fence": 4}
        assert visit.original["reference"]["evidence_id"] == "first"
        await visit._before_departure()
        observed = visit._latest()
        assert observed.target["observation_id"] == visit.plan.destination["observation_id"]
        attempts = [dict(kind="movement", command_outcome="accepted", command_receipt={"command": n})
                    for n in (1, 2)]
        scanner = SimpleNamespace(physical_state="stopped", checkpoint={"diagnostics": {"attempts": attempts}})
        visit.nav = SimpleNamespace(guard_ray=visit.record["guard"]["ray"], scanner=scanner,
                                    navigator=SimpleNamespace(trace=[]))
        assert visit._reserve("outbound")["command"] == 1
        assert visit._reserve("return")["command"] == 2
        visit.result.update(movement_observed=True, arrival_verified=True, photo_verified=True,
                            return_verified=not conditions.lose_return)

    monkeypatch.setattr(OpticalVisit, "_perform", at_visit)
    return SimpleNamespace(host=host, points=points, services=services, visits=visits,
                           zoom=zoom, pipeline=pipeline, reference=reference, conditions=conditions)


def _bind(bench):
    response = bench.host.post(BASE, json=BIND)
    assert response.status_code == 200, response.text
    return response.json()


def _qualify(bench, record):
    binding = _bind(bench)
    path = bench.points._directory("one", "wide") / binding["binding_id"] / "binding.json"
    stored = bench.points.panorama._read(path)
    assert stored["policy"] == record["policy"]
    bench.points.panorama._atomic(path, {**stored, **record})
    return {key: binding[key] for key in SCOPE}


def test_private_choices_require_camera_scope_and_configuration_even_with_known_ids(bench):
    client = bench.host
    operations = [op for op in client.app.state.api_catalog.values() if "/optical-points" in op.route.path]
    assert len(operations) == 5 and all(op.policy == ("internal",) for op in operations)
    catalog = client.get(BASE)
    assert catalog.status_code == 200 and "unpublished" not in catalog.text
    assert catalog.json()["pipelines"][0]["id"] == "street"
    assert not bench.visits
    bound = _bind(bench)
    assert not bound["qualified"]
    assert _bind(bench) == bound
    key = f"{BASE}/{bound['binding_id']}"
    kit = _issue(client, mode="full", images=True)
    access._member(client, "operator", "one", control=True)
    access._member(client, "other", "two", control=True)
    requests = [("GET", BASE, None), ("POST", BASE, BIND),
                ("POST", key+"/prepare", {"revision": 1}),
                ("POST", key+"/trials", dict(request_id=uuid4().hex, revision=1, u=.3, v=.4)),
                ("POST", key+"/recover", {"revision": 1})]
    for user in ("operator", "other", None):
        if user:
            access._login(client, user)
        else:
            client.cookies.clear()
        for method, path, body in requests:
            response = client.request(method, path, json=body, headers={} if user else _bearer(kit))
            assert response.status_code == 403
    assert not bench.visits


def test_unqualified_binding_supports_a_supervised_trial_but_never_implicit_motion(bench):
    client = bench.host
    assert client.post(BASE, json={**BIND, "zoom_source_id": "missing"}).status_code == 409
    assert client.post(BASE, json={**BIND, "pipeline_id": "missing"}).status_code == 409
    result = client.post(BASE, json=dict(BIND, pipeline_id=None))
    assert result.json()["reason"] == "optical_parking_pipeline_required"
    binding = _bind(bench)
    assert binding["reason"] == "attention_physical_qualification_required"
    base = f"{BASE}/{binding['binding_id']}"
    trial = dict(request_id=uuid4().hex, revision=1, u=.4, v=.5)
    for change in (dict(u=1.1), dict(path="/tmp/untrusted"), dict(ray=[1, 0, 0]), dict(revision=True)):
        assert client.post(base+"/trials", json=trial | change).status_code == 422
    assert client.post(base+"/trials", json=trial | {"revision": 2}).status_code == 409
    assert client.post(base+"/recover", json={"revision": 1}).status_code == 409
    assert not bench.visits
    first = client.post(base+"/trials", json=trial)
    assert first.status_code == 200 and first.json()["reason"] == "synthetic_trial_stopped"
    assert client.post(base+"/trials", json=trial).json() == first.json()
    assert client.post(base+"/trials", json=trial | {"v": .7}).status_code == 409
    assert len(bench.visits) == 1


@pytest.mark.anyio
async def test_check_and_recovery_cover_the_head_and_reject_changed_inputs(bench, record):
    scope = _qualify(bench, record)
    points = bench.points
    check = await bench.services.call(optical_point.CHECK, **scope)
    assert check["attention_qualified"] and check["commands_per_leg"] == 4
    for change in ({"revision": True}, {"binding_id": "../invalid"}, {"camera_id": "other"},
                   {"zoom_source_id": "other"}, {"ray": [0, 0, 1]}):
        assert (await points.check(**(scope | change)))["status"] == "blocked"
    points.panorama._atomic(points._recovery("one"), scope)
    assert (await points.check(**scope))["reason"] == "return_cleanup_required"
    alternate = bench.host.post(BASE, json=dict(BIND, pipeline_id=None)).json()
    assert not alternate["qualified"] and alternate["reason"] == "return_cleanup_required"
    assert not alternate["recovery_required"]
    assert bench.host.post(f"{BASE}/{alternate['binding_id']}/recover", json={"revision": 1}).status_code == 409
    assert bench.host.get(BASE).json()["recovery_required"]
    points._recovery("one").unlink()
    bench.zoom["_identity"] = "new"
    assert (await points.check(**scope))["reason"] == "zoom_source_changed"
    bench.zoom["_identity"] = "unpublished"
    bench.reference["revision"] += 1
    assert (await points.check(**scope))["reason"] == "source_panorama_changed"
    bench.reference["revision"] -= 1
    nodes = {node["operator"]: node for node in bench.pipeline.graph["nodes"]}
    nodes["vision.detect"]["config"]["model_id"] = "replacement"
    assert (await points.check(**scope))["reason"] == "optical_area_changed"
    assert not bench.visits


@pytest.mark.anyio
@pytest.mark.parametrize("lose_return", [False, True])
async def test_controller_provides_one_verified_observation_to_one_qualified_visit(bench, scene, record, lose_return):
    bench.conditions.lose_return = lose_return
    scope = _qualify(bench, record)
    observation = geometry._observation(scene, record)
    evidence = observation.capture_evidence
    target = observation.target
    target["observation_id"] = uuid4().hex
    target["framing"] = dict(camera_id="one", source_id="wide", source_width=960, source_height=540,
                             bbox01=list(observation.box), boundary_contact=False, member_event_ids=[], **evidence)
    bench.points.visual.parking._observations[target["observation_id"]] = observation
    services = bench.services
    for name, result in {
        "snapshot": dict(ptz_device_id="one", automation_ready=True, state="holding"),
        "automation_suspension": dict(mode="active"),
        "acquire": dict(ptz_device_id="one", lease_id="held", fence=4),
        "release": dict(ptz_device_id="one", lease_id="held", fence=5, ok=True),
        "renew": {}, "submit": {}, "emergency_stop": dict(ok=True, ptz_device_id="one", state_published=True, fence=5),
    }.items():
        services.register("cameras.control."+name, AsyncMock(return_value=result))
    services.register("occurrences.capture_confirmed", AsyncMock(return_value=True))
    profile = AttentionProfile(id="profile", name="Optical", camera_id="one", ptz_device_id="one",
        source_id="wide", mode="live_panorama", same_head_observer_acknowledged=True,
        optical_point={k: scope[k] for k in ("binding_id", "revision", "zoom_source_id")},
        candidate_confirm_seconds=0, equal_priority_policy="keep_current",
        event_policies=[dict(event_type=target["event_type"], priority=8)])
    intent = AttentionIntent(
        key="episode", event_id="episode", profile_id=profile.id, ptz_device_id="one",
        pipeline_name="street", node_id="request", event_type=target["event_type"], lifecycle="open",
        target=dict(optical_observation={k: target[k] for k in (
            "observation_id", "occupancy_id", "subject_id", "subject_category", "area_id", "published_at")}),
        occupancy_id="new", subject_category="person", framing_observation=target["framing"],
        capture_evidence=evidence, event_at=evidence["published_at"], received_at=evidence["published_at"],
        original_capture=dict(camera_id="one", source_id="wide", category="person", episode_id="episode",
            member_id="member", capture_instance="reader", capture_generation=2, frame_sequence=4,
            reference=dict(occurrence_id="episode", evidence_id="first", participant_id="member",
                           observed_at=evidence["published_at"], privacy_revision=1)))
    store = AttentionStore(None)
    store.create_profile(profile)
    controller = PtzAttentionController(store=store, services=services)
    services.register("ptz_attention.optical_recovery_confirmed", controller.optical_recovery_confirmed)
    try:
        await controller.submit_intent(intent)
        for _ in range(3):
            await asyncio.sleep(0)
            await controller.tick_once()
        outcomes = [(d.action, d.reason) for d in store.list_decisions()[0]]
        assert len(bench.visits) == 1, outcomes
        services._services["occurrences.capture_confirmed"].assert_awaited()
        visit = bench.visits[0]
        assert visit.plan.prepare_pulse and "prepare_pulse" not in visit.plan.destination
        assert visit.result["acknowledged_commands"] == 2
        saved = services._services[optical_point.RUN].await_args.kwargs
        if lose_return:
            assert ("fault", "route_unconfirmed") in outcomes
            assert store.is_recovery_required("one") and visit.recovery.exists()
            async with controller._lock_for("one"):
                # A supervised recovery holds the source while waiting for the controller. Status
                # and concurrent projections must not try to acquire that source a second time.
                recovery = asyncio.create_task(bench.points._run(scope, uuid4().hex))
                await asyncio.wait_for(bench.conditions.verifying.wait(), 2.)
                assert not recovery.done()
                assert (await asyncio.wait_for(bench.points.check(**scope), 2.))["reason"] == "return_cleanup_required"
                assert (await asyncio.wait_for(bench.points.execute(**saved), 2.))["reason"] == "camera_busy"
            assert (await asyncio.wait_for(recovery, 2.))["status"] == "completed"
            assert not store.is_recovery_required("one") and not visit.recovery.exists()
            return
        assert ("route_completed", "route_return_verified") in outcomes, outcomes
        services._services["cameras.control.submit"].assert_not_called()
        assert not visit.recovery.exists()
        assert await bench.points.execute(**saved) == visit.result
        conflict = await bench.points.execute(**(saved | {"original": {}}))
        assert conflict["reason"] == "optical_key_conflict"
        consumed = await bench.points.execute(**(saved | {"command_id": uuid4().hex}))
        assert consumed["reason"] == "optical_plan_expired"
        assert len(bench.visits) == 1
    finally:
        await controller.shutdown()
        store.close()


def test_prepared_guard_changes_binding_and_requires_exact_point(bench, monkeypatch):
    original = _bind(bench)
    point = dict(id="a"*32, revision=4)
    prepared = dict(**point, destination={"kind": "preset", "preset_token": "secret"})
    catalog = AsyncMock(return_value=[prepared])
    monkeypatch.setattr(bench.points.panorama, "prepared_references", catalog)
    response = bench.host.post(BASE, json=dict(BIND, guard_point=point))
    assert response.status_code == 200, response.text
    bound = response.json()
    assert bound["binding_id"] != original["binding_id"] and not bound["qualified"]
    assert bound["guard_point"] == point and "secret" not in response.text
    for mismatch in ([], [dict(prepared, revision=5)], [prepared, prepared]):
        catalog.return_value = mismatch
        assert bench.host.post(BASE, json=dict(BIND, guard_point=point)).status_code >= 400


def test_optical_preparation_only_discovers_metadata_for_one_binding(bench, monkeypatch):
    bound = _bind(bench)
    panorama = bench.points.panorama
    camera = SimpleNamespace(discover=AsyncMock(), close=AsyncMock(), acquire=AsyncMock())
    monkeypatch.setattr(panorama, "camera_factory", lambda **kwargs: camera)
    url = f"{BASE}/{bound['binding_id']}/prepare"
    assert bench.host.post(url, json={"revision": 1}).json() == {"prepared": True}
    camera.discover.assert_awaited_once()
    camera.close.assert_awaited_once()
    camera.acquire.assert_not_awaited()
    assert not bench.visits
    assert panorama.take_navigation_metadata("one", {"revision": 2}) is None
    assert not panorama._attention_metadata
    assert bench.host.post(url, json={"revision": 2}).status_code == 409
    camera.discover.assert_awaited_once()
