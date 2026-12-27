import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import numpy as np
import pytest

from toposync.runtime.config_store import Pipeline
from toposync.runtime.notifications.activity_media import ActivityMediaStore
from toposync.runtime.notifications.runtime import NotificationsRuntime
from toposync.runtime.pipelines import OperatorRegistry, PipelineGraphCompiler, register_builtin_operators
from toposync.runtime.pipelines.occurrence_sink import RecordOccurrenceRuntime
from toposync.runtime.pipelines.storage import PipelineStorageManager, PipelineStorageSettings
from toposync.runtime.pipelines.execution import PipelineRuntimeDependencies
from toposync.runtime.pipelines.image_geometry import image_geometry
from toposync.runtime.pipelines.runtime import Artifact, Lifecycle, Packet
from toposync.runtime.services import ServiceRegistry
from toposync_ext_cameras.pipeline_templates import build_parking_activity_graph
from toposync_ext_cameras.pipelines import register_camera_pipeline_operators
from toposync_ext_cameras.pipelines.parking_activity import ParkingActivityConfig, ParkingActivityRuntime
from toposync_ext_cameras.processing.visual_region import evaluate_mapped_bases
from toposync_ext_ptz_attention.framing import observe_framing
from toposync_ext_ptz_attention.models import AttentionProfile, AttentionTarget
from toposync_ext_ptz_attention.pipelines import PtzAttentionRequestRuntime, register_pipeline_operators
from toposync_ext_ptz_attention.route_capture import original_confirmed
from toposync_ext_vision.activity_evidence import ActivityEvidenceRuntime
from toposync_ext_vision.pipelines.schemas import VisionTrackConfig
from toposync_ext_vision.processing.tasks.crop_objects import VisionCropObjectsRuntime
from toposync_ext_vision.processing.tasks.event_assembler import TrackEventAssembler


def config():
    return {"composition_id": "map", "areas": [
        {"id": name, "fallback": name == "street",
         "region": {"camera_id": "one", "source_id": "wide", "name": name,
                    "reference": {"artifact_id": "pano", "revision": 3, "geometry_digest": "digest"},
                    "strokes": [{"diameter01": .1, "points01": [[(index + .5) / 4, .5]]}]}}
        for index, name in enumerate(("front", "south", "north", "street"))]}


def graph(profile_id=None):
    return build_parking_activity_graph(activity=config(), detection_model_id="model", objective_id="events",
                                        profile_id=profile_id)


def test_registered_template_and_policy_order():
    registry = OperatorRegistry()
    register_builtin_operators(registry)
    register_camera_pipeline_operators(registry)
    register_pipeline_operators(registry, None)
    for profile in [None, "profile"]:
        pipeline = graph(profile)
        PipelineGraphCompiler(registry).compile_pipeline(Pipeline(name="parking", graph=pipeline))
        for node in pipeline["nodes"]:
            registry.get(node["operator"]).config_model.model_validate(node["config"])
        assert (pipeline["nodes"][-1]["operator"] == "ptz_attention.request") == bool(profile)
        assert next(n for n in pipeline["nodes"] if n["id"] == "track")["config"]["default_interval_seconds"] == 0
    parsed = ParkingActivityConfig.model_validate(config())
    policies = parsed.event_policies()
    assert [item["priority"] for item in policies] == list(range(8, 0, -1))
    assert [item["event_type"] for item in policies] == [
        "person_near_car.front", "person_near_car.south", "person_near_car.north",
        "car_arrival.front", "car_arrival.south", "car_arrival.north", "person_near_car.street", "car_arrival.street"]
    assert parsed.resolve_area([False, False, False, True]) == 3
    assert parsed.resolve_area([False, None, False, True]) is None
    assert parsed.resolve_area([True, True, False, True]) is None
    assert parsed.resolve_area([True, False, False, True]) == 0
    larger = config()
    larger["areas"].insert(3, {**larger["areas"][2], "id": "extra"})
    assert [item["priority"] for item in ParkingActivityConfig.model_validate(larger).event_policies()] == list(range(10, 0, -1))
    invalid = config()
    invalid["areas"][1]["region"]["reference"]["revision"] = 4
    with pytest.raises(ValueError):
        ParkingActivityConfig.model_validate(invalid)


