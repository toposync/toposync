"""Source panoramas can qualify a parking target without a floor calibration."""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import cv2
import numpy as np
import pytest
from fastapi import FastAPI

from toposync.runtime.config_store import Pipeline
from toposync.runtime.notifications.runtime import NotificationsRuntime
from toposync.runtime.pipelines import OperatorRegistry, PipelineGraphCompiler, register_builtin_operators
from toposync.runtime.pipelines.execution import PipelineRuntimeDependencies
from toposync.runtime.pipelines.image_geometry import image_geometry
from toposync.runtime.pipelines.occurrence_sink import RecordOccurrenceRuntime
from toposync.runtime.services import ServiceRegistry
from toposync_ext_cameras.optical_observations import area_revisions
from toposync_ext_cameras.panorama_optical_bindings import pipeline_binding
from toposync_ext_cameras.panorama_optical_decision import predict
from toposync_ext_cameras.pipeline_templates import build_parking_activity_graph
from toposync_ext_cameras.pipelines import register_camera_pipeline_operators
from toposync_ext_cameras.pipelines.parking_activity import ParkingActivityRuntime
from toposync_ext_cameras.processing.optical_framing import source_box
from toposync_ext_cameras.processing.panorama_localization import PanoramaLocalizer
from toposync_ext_cameras.processing.panorama_mapping import ray_to_image_pixel
from toposync_ext_cameras.visual_regions import register_visual_region_routes
from toposync_ext_ptz_attention import optical_point
from toposync_ext_ptz_attention.models import AttentionProfile
from toposync_ext_ptz_attention.pipelines import PtzAttentionRequestRuntime, register_pipeline_operators
from toposync_ext_ptz_attention.route_capture import original_confirmed
from toposync_ext_vision.activity_evidence import ActivityEvidenceRuntime
from toposync_ext_vision.processing.tasks.crop_objects import VisionCropObjectsRuntime
from toposync_ext_vision.processing.tasks.tracking import VisionTrackRuntime

from test_activity_media import media_store
from test_activity_pipeline import dependencies as occurrence_dependencies
from test_camera_parking_activity import capture, config, person, vehicle


def graph(profile=None):
    # A real region on the synthetic panorama. Only the car's base fits.
    areas = config()["areas"][:1]
    areas[0]["region"]["strokes"] = [{"diameter01": .045, "points01": [[.446, .531]]}]
    return build_parking_activity_graph(activity={"optical_point": True, "areas": areas},
        detection_model_id="model", objective_id="events", profile_id=profile)


@pytest.mark.parametrize("profile", [None, "profile"])
def test_optical_graph_compiles_with_image_tracks_only(profile):
    registry = OperatorRegistry()
    register_builtin_operators(registry)
    register_camera_pipeline_operators(registry)
    register_pipeline_operators(registry, None)
    pipeline = graph(profile)
    PipelineGraphCompiler(registry).compile_pipeline(Pipeline(name="optical", graph=pipeline))
    nodes = {item["operator"]: item["config"] for item in pipeline["nodes"]}
    assert "camera.camera_mapping" not in nodes
    assert not nodes["camera.parking_activity"]["composition_id"]
    assert nodes["vision.track"]["use_world_anchor"] == "never"
    assert nodes["vision.track"]["default_interval_seconds"] == 0
    assert ("ptz_attention.request" in nodes) == bool(profile)


def frame(t, image, *objects):
    packet = capture(t, *objects)
    del packet.payload["mapping"]
    packet.payload["pan_tilt_zoom_state"] = {"motion_epoch": 2, "geometry_safe": True, "move_status": "idle"}
    packet.metadata.update(ptz_geometry_safe=True, ptz_motion_epoch=2)
    packet.artifacts["main"].data[:] = image
    vision = packet.payload["vision"]
    vision["detections"] = [dict(label=item["label"], label_id=None, score=item["score"],
        bbox01=item["bbox01"], model_id="model", metadata={}) for item in vision.pop("tracks")]
    return packet


