import asyncio
from dataclasses import replace
from types import SimpleNamespace
import time

import pytest

from toposync.runtime.config_store import Composition, CompositionElement, ConfigStore
from toposync.runtime.pipelines.execution import PipelineRuntimeDependencies
from toposync.runtime.pipelines.runtime import Lifecycle, Packet
from toposync_ext_cameras.line_barriers import resolve_barriers
from toposync_ext_cameras.processing.composition_revision import composition_revision
from toposync_ext_cameras.line_crossing import LineCrossingRuntime, register_line_crossing_operator
from toposync.runtime.pipelines.operator_registry import OperatorRegistry
from toposync_ext_cameras.pipelines.postprocess import CameraMappingRuntime
from toposync_ext_vision.processing.tasks.tracking import VisionTrackRuntime


def composition(*, boundary=None):
    if boundary:
        element = {
            "id": "barrier",
            "type": "com.toposync.structural.boundary",
            "props": {"vertices": [{"x": x, "z": z} for x, z in boundary]},
        }
    else:
        element = {
            "id": "barrier",
            "type": "com.toposync.structural.wall",
            "props": {
                "a": {"x": 0, "z": 0},
                "b": {"x": 10, "z": 0},
                "openings": [
                    {
                        "id": "gate",
                        "name": "Portão",
                        "kind": "door",
                        "passage_kind": "gate",
                        "center_m": 4,
                        "width_m": 2,
                    }
                ],
            },
        }
    return Composition.model_validate(
        {"id": "yard", "name": "Yard", "elements": [{**element, "name": "Muro"}]}
    )


class Store(ConfigStore):
    def __init__(self, model):
        self.snapshot = SimpleNamespace(compositions=[model])

    async def get_config(self):
        return self.snapshot

    get_runtime_snapshot = get_config


class Context:
    def __init__(self):
        self.passages = []

    async def emit(self, packet, *, port):
        assert port == "passages"
        self.passages.append(packet)

    async def run_blocking(self, function, /, *args, **kwargs):
        kwargs.pop("concurrency_key", None)
        return function(*args, **kwargs)


def observation(
    x, z, sequence, *, category="person", actor="track1", radius=0.1, clock="host_observation"
):
    ts = 1_800_000_000 + sequence / 4
    track = {
        "camera_id": "front",
        "source_stream_id": "camera:front:main",
        "tracklet_id": actor,
        "label": category,
        "world_anchor": {"x": x, "z": z},
        "metadata": {
            "observation_state": "detection_associated",
            "world_projection": {
                "status": "estimated",
                "extrapolated": False,
                "support_radius_m": radius,
            },
        },
    }
    return Packet.create(
        stream_id=f"tracking:{actor}",
        payload={
            "subject": {"id": actor, "category": category, "type": "event"},
            "source_stream_id": "camera:front:main",
            "source": {"device_id": "front", "source_id": "main"},
            "camera_id": "front",
            "tracklet_id": actor,
            "track_observation_index": sequence,
            "media": {"ts": ts, "modality": "video", "time_reference": {"kind": clock}},
            "frame_ts": ts,
            "capture_evidence": {
                "capture_instance": "capture",
                "sequence": sequence,
                "generation": 1,
                "published_at": time.time(),
            },
            "vision": {"tracks": [track]},
            "mapping": {
                "status": "mapped",
                "composition_id": "yard",
                "map_revision": "cal1",
                "calibrated_view_id": "view",
            },
        },
    )


async def run(events, geometry=None, **config):
    store = Store(geometry or composition())
    runtime = LineCrossingRuntime(
        {"composition_id": "yard", **config}, SimpleNamespace(config_store=store)
    )
    context = Context()
    output = []
    revision = composition_revision(store.snapshot.compositions[0])
    for event in events:
        if event.payload["mapping"].get("map_revision") == "cal1":
            event = replace(
                event,
                payload={
                    **event.payload,
                    "mapping": {**event.payload["mapping"], "map_revision": revision},
                },
            )
        output.extend(await runtime.process_packet(event, context))
    return output, context.passages