def vehicle(x=.20, key="car"):
    return (key, "car", [x - .09, .42, x + .09, .66], .85)


def person(x=.30, key="person"):
    return (key, "person", [x - .025, .34, x + .025, .67], .82)


def capture(t, *objects, epoch=0, generation=0, revision=2, anchored=True, stable=False):
    evidence = {"capture_instance": "camera", "generation": generation, "sequence": int(100*t) + 1,
                "published_at": time.time()}
    tracks = []
    for key, label, box, score in objects:
        item = {"tracklet_id": key, "tracking_id": key, "tracker_track_id": key, "raw_tracking_id": key,
                "label": label, "score": score, "bbox01": box, "camera_id": "one", "source_stream_id": "stream",
                "model_id": "model", "tracker_id": "byte_world",
                "metadata": {"observation_state": "detection_associated", "world_projection": {
                    "status": "estimated", "support_radius_m": .1, "extrapolated": False}}}
        if anchored or label == "person":
            item["world_anchor"] = {"x": 1 if label == "car" else 3, "z": 2}
        tracks.append(item)
    geometry = image_geometry(320, 180, evidence)
    located = {"capture_evidence": evidence, "source_id": "wide", "source_artifact_id": "pano",
               "source_artifact_revision": 3, "revision": revision, "geometry_digest": "digest",
               "rotation_matrix": np.eye(3).tolist(), "validation_p95_pixels": 1, "analysis_width": 320,
               "support_pixels": [[10, 10], [310, 10], [310, 170], [10, 170], [66, 110]],
               "lens": {"width": 320, "height": 180, "fx": 270, "fy": 270, "cx": 160, "cy": 90}}
    return Packet.create(stream_id="stream", payload={
        "source": {"device_id": "one", "source_id": "wide"}, "source_stream_id": "stream", "camera_id": "one",
        **({"pan_tilt_zoom_state": dict(geometry_safe=True, motion_state="stable", motion_epoch=epoch)} if stable else {}),
        "capture_evidence": evidence, "media": {"ts": t}, "frame_ts": t, "vision": {"tracks": tracks},
        "mapping": {"composition_id": "map", "calibrated_view_id": "job", "panorama_revision": revision,
                    "status": "mapped", "pose_evidence": "visual_frame_rotation", "motion_epoch": epoch,
                    "visual_localization": located}},
        artifacts={"main": Artifact("main", np.zeros((180, 320, 3), np.uint8), metadata={"image_geometry": geometry})})


class Scene:
    def __init__(self):
        self.visible = False
        self.services = ServiceRegistry()
        self.services.register("cameras.visual_region.evaluate_bases", self.evaluate)
        self.runtime = ParkingActivityRuntime(config(), PipelineRuntimeDependencies(services=self.services))
        self.tracker = TrackEventAssembler(VisionTrackConfig(default_interval_seconds=0))

    async def evaluate(self, *, bases, previous, **kwargs):
        return {key: {"base": point, "error_pixels": 1,
                      "membership": [int(point[0]*4) == index for index in range(4)]}
                for key, point in bases.items()}, set(previous) if self.visible else set()

    async def feed(self, t, *objects, **options):
        events = []
        for packet in await self.tracker.process_packet(capture(t, *objects, **options), None):
            events.extend(await self.runtime.process_packet(packet, None))
        return events


@pytest.mark.parametrize("times", [(0, 1, 2, 3), (0, .9, 2, 3.1), (0, 1, 2, 3.5, 4.5, 5.5, 6.5)])
def test_slow_sampling_preserves_four_consecutive_person_observations(times):
    async def scenario():
        scene = Scene()
        for timestamp in times[:-1]:
            assert not await scene.feed(timestamp, vehicle(), person())
        opened, = await scene.feed(times[-1], vehicle(), person())
        assert opened.lifecycle == Lifecycle.OPEN
        assert opened.payload["event_type"] == "person_near_car.front"
        assert opened.payload["parking_activity"]["observed_seconds"] == pytest.approx(times[-1] - times[-4])
    asyncio.run(scenario())