class Scene:
    def __init__(self, path):
        self.image = np.random.default_rng(841).integers(0, 256, (180, 320, 3), dtype=np.uint8)
        assert cv2.imwrite(str(path / "reference.png"), self.image)
        assert cv2.imwrite(str(path / "coverage.png"), np.ones((360, 720), np.uint8))
        self.binding = {"id": "pano", "revision": 3, "width": 720, "height": 360,
                        "geometry": {"model_digest": "digest", "projection": "equirectangular"}}
        self.services = ServiceRegistry()
        self.service = register_visual_region_routes(FastAPI(), None, None, self.services)
        self.service.reference = AsyncMock(return_value=(self.binding, {"coverage": path / "coverage.png"}))
        localizer = PanoramaLocalizer({"lens": {"width": 320, "height": 180, "fx": 270, "fy": 270,
            "cx": 160, "cy": 90}, "captures": [{"id": "guard", "rotation_matrix": np.eye(3).tolist()}]},
            [{"id": "guard", "path": str(path / "reference.png")}], allow_model_download=False)
        localizer.coverage_mask = cv2.imread(str(path / "coverage.png"), cv2.IMREAD_GRAYSCALE)
        self.service.localizer = AsyncMock(return_value=localizer)
        self.service.localize = AsyncMock(wraps=self.service.localize)
        dependencies = PipelineRuntimeDependencies(services=self.services)
        nodes = {item["id"]: item["config"] for item in graph()["nodes"]}
        self.runtime = ParkingActivityRuntime(nodes["parking"], dependencies)
        self.tracker = VisionTrackRuntime(nodes["track"], dependencies)

    async def feed(self, t, *objects):
        async def blocking(function, *args, concurrency_key=None, **kwargs):
            return function(*args, **kwargs)

        events = []
        context = SimpleNamespace(pipeline_name="merged", stats_node_occurrences=(("street", "parking"),),
                                  emit=AsyncMock())
        packet = frame(t, self.image, *objects)
        for track in await self.tracker.process_packet(packet, SimpleNamespace(run_blocking=blocking)):
            events.extend(await self.runtime.process_packet(track, context))
        return events

    async def observe(self):
        events = []
        for tick in range(10):
            events.extend(await self.feed(100 + tick / 4, vehicle(), person()))
        assert events
        return events[0]


async def request(packet, path):
    """Pass the actual crop, committed occurrence and attention intent back to Cameras."""
    nodes = {item["id"]: item["config"] for item in graph("profile")["nodes"]}
    profile = AttentionProfile(id="profile", name="Parking", mode="shadow", camera_id="one", ptz_device_id="one",
        source_id="wide", same_head_observer_acknowledged=True, equal_priority_policy="keep_current",
        optical_point={"binding_id": "parking", "revision": 1, "zoom_source_id": "zoom"},
        event_policies=[{"event_type": packet.payload["event_type"]}])
    history = NotificationsRuntime(data_dir=path)
    history.activity_media = media_store(path)
    dependencies = occurrence_dependencies(history)
    dependencies.services.register("occurrences.capture_confirmed", history.capture_confirmed)
    sink = RecordOccurrenceRuntime(nodes["occurrence"], dependencies)
    controller = SimpleNamespace(store=SimpleNamespace(get_profile=lambda _: profile), submit_intent=AsyncMock())
    runtime = PtzAttentionRequestRuntime(nodes["attention"], dependencies, controller)
    await sink.prepare(None)
    try:
        cropped, = await VisionCropObjectsRuntime(nodes["activity_capture"]).process_packet(packet, None)
        observed, = await ActivityEvidenceRuntime(nodes["activity_evidence"]).process_packet(cropped, None)
        admitted, = await sink.process_packet(observed, None)
        await runtime.process_packet(admitted, SimpleNamespace(node_id="attention", pipeline_name="street"))
        intent = controller.submit_intent.await_args.args[0]
        await sink._capture_queue.join()
        assert await original_confirmed(dependencies.services, intent)
        assert intent.original_capture.episode_id == packet.payload["event_id"]
        assert intent.framing_observation.panorama is None
        return {"camera_id": "one", "source_id": "wide",
                "optical_observation": optical_point.target(profile, intent, time.time())}
    finally:
        await sink.shutdown()
        history.activity_media.storage.close()


