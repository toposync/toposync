"""Anonymous linkage across calibrated views, independent of temporal visit decisions."""

import asyncio
import hashlib
from types import SimpleNamespace

import pytest

from toposync.runtime.pipelines import PipelineRuntimeDependencies
from toposync.runtime.pipelines.runtime import Lifecycle
from toposync_ext_vision.association import AssociationConfig, AssociationStore
from toposync_ext_vision.association_runtime import AssociationRuntime, observation_from_packet
from test_vision_association import observation
from test_vision_association_runtime import packet
from test_vision_track_events import _runtime as track_assembler


def config(*, enabled=True, mode="overlap"):
    return AssociationConfig(
        scope="yard",
        visit_continuity=enabled,
        sources=[
            dict(
                camera_id=camera,
                source_id=camera,
                identity_policy="anonymous_continuity",
                coordinate_reference="ground",
                clock_domain="clock",
                clock_uncertainty_seconds=0.01,
                position_error_metres=0.05,
            )
            for camera in ("a", "b")
        ],
        transitions=[
            dict(
                source_camera="a",
                target_camera="b",
                max_seconds=5,
                mode=mode,
                residual_metres=0.7,
            )
        ],
    )


def sample(camera, stamp, track="1", **changes):
    values = dict(
        policy="anonymous_continuity",
        position=(0, 2),
        uncertainty=0.01,
        geometry=f"map-{camera}",
        frame_tracks=[track],
    )
    return observation(camera, track, stamp, 0, **{**values, **changes})


def mapped_packet(camera, stamp, track="1", radius=0.02):
    value = packet(camera, stamp, track)
    value.payload.update(
        frame_tracks=[track],
        track_observation_index=int(stamp) + 1,
        vision={
            "tracks": [
                {
                    "camera_id": camera,
                    "tracklet_id": track,
                    "label": "person",
                    "metadata": {
                        "observation_state": "detection_associated",
                        "world_projection": {
                            "status": "estimated",
                            "extrapolated": False,
                            "support_radius_m": radius,
                        },
                    },
                    "world_anchor": {"x": 0, "z": stamp},
                }
            ]
        },
    )
    return value


def test_visit_configuration_does_not_change_legacy_fingerprint():
    legacy = config(enabled=False)
    old = legacy.model_dump_json(exclude={"visit_continuity"})
    assert legacy.fingerprint() == hashlib.sha256(old.encode()).hexdigest()
    assert config().fingerprint() != legacy.fingerprint()
    with pytest.raises(ValueError):
        AssociationConfig(
            **{
                **config().model_dump(),
                "sources": [
                    dict(camera_id="b", source_id="b", identity_policy="recognize_here"),
                    dict(camera_id="a", source_id="a", identity_policy="anonymous_continuity"),
                ],
            }
        )


@pytest.mark.parametrize("category", ["person", "car"])
def test_stitched_event_keeps_its_entity_and_the_raw_frame_cohort(category):
    async def run():
        settings = config()
        store = AssociationStore(settings)
        assembler = track_assembler()
        entities = {}
        for stamp, segment in enumerate(("first", "replacement")):
            frame = mapped_packet("a", stamp, segment)
            frame.payload.update(frame_ts=stamp, source_stream_id="a")
            tracks = frame.payload["vision"]["tracks"]
            tracks[0].update(
                label=category,
                bbox01=[0.1, 0.1, 0.3, 0.5],
                world_anchor={"x": 0, "z": 0},
            )
            tracks.append(
                {
                    **tracks[0],
                    "tracklet_id": "peer",
                    "bbox01": [0.6, 0.1, 0.9, 0.6],
                    "world_anchor": {"x": 4, "z": 0},
                }
            )
            events = await assembler.process_packet(frame, None)
            batch = [observation_from_packet(event, settings) for event in events]
            records = store.ingest(batch)
            assert {item.track for item in batch} == {segment, "peer"}
            for event, item in zip(events, batch):
                assert set(item.frame_tracks) == {segment, "peer"}
                assert records[item.id]["complete_frame"]
                entity = records[item.id]["entity"]
                assert entities.setdefault(event.payload["subject"]["id"], entity) == entity
        assert len(entities) == len(set(entities.values())) == 2

    asyncio.run(run())


def test_local_event_identity_respects_capture_geometry_and_legacy_track_keys():
    first = mapped_packet("a", 0, "one")
    later = mapped_packet("a", 1, "two")
    for item in first, later:
        item.payload["subject"]["id"] = "same-event"
    legacy = config(enabled=False)
    assert (
        observation_from_packet(first, legacy).local_key
        != observation_from_packet(later, legacy).local_key
    )
    settings = config()
    start = observation_from_packet(first, settings)
    resumed = observation_from_packet(later, settings)
    assert start.local_key == resumed.local_key
    assert start.local_key != resumed.model_copy(update={"generation": 2}).local_key
    assert start.local_key != resumed.model_copy(update={"geometry": "changed"}).local_key
    later.payload["subject"]["id"] = "another-event"
    assert observation_from_packet(later, settings).local_key != resumed.local_key