def test_slow_sampling_does_not_admit_a_passerby():
    async def scenario():
        scene = Scene()
        for timestamp, x in enumerate((.12, .18, .24, .30)):
            assert not await scene.feed(timestamp, vehicle(), person(x))
        assert "presence_unconfirmed" in scene.runtime.scene.reasons.values()
    asyncio.run(scenario())


def test_person_before_solo_stop_keeps_original_and_vehicle_base():
    async def scenario():
        scene = Scene()
        for t in [0, .5, 1, 1.5]:
            assert not await scene.feed(t, vehicle(), person())
        opened, = await scene.feed(2, person(), vehicle())
        assert opened.lifecycle == Lifecycle.OPEN
        assert opened.payload["event_type"] == "person_near_car.front"
        assert opened.payload["world_anchor"] == {"x": 1, "z": 2}
        assert opened.payload["subject"]["category"] == "person"
        assert opened.payload["subject"]["bbox01"] == person()[2]
        assert opened.payload["parking_activity"]["observed_seconds"] == 2
        crop = VisionCropObjectsRuntime(next(node for node in graph()["nodes"] if node["id"] == "activity_capture")["config"])
        evidence = ActivityEvidenceRuntime()
        update, = await scene.feed(2.5, vehicle(), person())
        closed, = await scene.feed(3, vehicle())
        for item in [opened, update, closed]:
            cropped, = await crop.process_packet(item, None)
            output, = await evidence.process_packet(cropped, None)
            value = output.payload["activity_observation"]
            assert value["lifecycle"] == item.lifecycle.value.upper()
            assert value["episode_id"] == opened.payload["event_id"]
            if item.lifecycle != Lifecycle.CLOSE:
                assert output.artifacts["activity_capture"].metadata["subject_evidence_id"] == value["evidence_id"]
                framing = observe_framing(output, output.payload["subject"]["bbox01"],
                                          AttentionTarget(world_anchor=output.payload["world_anchor"]))
                assert framing.panorama is not None
        assert closed.lifecycle == Lifecycle.CLOSE
    asyncio.run(scenario())


@pytest.mark.parametrize("measurement", ["parked", "arriving", "stale", "invalid", "alternating"])
def test_parking_maneuver_uses_measurements_after_view_change(measurement):
    async def scenario():
        scene = Scene()
        for t in range(5):
            assert not await scene.feed(t, vehicle(.2))
        events = []
        # A tracker can keep extrapolating toward a parked car after the camera stops.
        for t, x in enumerate([.38, .50, .60, .60, .60, .60, .60, .60], 5):
            frame = capture(t, vehicle(x), epoch=1)
            observed = x if measurement == "arriving" else .60
            left, top, right, bottom = vehicle(observed)[2]
            shape = {"capture_evidence": frame.payload["capture_evidence"],
                     "polygon01": [[left, top], [right, top], [right, bottom], [left, bottom]],
                     "center01": [observed, (top + bottom) / 2], "base01": [observed, bottom]}
            if measurement == "stale":
                shape["capture_evidence"] = dict(shape["capture_evidence"], sequence=0)
            if measurement == "invalid":
                shape["polygon01"][0][0] = float("nan")
            if measurement != "alternating" or t % 2:
                frame.payload["vision"]["tracks"][0]["metadata"]["source_shape"] = shape
            for packet in await scene.tracker.process_packet(frame, None):
                events.extend(await scene.runtime.process_packet(packet, None))
        if measurement == "arriving":
            assert events[0].payload["event_type"] == "car_arrival.north"
            assert events[0].payload["parking_activity"]["stopped_at"] == 7
        else:
            assert events == []
            assert not scene.runtime.scene.candidates

    asyncio.run(scenario())