def test_one_localization_per_frame_car_area_person_extent_and_same_frame_pixels(tmp_path):
    async def scenario():
        scene = Scene(tmp_path)
        event = await scene.observe()
        assert event.payload["event_type"] == "person_near_car.front"
        assert "mapping" not in event.payload and "world_anchor" not in event.payload
        assert scene.service.localize.await_count == 10
        assert "optical_observation" in event.payload["parking_activity"]
        kwargs = await request(event, tmp_path)
        observation = await scene.services.call("cameras.visual_region.parking_observation", **kwargs)
        assert observation.area_revisions == area_revisions(scene.runtime.config)
        registered = pipeline_binding(Pipeline(name="street", graph=graph()), "one", "wide", observation.reference)
        for key in ("area_revisions", "pipeline_id", "model_id", "policy_digest"):
            assert getattr(observation, key) == registered[key]
        predicted, aim = predict({"policy": registered, "reference": observation.reference},
                                 scene.service.localizer.return_value, observation)
        assert predicted["decision"] == "observe" and aim is None
        assert predicted["reason"] == "attention_physical_qualification_required"
        assert observation.motion_epoch == 2 and observation.box == pytest.approx(person()[2])
        assert observation.capture_evidence == event.payload["capture_evidence"]
        assert observation.episode_id == event.payload["event_id"]
        assert observation.image_box == tuple(event.payload["subject"]["bbox01"])
        assert len(observation.corners) == 4
        for ray, x, y in [(observation.center, .3, .505), (observation.corners[0], .275, .34)]:
            pixel = ray_to_image_pixel(ray, observation.located["lens"],
                                       rotation_matrix=observation.located["rotation_matrix"])
            assert pixel == pytest.approx((319*x, 179*y))
        assert observation.base == pytest.approx((.446, .531), abs=.003)
        event.artifacts["main"].data[:] = 0
        observation.located.clear()
        assert not observation.image.flags.writeable
        second = scene.service.parking.require(**kwargs)
        assert second.located["rotation_matrix"] and np.array_equal(second.image, scene.image)
    asyncio.run(scenario())


def test_untrusted_fields_other_cameras_late_use_and_replaced_reference_fail(tmp_path, monkeypatch):
    async def scenario():
        scene = Scene(tmp_path)
        kwargs = await request(await scene.observe(), tmp_path)
        store = scene.service.parking
        target = kwargs["optical_observation"]
        for rejected in ({"camera_id": "other"}, {"source_id": "zoom"}):
            with pytest.raises(ValueError, match="optical_observation_mismatch"):
                store.require(**{**kwargs, **rejected})
        for rejected in ({"occupancy_id": "other"}, {"area_id": "south"}, {"subject_id": "other"},
                         {"event_type": "car_arrival.front"}, {"subject_category": "car"},
                         {"published_at": time.time() + 10}, {"sequence": 1}, {"generation": 3},
                         {"generation": False}, {"capture_instance": "other"}, {"center": [1, 0, 0]}, {"image_path": "other"},
                         {"framing": {**target["framing"], "bbox01": vehicle()[2]}}):
            with pytest.raises(ValueError, match="optical_observation_mismatch"):
                store.require(**{**kwargs, "optical_observation": {**target, **rejected}})
        with pytest.raises(ValueError, match="optical_observation_unavailable"):
            store.require(**{**kwargs, "optical_observation": {**target, "observation_id": "unknown"}})
        with monkeypatch.context() as patch:
            patch.setattr(time, "time", lambda: target["published_at"] + 2)
            with pytest.raises(ValueError, match="capture_expired"):
                store.require(**kwargs)
        scene.binding.update(revision=4)
        with pytest.raises(ValueError, match="source_panorama_changed"):
            await store.resolve(**kwargs)
        with pytest.raises(ValueError, match="optical_observation_unavailable"):
            store.require(**kwargs)
    asyncio.run(scenario())