def test_two_simultaneous_segments_cannot_claim_the_same_local_event():
    settings = config()
    store = AssociationStore(settings)
    store.ingest([observation_from_packet(mapped_packet("a", 0, "first"), settings)])
    batch = []
    for segment in ("first", "other"):
        value = mapped_packet("a", 1, segment)
        value.payload["subject"]["id"] = "first"
        value.payload["frame_tracks"] = ["first", "other"]
        batch.append(observation_from_packet(value, settings))
    assert store.ingest(batch) == {}


def test_replaying_a_persisted_capture_does_not_reassign_its_legacy_key(tmp_path):
    settings = config()
    path = tmp_path / "association.json"
    store = AssociationStore(settings, path)
    item = observation_from_packet(mapped_packet("a", 1), settings)
    legacy = item.model_copy(update={"local_event_id": None})
    original = store.ingest([legacy])[item.id]
    assert "local_event_id" not in original["observation"]
    resumed = AssociationStore(settings, path)
    assert resumed.ingest([item])[item.id] == original
    terminal = resumed.ingest([item.model_copy(update={"closed": True})])[item.id]
    assert terminal["entity"] == original["entity"]
    assert terminal["observation"]["closed"] and "local_event_id" not in terminal["observation"]


@pytest.mark.parametrize("radius,expected", [(0.01, 0.05), (0.16, 0.16)])
def test_support_radius_is_a_lower_bound_on_declared_error(radius, expected):
    result = observation_from_packet(mapped_packet("a", 1, radius=radius), config())
    assert result.position == (0, 1) and result.position_error == expected


@pytest.mark.parametrize(
    "fault",
    [
        "extrapolated",
        "missing_radius",
        "incoherent_position",
        "predicted",
        "unsafe_pose",
        "wrong_camera",
        "stale_anchor",
        "clock",
        "missing_track",
    ],
)
def test_visits_need_current_bounded_individual_geometry(fault):
    value = mapped_packet("a", 1)
    payload = value.payload
    track = payload["vision"]["tracks"][0]
    projection = track["metadata"]["world_projection"]
    if fault == "extrapolated":
        projection["extrapolated"] = True
    elif fault == "missing_radius":
        projection.pop("support_radius_m")
    elif fault == "incoherent_position":
        track["world_anchor"]["x"] = 42
    elif fault == "predicted":
        track["metadata"]["observation_state"] = "predicted"
    elif fault == "unsafe_pose":
        payload["pan_tilt_zoom_state"] = {"move_status": "moving"}
        payload["mapping"]["pose_evidence"] = "numeric_pose"
    elif fault == "wrong_camera":
        track["camera_id"] = "b"
    elif fault == "stale_anchor":
        payload["subject"]["source_anchor"] = {"capture_evidence": {"sequence": 99}}
    elif fault == "clock":
        payload["source"]["clock_domain"] = "other"
    elif fault == "missing_track":
        payload.pop("vision")
    result = observation_from_packet(value, config())
    assert result.position is None and result.position_error is None


def test_closed_camera_track_can_return_through_a_different_camera():
    store = AssociationStore(config())
    first, middle = sample("a", 0), sample("b", 2)
    entity = store.ingest([middle, first])[first.id]["entity"]
    assert store.observations[middle.id]["entity"] == entity
    store.ingest([first.model_copy(update={"closed": True})])
    returning = sample("a", 3, "new")
    result = store.ingest([returning])[returning.id]
    assert result["entity"] == entity and result["reason"] == "overlap"
    assert store.ingest([sample("a", 4)]) == {}  # The closed segment remains terminal.


@pytest.mark.parametrize(
    "fault",
    [
        "legacy",
        "still_active",
        "same_camera_only",
        "blind_direction",
        "clock_overlap",
        "new_epoch",
        "changed_geometry",
        "stale_bridge",
        "missing_rival",
        "stale_frame",
    ],
)
def test_return_requires_an_unambiguous_current_bridge(fault):
    store = AssociationStore(
        config(
            enabled=fault != "legacy",
            mode="transition" if fault == "blind_direction" else "overlap",
        )
    )
    first = sample("a", 0)
    entity = store.ingest([first])[first.id]["entity"]
    if fault != "still_active":
        store.ingest([first.model_copy(update={"closed": True})])
    if fault != "same_camera_only":
        middle = sample("b", 1)
        assert store.ingest([middle])[middle.id]["entity"] == entity
    if fault == "stale_bridge":
        store.ingest([sample("b", 2, position=(8, 2))])
    if fault == "stale_frame":
        store.ingest([sample("b", 2, "other", instance="new", position=(8, 2))])
    changes = {
        "new_epoch": {"instance": "new"},
        "changed_geometry": {"geometry": "v2"},
        "clock_overlap": {"uncertainty": 3},
        "missing_rival": {"frame_tracks": ["2", "3"]},
    }.get(fault, {})
    returning = sample("a", 3, "2", **changes)
    assert store.ingest([returning])[returning.id]["entity"] != entity