@pytest.mark.parametrize("person_x,expected", [(.34, False), (.70, True)])
def test_person_association_uses_the_same_vehicle_box_as_stop_detection(person_x, expected):
    async def scenario():
        scene = Scene()
        events = []
        for i in range(5):
            frame = capture(i / 2, vehicle(.38 + .01 * i), person(person_x))
            frame.payload["vision"]["tracks"][0]["metadata"]["source_shape"] = {
                "capture_evidence": frame.payload["capture_evidence"], "base01": [.60, .66],
                "center01": [.60, .54], "polygon01": [[.51, .42], [.69, .42], [.69, .66], [.51, .66]]}
            for packet in await scene.tracker.process_packet(frame, None):
                events.extend(await scene.runtime.process_packet(packet, None))
        assert bool(events) == expected
        if expected:
            assert events[0].payload["event_type"] == "person_near_car.north"

    asyncio.run(scenario())


@pytest.mark.parametrize("last_step, expected", [(.0075, False), (.0085, True), (.010, True)])
def test_maneuver_completed_by_a_small_final_step_still_needs_a_full_stop(last_step, expected):
    async def scenario():
        scene = Scene()
        # The first translation restarts the stop. The second can prove
        # movement across the full window while still overlapping that stop.
        for tick, x in enumerate([.20, .226] + [.226 + last_step] * 5):
            events = await scene.feed(tick, vehicle(x))
            if tick < 6 or not expected:
                assert not events
            else:
                arrival, = events
                assert arrival.payload["event_type"] == "car_arrival.front"
                assert arrival.payload["parking_activity"]["stopped_at"] == 2
    asyncio.run(scenario())


def test_arrival_requires_witnessed_maneuver_and_four_seconds():
    async def scenario():
        scene = Scene()
        for t in range(7):
            assert not await scene.feed(t, vehicle())
        for t, x in [(7, .34), (8, .46), (9, .6), (10, .6), (11, .6), (12, .6)]:
            assert not await scene.feed(t, vehicle(x))
        opened, = await scene.feed(13, vehicle(.6))
        assert opened.payload["event_type"] == "car_arrival.north"
        activity = opened.payload["parking_activity"]
        assert activity["stopped_at"] == 9 and activity["expires_at"] == 609
        closed, = await scene.feed(14, vehicle(.6, "new"), epoch=1)
        assert closed.lifecycle == Lifecycle.CLOSE
        for t in [15, 16, 17]:
            assert not await scene.feed(t, vehicle(.6, "new"), epoch=1)
        reopened, = await scene.feed(18, vehicle(.6, "new"), epoch=1)
        recovered = reopened.payload["parking_activity"]
        assert recovered["occupancy_id"] == activity["occupancy_id"]
        assert recovered["observed_seconds"] == 8
        assert recovered["expires_at"] == 609
        closed, = await scene.feed(19, vehicle(.6), epoch=1, revision=3)
        assert closed.lifecycle == Lifecycle.CLOSE
        for t in range(20, 26):
            assert not await scene.feed(t, vehicle(.6), epoch=1, revision=3)
    asyncio.run(scenario())


def test_simultaneous_targets_choose_one_and_close_before_supersession():
    async def scenario():
        scene = Scene()
        for t in [0, .5, 1, 1.5, 2, 2.5, 3, 3.5, 4]:
            results = await scene.feed(t, vehicle(), vehicle(.55, "second"), person(.65, "other"),
                                       *([person()] if t >= 2 else []))
            if 2 <= t < 4:
                assert [item.payload["event_type"] for item in results] == ["person_near_car.north"]
        assert [item.lifecycle for item in results] == [Lifecycle.CLOSE, Lifecycle.OPEN]
        assert results[1].payload["event_type"] == "person_near_car.front"
    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["occupant", "roof", "motorcycle", "walking", "truncated", "ambiguous"])
def test_rejected_cases(mode):
    async def scenario():
        scene = Scene()
        for i in range(11):
            car = vehicle(.09 if mode == "truncated" else .2)
            who = person(.18 + i*.04 if mode == "walking" else .3)
            if mode == "occupant":
                who = ("person", "person", [.18, .46, .21, .54], .90)
            if mode == "roof":
                who = ("person", "person", [.18, .36, .21, .42], .59)
            if mode == "motorcycle":
                car = ("car", "motorcycle", car[2], .92)
            if mode == "truncated":
                who = person(.19)
            extras = [vehicle(.40, "second")] if mode == "ambiguous" else []
            assert not await scene.feed(i / 2, car, who, *extras)
    asyncio.run(scenario())