@pytest.mark.parametrize(
    "x,policy,opening",
    [(7, "restricted", None), (4, "permitted", "gate"), (3.12, "ambiguous", None)],
)
def test_all_passages_and_restricted_port_have_stable_lifecycle(x, policy, opening):
    frames = [observation(x, z, i) for i, z in enumerate((-1, -0.15, 0.15, 1), start=1)]
    outputs, events = asyncio.run(run(frames))
    assert outputs == (events if policy == "restricted" else [])
    assert [p.lifecycle for p in events] == [Lifecycle.OPEN, Lifecycle.CLOSE]
    assert events[0].packet_id != events[1].packet_id
    first, last = [p.payload for p in events]
    assert first["line_crossing"] == last["line_crossing"]
    fact = first["line_crossing"]
    assert fact["policy"] == policy and fact["opening_id"] == opening
    assert fact["occurred_at"] == pytest.approx(1_800_000_000 + 0.625, abs=1e-7, rel=0)
    assert fact["evidence"][0]["sequence"] == 2 and fact["evidence"][1]["sequence"] == 3
    assert fact["intersection"] == pytest.approx({"x": x, "z": 0})
    assert first["subject"]["world_anchor"] == fact["intersection"]
    assert first["access_scope"]["requires_composition_read"] is True
    assert first["composition_evidence"]["revision"] == fact["geometry_revision"]
    assert first["subject"]["id"] == last["subject"]["id"] == fact["occurrence_id"]
    _, replayed = asyncio.run(run(frames))
    assert [p.packet_id for p in replayed] == [p.packet_id for p in events]


@pytest.mark.parametrize(
    "path",
    [
        [(7, -1), (7, -0.01), (7, -1)],
        [(7, -1), (7, 0), (7, -1)],
        [(10.3, -1), (10.3, 1)],
        [(9.8, -1), (9.8, 1)],
        [(7, -1), (7, 0), (7.05, 0), (7.05, 1)],
    ],
)
def test_touch_tangency_free_end_and_slide_do_not_count(path):
    _, events = asyncio.run(run([observation(x, z, i + 1) for i, (x, z) in enumerate(path)]))
    assert events == []


def test_categories_and_rearm_are_per_subject_and_source():
    first = observation(7, -1, 1, category="cat")
    second = observation(7, 1, 2, category="cat")
    third = observation(7, -1, 3, category="cat")
    _, ignored = asyncio.run(run([first, second]))
    assert not ignored
    _, events = asyncio.run(run([first, second, second, third], categories=["cat"]))
    assert [
        p.payload["line_crossing"]["direction"] for p in events if p.lifecycle == Lifecycle.OPEN
    ] == ["negative_to_positive", "positive_to_negative"]
    assert len({p.payload["subject"]["id"] for p in events}) == 2


@pytest.mark.parametrize(
    "invalid",
    [
        "missing_detection",
        "fragment",
        "source",
        "capture",
        "clock",
        "map",
        "view",
        "moving",
        "predicted",
        "extrapolated",
        "unknown_radius",
        "unknown_clock",
        "close",
        "scope",
    ],
)
def test_discontinuous_measurements_cannot_bridge_ambiguous_evidence(invalid):
    left, right = observation(7, -1, 1), observation(7, 1, 2)
    p = right.payload
    if invalid == "missing_detection":
        p["track_observation_index"] += 1
    if invalid == "fragment":
        p["tracklet_id"] = p["vision"]["tracks"][0]["tracklet_id"] = "recovered"
    if invalid == "source":
        p["source"]["source_id"] = "other"
    if invalid == "capture":
        p["capture_evidence"]["generation"] += 1
    if invalid == "clock":
        p["media"]["ts"] -= 2
    if invalid == "map":
        p["mapping"]["map_revision"] = "edited"
    if invalid == "view":
        p["mapping"]["calibrated_view_id"] = "moved"
    if invalid == "moving":
        p["mapping"]["move_status"] = "moving"
    if invalid == "predicted":
        p["vision"]["tracks"][0]["metadata"]["observation_state"] = "predicted"
    if invalid == "extrapolated":
        p["vision"]["tracks"][0]["metadata"]["world_projection"]["extrapolated"] = True
    if invalid == "unknown_radius":
        p["vision"]["tracks"][0]["metadata"]["world_projection"].pop("support_radius_m")
    if invalid == "unknown_clock":
        p["media"].pop("time_reference")
    if invalid == "close":
        right = replace(right, lifecycle=Lifecycle.CLOSE)
    if invalid == "scope":
        p["mapping"]["composition_id"] = "other_floor"
    _, events = asyncio.run(run([left, right]))
    assert events == []