@pytest.mark.parametrize("problem", ["pose", "image", "transform", "regions", "decision", "epoch"])
def test_untrusted_frame_cannot_be_promoted_even_when_it_keeps_the_same_sequence(tmp_path, problem):
    async def scenario():
        scene = Scene(tmp_path)
        store = scene.service.parking
        event = await scene.observe()
        geometry = event.artifacts["main"].metadata["image_geometry"]
        regions = scene.runtime.regions
        located = await store.localize(packet=event, geometry=geometry, regions=regions)
        # Use the same observed car base as the area operator.
        key = event.payload["parking_activity"]["members"][0]["tracklet_id"]
        bases = {key: (.2, .66)}
        decisions, _ = await scene.service.evaluate_bases(
            regions=regions, geometry=geometry, located=located, bases=bases, previous={})
        assert decisions[key]["membership"] == [True]
        if problem == "pose":
            located["rotation_matrix"] = np.eye(3).tolist()
            located["rotation_matrix"][0][0] = -1
        if problem == "image":
            event.artifacts["main"].data[0, 0, 0] ^= 1
        if problem == "transform":
            geometry["to_source"][0][2] += 1
        if problem == "regions":
            regions[0].strokes[0].diameter01 *= 2
        if problem == "decision":
            decisions[key]["membership"] = [False]
        if problem == "epoch":
            event.payload["pan_tilt_zoom_state"]["motion_epoch"] += 1
        expected = {"image": "optical_image_changed", "epoch": "unverified_view"}
        with pytest.raises(ValueError, match=expected.get(problem, "optical_frame_mismatch")):
            await store.remember(packet=event, config=scene.runtime.config, located=located,
                geometry=geometry, bases=bases, decisions=decisions, pipeline_id="street")
    asyncio.run(scenario())


def test_frame_qualification_rejects_unstable_views_and_other_sources(tmp_path):
    async def scenario():
        scene = Scene(tmp_path)
        packet = frame(5, scene.image, vehicle())
        arguments = dict(packet=packet, regions=scene.runtime.regions,
                         geometry=packet.artifacts["main"].metadata["image_geometry"])
        for invalid in ({"geometry_safe": False}, {"move_status": "moving"}, {"motion_epoch": None}):
            state = packet.payload["pan_tilt_zoom_state"]
            packet.payload["pan_tilt_zoom_state"] = {**state, **invalid}
            with pytest.raises(ValueError, match="unverified_view"):
                await scene.service.parking.localize(**arguments)
            packet.payload["pan_tilt_zoom_state"] = state
        packet.payload["source"]["source_id"] = "zoom"
        with pytest.raises(ValueError, match="panorama_source_geometry_changed"):
            await scene.service.parking.localize(**arguments)
        packet.payload["source"]["source_id"] = "wide"
        scene.binding["geometry"].update(projection="image_plane")
        with pytest.raises(ValueError, match="source_panorama_geometry_incompatible"):
            await scene.service.parking.localize(**arguments)
        assert not scene.service.localize.await_count
    asyncio.run(scenario())


def test_optical_box_uses_the_actual_projected_corners_and_rejects_padding():
    geometry = image_geometry(640, 360, {})
    geometry.update(image_size=[320, 180], to_source=[[1, .12, 50], [0, 1, 70], [0, 0, 1]])
    extent = source_box(geometry, (.2, .2, .6, .6))
    assert extent.pixels[1][0] != extent.pixels[4][0]
    assert extent.pixels[0] == pytest.approx((319*.4 + .12*179*.4 + 50, 179*.4 + 70))
    geometry["valid_domains"] = [{"size": [160, 90], "matrix": np.eye(3).tolist()}]
    with pytest.raises(ValueError, match="projective_support_missing"):
        source_box(geometry, (.2, .2, .6, .6))