@pytest.mark.parametrize("box", [[.18, .46, .21, .54], [.18, .45, .21, .65]])
def test_vehicle_overlap_cannot_prove_whether_person_is_outside(box):
    async def scenario():
        scene = Scene()
        for i in range(11):
            assert not await scene.feed(i / 2, vehicle(), ("person", "person", box, .9))
        assert "vehicle_overlap_unconfirmed" in scene.runtime.scene.reasons.values()
        # The first unambiguous observation cannot inherit time from the overlap.
        assert not await scene.feed(5.5, vehicle(), person(.2))
    asyncio.run(scenario())


def test_observation_without_vehicle_world_anchor_cannot_borrow_person_position():
    async def scenario():
        scene = Scene()
        for i in range(5):
            result = await scene.feed(i / 2, vehicle(), person(), anchored=False)
        assert "world_anchor" not in result[0].payload
        assert result[0].payload["parking_activity"]["reason"] == "world_anchor_unavailable"
    asyncio.run(scenario())


def test_region_support_and_visibility_are_measured_on_original_geometry():
    frame = capture(1, vehicle())
    geometry = frame.artifacts["main"].metadata["image_geometry"]
    located = frame.payload["mapping"]["visual_localization"]
    coverage = np.ones((240, 480), np.uint8)
    positions, _ = evaluate_mapped_bases([coverage], coverage, geometry, located, {"car": [.2, .66]}, {})
    assert positions["car"]["membership"] == [True]
    _, visible = evaluate_mapped_bases([coverage], coverage, geometry, located, {}, {"id": positions["car"]["base"]})
    assert visible == {"id"}
    located["support_pixels"].pop()
    unsupported, _ = evaluate_mapped_bases([coverage], coverage, geometry, located, {"car": [.2, .66]}, {})
    assert unsupported["car"] is None


def test_selected_subject_reaches_shadow_with_committed_original_and_close(tmp_path):
    async def scenario():
        nodes = {node["id"]: node["config"] for node in graph("shadow")["nodes"]}
        profile = AttentionProfile(
            id="shadow", name="Parking", mode="shadow", camera_id="one", ptz_device_id="one",
            source_id="wide", composition_id="map", panorama_element_id="pano",
            same_head_observer_acknowledged=True, equal_priority_policy="keep_current",
            attention_region=[{"x": 0, "z": 0}, {"x": 5, "z": 0}, {"x": 5, "z": 5}, {"x": 0, "z": 5}],
            home_target={"x": 2, "z": 2}, event_policies=[{
                **policy, "route": {"job_id": "job", "route_id": "front", "route_revision": 1}}
                for policy in ParkingActivityConfig.model_validate(config()).event_policies()])
        controller = SimpleNamespace(store=SimpleNamespace(get_profile=lambda _: profile), submit_intent=AsyncMock())
        storage = PipelineStorageManager(data_dir=tmp_path, files_dir=tmp_path / "files",
                                         settings=PipelineStorageSettings(min_free_bytes=1))
        history = NotificationsRuntime(data_dir=tmp_path)
        history.activity_media = ActivityMediaStore(storage)
        scene = Scene()
        for service, callback in {"register_recorder": history.register_occurrence_recorder,
                                  "unregister_recorder": history.unregister_occurrence_recorder,
                                  "record": history.record_occurrence, "capture": history.capture_occurrence,
                                  "capture_failed": history.capture_failed,
                                  "capture_confirmed": history.capture_confirmed}.items():
            scene.services.register(f"occurrences.{service}", callback)
        dependencies = PipelineRuntimeDependencies(services=scene.services)
        sink = RecordOccurrenceRuntime(nodes["occurrence"], dependencies)
        request = PtzAttentionRequestRuntime(nodes["attention"], dependencies, controller)
        activity = ActivityEvidenceRuntime(nodes["activity_evidence"])
        crop = VisionCropObjectsRuntime(nodes["activity_capture"])
        context = SimpleNamespace(node_id="attention", pipeline_name="parking")
        await sink.prepare(None)
        try:
            for tick in range(7):
                events = await scene.feed(100 + tick / 2, vehicle(), *([person()] if tick < 6 else []), stable=True)
                for event in events:
                    cropped, = await crop.process_packet(event, None)
                    observed, = await activity.process_packet(cropped, None)
                    admitted, = await sink.process_packet(observed, None)
                    await request.process_packet(admitted, context)
                    intent = controller.submit_intent.await_args.args[0]
                    assert intent.event_id == event.payload["event_id"]
                    if event.lifecycle != Lifecycle.CLOSE:
                        assert intent.framing_observation.panorama.job_id == "job"
                        assert intent.subject_category == "person" and intent.event_type == "person_near_car.front"
                        assert intent.target.world_anchor.x == 1
                        await sink._capture_queue.join()
                        assert await original_confirmed(scene.services, intent)
            opened, updated, closed = [call.args[0] for call in controller.submit_intent.await_args_list]
            assert [opened.lifecycle, updated.lifecycle, closed.lifecycle] == ["open", "update", "close"]
            assert opened.original_capture == updated.original_capture
            assert opened.original_capture.episode_id == closed.event_id
            assert closed.original_capture is None
            assert (closed.close_cause, closed.unobserved_seconds) == ("interior", .5)
        finally:
            await sink.shutdown()
            storage.close()
    asyncio.run(scenario())