def test_unknown_civil_clock_preserves_geometry():
    _, events = asyncio.run(
        run(
            [
                observation(7, -1, 1, clock="video_position"),
                observation(7, 1, 2, clock="video_position"),
            ]
        )
    )
    assert len(events) == 2 and events[0].payload["line_crossing"]["occurred_at"] is None


@pytest.mark.parametrize("path,expected", [([(-1, 1), (1, -1)], 1), ([(-1, -1), (1, 1)], 0)])
def test_corner_has_one_owner_only_when_branches_straddle_motion(path, expected):
    geometry = composition(boundary=[(-3, 0), (0, 0), (0, 3)])
    _, events = asyncio.run(
        run([observation(x, z, i + 1) for i, (x, z) in enumerate(path)], geometry)
    )
    assert len(events) == 2 * expected


def test_remote_snapshot_and_local_reference_authority_remain_distinct():
    async def scenario():
        barriers, _ = resolve_barriers(composition())
        config = {
            "composition_id": "yard",
            "prepared_barriers": [b.model_dump(mode="json") for b in barriers],
        }
        for remote, snapshot, count in ((False, True, 0), (True, False, 0), (True, True, 2)):
            runtime = LineCrossingRuntime(
                config if snapshot else {"composition_id": "yard"},
                SimpleNamespace(processing_emit_projected_event=object() if remote else None),
            )
            ctx = Context()
            await runtime.process_packet(observation(7, -1, 1), ctx)
            await runtime.process_packet(observation(7, 1, 2), ctx)
            assert len(ctx.passages) == count

    asyncio.run(scenario())


def test_real_map_and_tracking_produce_crossing_but_a_single_missed_detection_breaks_it():
    async def scenario(lost):
        calibration = {
            "id": "fixed",
            "stream_scope": {"physical_view_id": "fixed", "compatible_source_ids": ["main"]},
            "projection_model": {
                "type": "camera_ray_ground_v2",
                "source_geometry": {"width": 640, "height": 480},
                "lens": {"type": "identity_rectilinear_v1"},
                "correspondences": [
                    {
                        "id": str(i),
                        "role": role,
                        "image": {"x": u, "y": v},
                        "world": {"x": 10 * u, "z": 10 * v - 5},
                    }
                    for i, (role, u, v) in enumerate(
                        [
                            ("fit", 0.1, 0.1),
                            ("fit", 0.9, 0.1),
                            ("fit", 0.9, 0.9),
                            ("fit", 0.1, 0.9),
                            ("fit", 0.5, 0.1),
                            ("fit", 0.5, 0.9),
                            ("check", 0.3, 0.3),
                            ("check", 0.7, 0.7),
                        ]
                    )
                ],
            },
            "projection_quality": {"status": "ready"},
        }
        model = composition()
        model.elements.append(
            CompositionElement(
                id="front-camera",
                type="com.toposync.cameras.camera",
                props={"camera_id": "front", "calibrated_views": [calibration]},
            )
        )
        mapping = CameraMappingRuntime(
            {"composition_id": "yard"},
            PipelineRuntimeDependencies(config_store=Store(model)),
        )
        tracker = VisionTrackRuntime({"default_interval_seconds": 0}, PipelineRuntimeDependencies())
        runtime = LineCrossingRuntime(
            {"composition_id": "yard"}, SimpleNamespace(config_store=Store(model))
        )
        ctx = Context()
        try:
            for sequence, v in enumerate([0.43, None if lost else 0.47, 0.51, 0.55, 0.59], start=1):
                packet = observation(0, 0, sequence)
                packet.payload.pop("subject")
                packet.payload["source"]["view_id"] = "fixed"
                packet.payload.update(
                    {
                        "frame_width": 640,
                        "frame_height": 480,
                        "vision": {
                            "detections": []
                            if v is None
                            else [
                                {
                                    "label": "person",
                                    "label_id": 1,
                                    "model_id": "fixture",
                                    "score": 0.9,
                                    "bbox01": [0.61, v - 0.2, 0.75, v],
                                }
                            ]
                        },
                    }
                )
                packet = replace(packet, stream_id="camera:front:main")
                mapped = (await mapping.process_packet(packet, ctx))[0]
                for tracked in await tracker.process_packet(mapped, ctx):
                    await runtime.process_packet(tracked, ctx)
            assert len(ctx.passages) == (0 if lost else 2)
        finally:
            await tracker.shutdown()

    asyncio.run(scenario(False))
    asyncio.run(scenario(True))