@pytest.mark.parametrize("maneuver", [True, False])
def test_parked_car_requires_a_same_view_maneuver_before_issuing_its_own_handle(tmp_path, maneuver):
    async def scenario():
        scene = Scene(tmp_path)
        events = []
        for tick, x in enumerate(([.14, .17] if maneuver else [.2, .2]) + [.2]*9):
            events.extend(await scene.feed(100 + tick / 2, vehicle(x)))
        if not maneuver:
            assert not events
            return
        event, = events
        assert event.payload["event_type"] == "car_arrival.front"
        proof = scene.service.parking.require(**await request(event, tmp_path))
        # The tracker smooths the detector rectangle during the manoeuvre.
        assert proof.box == pytest.approx(event.payload["subject"]["bbox01"])
        assert proof.target["subject_category"] == "car"
        assert proof.target["subject_id"] == event.payload["tracklet_id"]
    asyncio.run(scenario())


def test_active_reference_is_required_again_when_evaluating_the_frame(tmp_path):
    async def scenario():
        scene = Scene(tmp_path)
        packet = frame(5, scene.image, vehicle())
        geometry = packet.artifacts["main"].metadata["image_geometry"]
        regions = scene.runtime.regions
        located = await scene.service.parking.localize(packet=packet, geometry=geometry, regions=regions)
        scene.binding["geometry"]["model_digest"] = "changed"
        with pytest.raises(ValueError, match="source_panorama_changed"):
            await scene.service.evaluate_bases(
                regions=regions, geometry=geometry, located=located, bases={"car": (.2, .66)}, previous={})
    asyncio.run(scenario())


def test_unavailable_framing_in_older_camera_package_does_not_hide_broken_dependencies(monkeypatch):
    import builtins
    import sys

    from toposync_ext_ptz_attention.framing import _observe_box

    module = "toposync_ext_cameras.processing.optical_framing"
    with monkeypatch.context() as patch:
        patch.setitem(sys.modules, module, None)
        assert _observe_box({}, {}, None, None, {}) is None
    original = builtins.__import__

    def missing_dependency(name, *args, **kwargs):
        if name == module:
            raise ModuleNotFoundError("missing dependency", name="other_dependency")
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", missing_dependency)
    with pytest.raises(ModuleNotFoundError, match="missing dependency"):
        _observe_box({}, {}, None, None, {})


@pytest.mark.parametrize("case", ["matched", "unrelated", "ambiguous", "revision", "epoch", "expired"])
def test_relative_parking_measurement_never_issues_an_optical_proof(tmp_path, case):
    async def scenario():
        scene = Scene(tmp_path)
        store = scene.service.parking

        async def locate(tick, image, epoch):
            packet = frame(tick, image, vehicle())
            packet.payload["pan_tilt_zoom_state"].update(motion_state="stable", motion_epoch=epoch)
            packet.metadata["ptz_motion_epoch"] = epoch
            return await store.localize(packet=packet, geometry=packet.artifacts["main"].metadata["image_geometry"],
                                        regions=scene.runtime.regions)

        original = await locate(1, scene.image, 2)
        assert "parking_frame_id" in original
        reason = ("panorama_visual_localization_ambiguous" if case == "ambiguous"
                  else "panorama_visual_localization_failed")

        async def lost(camera, source, binding, paths, image, evidence, geometry):
            return {"status": "unlocalized", "reason": reason, "capture_evidence": evidence}

        scene.service.localize = AsyncMock(side_effect=lost)
        with pytest.raises(ValueError, match=reason):
            await locate(2, scene.image, 3)
        if case == "revision":
            scene.binding["geometry"]["model_digest"] = "changed"
            reason = "source_panorama_changed"
        if case == "expired":
            for anchor in store._references.values():
                anchor.origin["published_at"] -= 121
        if case in {"expired", "unrelated"}:
            reason = "panorama_visual_retry_deferred"
        if case != "matched":
            image = np.zeros_like(scene.image) if case == "unrelated" else scene.image
            with pytest.raises(ValueError, match=reason):
                await locate(3, image, 4 if case == "epoch" else 3)
            return
        measured = await locate(3, scene.image, 3)
        assert measured["continuity_only"] and "parking_frame_id" not in measured
        assert measured["reference_capture"] == original["capture_evidence"]
        assert measured["capture_evidence"] != original["capture_evidence"]
        assert scene.service.localize.await_count == 1
        assert not store._views
    asyncio.run(scenario())