@pytest.mark.parametrize("cycle", [None, "bicycle", "motorcycle"])
def test_unthrottled_byte_world_produces_a_complete_decision(cycle):
    from toposync_ext_vision.processing.tasks.tracking import VisionTrackRuntime

    async def blocking(function, *args, concurrency_key=None, **kwargs):
        return function(*args, **kwargs)

    async def scenario():
        scene = Scene()
        tracker = VisionTrackRuntime(next(node for node in graph()["nodes"] if node["id"] == "track")["config"],
                                     PipelineRuntimeDependencies())
        events = []
        for i in range(10):
            additional = [("two_wheeler", cycle, [.22, .46, .34, .69], .9)] if cycle else []
            categories = next(node for node in graph()["nodes"] if node["id"] == "detect")["config"]["categories"]
            frame = capture(100 + i / 4, *(item for item in (vehicle(), person(), *additional) if item[1] in categories))
            frame.payload["vision"]["detections"] = [{"label": item["label"], "label_id": None, "score": item["score"],
                "bbox01": item["bbox01"], "model_id": "fixture", "world_anchor": item["world_anchor"],
                "metadata": {"world_projection": item["metadata"]["world_projection"]}}
                for item in frame.payload["vision"].pop("tracks")]
            packets = await tracker.process_packet(frame, SimpleNamespace(run_blocking=blocking))
            for packet in packets:
                events.extend(await scene.runtime.process_packet(packet, None))
        if cycle:
            assert not events and "possible_rider" in scene.runtime.scene.reasons.values()
            return
        assert events and events[0].payload["event_type"] == "person_near_car.front"
        assert events[0].payload["world_anchor"] == {"x": 1, "z": 2}
    asyncio.run(scenario())