@pytest.mark.parametrize("reverse", [False, True])
def test_return_with_competing_tracks_never_depends_on_order(reverse):
    store = AssociationStore(config())
    first = sample("a", 0)
    entity = store.ingest([first])[first.id]["entity"]
    store.ingest([first.model_copy(update={"closed": True}), sample("b", 1)])
    pair = [sample("a", 2, track, frame_tracks=["2", "3"]) for track in ("2", "3")]
    result = store.ingest(pair[::-1] if reverse else pair)
    assert all(item["reason"] == "ambiguous_competitors" for item in result.values())
    assert len({entity, *(item["entity"] for item in result.values())}) == 3


def test_projection_batches_per_entity_after_deduplication_and_includes_close():
    async def run():
        settings = config()
        runtime = AssociationRuntime(settings, PipelineRuntimeDependencies())
        runtime.store = AssociationStore(settings)
        outputs = []

        async def emit(value):
            outputs.append(value.payload["association"])

        async def flush(*values):
            pending = [(item, observation_from_packet(item, settings)) for item in values]
            await runtime._flush(pending, SimpleNamespace(emit=emit, inspect=lambda *a, **kw: None))

        a, b = mapped_packet("a", 1), mapped_packet("b", 1)
        await flush(a, b, a, a.with_lifecycle(Lifecycle.CLOSE), mapped_packet("a", 2, "new"))
        assert len(outputs) == 4
        assert [item["batch_index"] for item in outputs] == [0, 1, 2, 0]
        assert [item["batch_size"] for item in outputs] == [3, 3, 3, 1]
        assert len({item["batch_id"] for item in outputs[:3]}) == 1
        assert outputs[0]["batch_id"] != outputs[3]["batch_id"]
        assert outputs[0]["position"] == [0, 1]
        assert outputs[0]["position_error_metres"] == 0.05
        assert outputs[0]["clock_uncertainty_seconds"] == 0.01
        assert outputs[0]["batch_seconds"] == settings.batch_seconds
        await flush(a, b, a.with_lifecycle(Lifecycle.CLOSE))
        assert len(outputs) == 4

    asyncio.run(run())


def test_incomplete_witness_is_not_proof_for_another_camera():
    store = AssociationStore(config())
    incomplete = sample("a", 0, frame_tracks=["1", "missing"])
    entity = store.ingest([incomplete])[incomplete.id]["entity"]
    next_camera = sample("b", 1)
    assert store.ingest([next_camera])[next_camera.id]["entity"] != entity


def test_visit_batches_check_competitors_within_each_category():
    settings = config()
    store = AssociationStore(settings)
    first = mapped_packet("a", 0, "walker")
    first.payload["frame_tracks"] = ["walker", "bike"]
    first.metadata["category_frame_tracks"] = ["walker"]
    assert observation_from_packet(first, config(enabled=False)).frame_tracks == ["walker", "bike"]
    walker = observation_from_packet(first, settings)
    assert walker.frame_tracks == ["walker"]
    first.metadata["category_frame_tracks"] = None
    assert observation_from_packet(first, settings).frame_tracks is None
    bike = mapped_packet("a", 0, "bike")
    bike.payload["subject"]["category"] = bike.payload["vision"]["tracks"][0]["label"] = "bicycle"
    cyclist = observation_from_packet(bike, settings)
    seen = store.ingest([walker, cyclist])
    returning = observation_from_packet(mapped_packet("b", 0, "visitor"), settings)
    other = observation_from_packet(mapped_packet("b", 0, "other"), settings).model_copy(
        update={"category": "bicycle"},
    )
    linked = store.ingest([other, returning])
    assert linked[returning.id]["entity"] == seen[walker.id]["entity"]
    assert linked[other.id]["entity"] == seen[cyclist.id]["entity"]
    assert linked[returning.id]["entity"] != linked[other.id]["entity"]


def test_late_track_cannot_take_a_bridge_after_newer_capture_of_same_camera():
    store = AssociationStore(config())
    first = sample("a", 0)
    store.ingest([first, sample("b", 1)])
    store.ingest([sample("a", 3, "other", position=(8, 2))])
    # A terminal update of the retained observation still closes its own segment.
    terminal = store.ingest([first.model_copy(update={"closed": True})])
    assert terminal[first.id]["observation"]["closed"] is True
    assert store.ingest([sample("a", 2, "late")]) == {}