def test_slow_continuous_crossing_can_spend_multiple_seconds_in_margin():
    measurements = [observation(7, -0.8 + i * 0.05, i + 1) for i in range(33)]
    _, passages = asyncio.run(run(measurements))
    assert len(passages) == 2


def test_media_timeline_beginning_at_zero_preserves_geometry():
    left, right = (
        observation(7, -1, 1, clock="video_position"),
        observation(7, 1, 2, clock="video_position"),
    )
    for packet, timestamp in ((left, 0), (right, 0.25)):
        packet.payload["media"]["ts"] = packet.payload["frame_ts"] = timestamp
    _, passages = asyncio.run(run([left, right]))
    assert passages[0].payload["line_crossing"]["media_ts"] == 0.125
    assert passages[0].payload["line_crossing"]["occurred_at"] is None


def test_diagnostics_read_the_same_json_composition_as_the_pipeline_editor():
    registry = OperatorRegistry()
    register_line_crossing_operator(registry)
    context = {"compositions": [composition().model_dump(mode="json")]}
    assert not registry.collect_diagnostics(
        "camera.line_crossing", {"composition_id": "yard", "element_ids": ["barrier"]}, context
    )
    issues = registry.collect_diagnostics(
        "camera.line_crossing", {"composition_id": "yard", "element_ids": ["removed"]}, context
    )
    assert issues[0].severity == "error"
    issues = registry.collect_diagnostics(
        "camera.line_crossing",
        {"composition_id": "yard", "element_ids": ["barrier", "removed"]},
        context,
    )
    assert issues[0].severity == "warning"


def test_movable_source_needs_current_pose_bound_mapping_even_for_a_manual_graph():
    frames = [observation(7, -1, 1), observation(7, 1, 2)]
    for packet in frames:
        packet.metadata["ptz_view_requires_qualification"] = True
    _, events = asyncio.run(run(frames))
    assert not events
    for packet in frames:
        packet.payload["pan_tilt_zoom_state"] = {"geometry_safe": True, "move_status": "idle"}
        packet.payload["mapping"]["pose_evidence"] = "numeric_pose"
    _, events = asyncio.run(run(frames, element_ids=["barrier"]))
    assert len(events) == 2
    assert events[0].payload["composition_evidence"]["automatic_barriers"] is False


def test_external_wall_edit_before_confirmation_suppresses_manual_out_and_passages(tmp_path):
    import json
    from toposync.runtime.config_store import AppConfig, UserDataPaths

    async def scenario():
        model = composition()
        config = tmp_path / "config.json"
        store = ConfigStore(
            paths=UserDataPaths(data_dir=tmp_path, config_path=config, files_dir=tmp_path / "files")
        )
        await store.save_config(AppConfig(compositions=[model]))
        runtime = LineCrossingRuntime(
            {"composition_id": "yard"}, SimpleNamespace(config_store=store)
        )
        ctx = Context()
        first = observation(7, -1, 1)
        first.payload["mapping"]["map_revision"] = composition_revision(model)
        await runtime.process_packet(first, ctx)
        # No in-process save and no time for the polling window to elapse.
        raw = json.loads(config.read_text())
        raw["compositions"][0]["elements"][0]["props"]["crossing_automatic"] = False
        config.write_text(json.dumps(raw))
        second = observation(7, 1, 2)
        second.payload["mapping"]["map_revision"] = composition_revision(model)
        assert not await runtime.process_packet(second, ctx)
        assert not ctx.passages

    asyncio.run(scenario())


def joined_walls(*, corner=False):
    yard = composition()
    left = yard.elements[0]
    left.props.update(a={"x": -5, "z": 0}, b={"x": 0, "z": 0}, openings=[])
    right = left.model_copy(deep=True, update={"id": "right"})
    right.props.update(a={"x": 0, "z": 0}, b={"x": 0 if corner else 5, "z": 5 if corner else 0})
    yard.elements.append(right)
    return yard