@pytest.mark.parametrize("ground", [True, False])
def test_mapping_and_region_use_the_same_pose_and_one_localization_per_frame(tmp_path, monkeypatch, ground):
    import cv2
    from toposync_ext_cameras.pipelines.postprocess import CameraMappingRuntime
    from toposync_ext_cameras.visual_regions import VisualRegionService

    if not ground:
        monkeypatch.setattr("toposync_ext_cameras.processing.panorama_mapping.map_ray_to_world", lambda *_: None)

    async def scenario():
        coverage = np.ones((360, 720), np.uint8)
        path = tmp_path / "coverage.png"
        assert cv2.imwrite(str(path), coverage)
        binding = {"id": "pano", "revision": 3, "width": 720, "height": 360,
                   "geometry": {"model_digest": "digest", "projection": "equirectangular"}}
        job = {"id": "job", "revision": 2, "camera_id": "one", "source_id": "wide",
               "composition_id": "map", "source_panorama": binding, "solution": {
                   "matrix": [[1, 0, 0], [0, 1, 0], [0, 0, -3]],
                   "inverse_matrix": [[1, 0, 0], [0, 1, 0], [0, 0, -1 / 3]],
                   "support_polygon": [[-30, -30], [30, -30], [30, 30], [-30, 30]],
                   "quality": {"status": "ready"}}}
        services = ServiceRegistry()
        services.register("cameras.panorama.get_active", lambda **kwargs: {"applies": True, "job": job})
        frames = []

        def localize(**kwargs):
            frames.append(kwargs["capture_evidence"]["sequence"])
            return {**located, "status": "localized", "_coverage_mask": coverage}

        services.register("cameras.panorama.localize_frame", localize)
        service = VisualRegionService(None, None)
        service.reference = AsyncMock(return_value=(binding, {"coverage": path}))
        services.register("cameras.visual_region.evaluate_bases", service.evaluate_bases)
        deps = PipelineRuntimeDependencies(services=services)
        nodes = {node["id"]: node["config"] for node in graph()["nodes"]}
        mapper = CameraMappingRuntime(nodes["map"], deps)
        areas = nodes["parking"]["areas"]
        areas[0]["region"]["strokes"] = [{"diameter01": .20, "points01": [[.42, .76]]}]
        activity = ParkingActivityRuntime(nodes["parking"], deps)
        tracker = TrackEventAssembler(VisionTrackConfig.model_validate(nodes["track"]))
        context = SimpleNamespace(emit=AsyncMock())
        for tick in range(5):
            packet = capture(20 + tick / 2, vehicle(), person())
            located = packet.payload.pop("mapping")["visual_localization"]
            cosine = np.sqrt(.5)
            located["rotation_matrix"] = [[1, 0, 0], [0, cosine, cosine], [0, -cosine, cosine]]
            mapped, = await mapper.process_packet(packet, None)
            for event in await tracker.process_packet(mapped, None):
                outputs = await activity.process_packet(event, context)
        decision = context.emit.await_args.args[0].payload["parking_decision"]
        candidate, = decision["candidates"]
        assert candidate["selected"] and candidate["local_support"]["matches"] == 5
        assert np.allclose(candidate["vehicle_base01"], [.20, .66])
        assert len(frames) == len(set(frames)) == 5
        assert len(outputs) == 1
        assert outputs[0].payload["event_type"] == "person_near_car.front"
        if ground:
            assert outputs[0].payload["world_anchor"] == mapped.payload["vision"]["tracks"][0]["world_anchor"]
        else:
            assert outputs[0].payload["mapping"]["status"] == "unmapped"
            assert "world_anchor" not in outputs[0].payload
    asyncio.run(scenario())


@pytest.mark.parametrize("cause", ["vacant", "expired", "ambiguous", "restart", "same_view", "pan"])
def test_recovery_requires_reciprocal_support_and_whole_new_stop(cause):
    async def scenario():
        scene = Scene()
        for t, x in enumerate([.18, .30, .40, .40, .40, .40, .40]):
            result = await scene.feed(t, vehicle(x))
        prior = result[0].payload["parking_activity"]
        epoch = 0 if cause == "same_view" else 1
        if cause == "vacant":
            scene.visible = True
        closed, = await scene.feed(7, person(), epoch=epoch)
        assert closed.lifecycle == Lifecycle.CLOSE
        first = 128 if cause == "expired" else 8
        extras = [vehicle(.402, "duplicate")] if cause == "ambiguous" else []
        for i in range(5):
            events = await scene.feed(first + i, vehicle(.40, "new"), *extras, epoch=epoch,
                                      generation=int(cause == "restart"))
            losses = scene.runtime.scene.lost_occupations
            if i == 0 and cause in {"ambiguous", "expired"}:
                loss, = losses
                assert loss["occupancy_id"] == prior["occupancy_id"]
                assert loss["reason"] == cause
                assert len(loss["matches"]) == (2 if cause == "ambiguous" else 0)
            elif i > 0 or cause in {"same_view", "pan"}:
                assert not losses
            if i < 4 or cause not in {"same_view", "pan"}:
                assert not events
            else:
                activity = events[0].payload["parking_activity"]
                assert activity["occupancy_id"] == prior["occupancy_id"]
                assert activity["observed_seconds"] == 8 and activity["stopped_at"] == 2
    asyncio.run(scenario())