def test_parking_retries_from_completion_and_never_throttles_new_views(tmp_path, monkeypatch):
    from toposync_ext_cameras import optical_observations

    async def scenario():
        scene = Scene(tmp_path)
        store = scene.service.parking
        clock = 0.
        monkeypatch.setattr(optical_observations, "time", SimpleNamespace(time=time.time, monotonic=lambda: clock))

        async def locate(tick, *, epoch=2, generation=0, moved=False):
            packet = frame(tick, scene.image, vehicle())
            packet.payload["pan_tilt_zoom_state"].update(motion_state="stable", motion_epoch=epoch)
            packet.metadata["ptz_motion_epoch"] = epoch
            geometry = packet.artifacts["main"].metadata["image_geometry"]
            geometry["capture_evidence"]["generation"] = generation
            packet.payload["capture_evidence"]["generation"] = generation
            return await store.localize(packet=packet, geometry=geometry, regions=scene.runtime.regions,
                                        evidence_timeout_seconds=1.25, after_movement=moved)

        failure = "panorama_visual_support_insufficient"

        async def lost(camera, source, binding, paths, image, evidence, geometry):
            nonlocal clock
            clock += 4
            return {"status": "unlocalized", "reason": failure, "capture_evidence": evidence}

        original = scene.service.localize
        scene.service.localize = AsyncMock(side_effect=lost)
        for tick, at, reason in [(1, 0, failure), (2, 5.24, "panorama_visual_retry_deferred"),
                                 (3, 5.25, failure), (4, 11.74, "panorama_visual_retry_deferred"),
                                 (5, 11.75, failure)]:
            clock = at
            with pytest.raises(ValueError, match=reason):
                await locate(tick)
        assert scene.service.localize.await_count == 3
        with pytest.raises(ValueError, match=failure):
            await locate(6, generation=1)
        with pytest.raises(ValueError, match=failure):
            await locate(7, generation=1, epoch=3)
        scene.service.localize = original
        assert "parking_frame_id" in await locate(8, generation=1, epoch=3, moved=True)
        assert "parking_frame_id" in await locate(9, generation=1, epoch=3)
        assert not store._retries

    asyncio.run(scenario())


def test_parking_search_is_exclusive_and_released_after_cancel(tmp_path):
    async def scenario():
        scene = Scene(tmp_path)
        store = scene.service.parking
        started = asyncio.Event()

        async def pending(*args):
            started.set()
            await asyncio.Event().wait()

        async def locate(tick):
            packet = frame(tick, scene.image, vehicle())
            return await store.localize(packet=packet, geometry=packet.artifacts["main"].metadata["image_geometry"],
                                        regions=scene.runtime.regions)

        original = scene.service.localize
        scene.service.localize = AsyncMock(side_effect=pending)
        first = asyncio.create_task(locate(1))
        await asyncio.wait_for(started.wait(), 2)
        with pytest.raises(ValueError, match="visual_region_busy"):
            await locate(2)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        scene.service.localize = original
        assert "parking_frame_id" in await locate(3)

    asyncio.run(scenario())