@pytest.mark.parametrize("reversed_walls", [False, True])
def test_joined_walls_match_a_continuous_barrier_and_keep_one_stable_vertex_owner(reversed_walls):
    yard = joined_walls()
    if reversed_walls:
        yard.elements.reverse()
        for wall in yard.elements:
            wall.props["a"], wall.props["b"] = wall.props["b"], wall.props["a"]
    for x in (-0.40, -0.30, -0.25, -0.10, 0, 0.10, 0.25, 0.30, 0.40):
        frames = [observation(x, z, i + 1) for i, z in enumerate((-1, -0.12, 0.12, 1))]
        notices, passages = asyncio.run(run(frames, yard))
        assert notices == passages and [p.lifecycle for p in notices] == [
            Lifecycle.OPEN,
            Lifecycle.CLOSE,
        ]
        assert notices[0].payload["line_crossing"]["barrier_id"] == (
            "barrier" if x <= 0 else "right"
        )


def test_unselected_and_unconnected_arms_cannot_close_a_free_end():
    yard = joined_walls()
    frames = [observation(-0.1, -1, 1), observation(-0.1, 1, 2)]
    assert not asyncio.run(run(frames, yard, element_ids=["barrier"]))[1]
    yard.elements[1].props["crossing_automatic"] = False
    assert not asyncio.run(run(frames, yard))[1]
    assert len(asyncio.run(run(frames, yard, element_ids=["barrier", "right"]))[1]) == 2
    yard.elements[1].props.update(crossing_automatic=True, a={"x": 0.001, "z": 0})
    assert not asyncio.run(run(frames, yard))[1]


def test_joined_corner_rejects_tangency_and_an_ambiguous_branch():
    yard = joined_walls(corner=True)
    crossing = [observation(-1, 1, 1), observation(1, -1, 2)]
    tangent = [observation(-1, -1, 1), observation(1, 1, 2)]
    assert len(asyncio.run(run(crossing, yard))[1]) == 2
    assert not asyncio.run(run(tangent, yard))[1]
    branch = yard.elements[1].model_copy(deep=True, update={"id": "third"})
    branch.props["b"] = {"x": 1, "z": 3}
    yard.elements.append(branch)
    assert not asyncio.run(run(crossing, yard))[1]


@pytest.mark.parametrize("reverse", [False, True])
def test_adjacent_gates_keep_their_drawing_margin_across_a_join(reverse):
    yard = joined_walls()
    right = yard.elements[1]
    if reverse:
        right.props["a"], right.props["b"] = right.props["b"], right.props["a"]
    right.props["openings"] = [
        {
            "id": "gate",
            "kind": "door",
            "center_m": 4 if reverse else 1,
            "width_m": 2,
            "drawing_tolerance_m": 0.5,
        }
    ]
    for x, expected in [
        (-0.65, "restricted"),
        (-0.55, "ambiguous"),
        (-0.1, "ambiguous"),
        (0, "ambiguous"),
        (0.1, "ambiguous"),
        (1, "permitted"),
    ]:
        frames = [observation(x, -1, 1), observation(x, 1, 2)]
        notices, passages = asyncio.run(run(frames, yard))
        assert [p.lifecycle for p in passages] == [Lifecycle.OPEN, Lifecycle.CLOSE]
        assert passages[0].payload["line_crossing"]["policy"] == expected
        assert notices == (passages if expected == "restricted" else [])


def test_gate_margin_near_a_joined_corner_also_protects_the_neighboring_wall():
    yard = joined_walls(corner=True)
    yard.elements[1].props["openings"] = [
        {"id": "gate", "kind": "door", "center_m": 1, "width_m": 2, "drawing_tolerance_m": 0.5}
    ]
    frames = [observation(-0.3, -1, 1), observation(-0.3, 1, 2)]
    notices, passages = asyncio.run(run(frames, yard))
    assert not notices and [p.lifecycle for p in passages] == [Lifecycle.OPEN, Lifecycle.CLOSE]
    assert passages[0].payload["line_crossing"]["policy"] == "ambiguous"