def test_turn_cancels_maneuver_and_people_require_new_observations():
    async def scenario():
        scene = Scene()
        for tick, x in enumerate([.18, .30, .40, .40, .40, .40, .40, .40, .40, .40, .40]):
            assert not await scene.feed(tick, vehicle(x), epoch=int(tick >= 3))
        for tick in range(4):
            assert not await scene.feed(11 + tick / 2, vehicle(.40), person(.5), epoch=1)
        for tick in range(8):
            assert not await scene.feed(13 + tick / 2, vehicle(.40), person(.5), epoch=2)
        opened, = await scene.feed(17, vehicle(.40), person(.5), epoch=2)
        assert opened.payload["event_type"] == "person_near_car.south"
    asyncio.run(scenario())


@pytest.mark.parametrize("other, expected", [
    ([.17, .27, .31, .41], True),
    ([.11, .42, .29, .66], False),
    ([.13, .29, .30, .48], False),
])
def test_hidden_feet_cannot_select_the_opposite_lane(other, expected):
    async def scenario():
        scene = Scene()
        for i in range(5):
            result = await scene.feed(i / 2, vehicle(), ("other", "car", other, .91),
                                      ("person", "person", [.18, .36, .21, .42], .66))
        assert bool(result) is expected
        if expected:
            assert result[0].payload["event_type"] == "person_near_car.front"
    asyncio.run(scenario())


def test_partial_roof_requires_a_strong_detection():
    async def scenario():
        scene = Scene()
        for i in range(5):
            result = await scene.feed(i / 2, vehicle(), ("person", "person", [.18, .36, .21, .42], .60))
        assert result[0].payload["event_type"] == "person_near_car.front"
    asyncio.run(scenario())


def test_configuration_rejects_missing_regions_or_throttled_tracking():
    from toposync_ext_cameras.pipelines.parking_activity import parking_activity_diagnostics

    assert parking_activity_diagnostics({}, {})[0].code == "parking_areas_required"
    context = {"upstream_nodes": [{"operator_id": "vision.track", "normalized_config": {"default_interval_seconds": .25}},
                                  {"operator_id": "camera.camera_mapping", "normalized_config": {"composition_id": "map"}}]}
    assert {item.code for item in parking_activity_diagnostics(config(), context)} == {
        "parking_unthrottled_tracks_required", "parking_region_support_required"}


def test_incomplete_tracking_frame_closes_current_event_without_counting_the_gap():
    async def scenario():
        scene = Scene()
        for i in range(5):
            events = await scene.feed(i / 2, vehicle(), person())
        assert events[0].lifecycle == Lifecycle.OPEN
        first, _ = await scene.tracker.process_packet(capture(2.5, vehicle(), person()), None)
        assert not await scene.runtime.process_packet(first, None)
        closed, = await scene.feed(3, vehicle(), person())
        assert closed.lifecycle == Lifecycle.CLOSE
        assert closed.payload["parking_activity"]["reason"] == "incomplete_frame"
        assert not await scene.feed(3.5, vehicle(), person())
    asyncio.run(scenario())


def test_partial_roof_rejects_a_single_confidence_spike_without_delaying_corroborated_presence():
    async def scenario():
        scene = Scene()
        for i, score in enumerate((.42, .46, .434, .606, .41, .68)):
            events = await scene.feed(i / 2, vehicle(), ("person", "person", [.18, .36, .21, .42], score))
            assert bool(events) == (i == 5)

    asyncio.run(scenario())
