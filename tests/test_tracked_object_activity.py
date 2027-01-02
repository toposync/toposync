"""Sparse object messages through real camera, vision and durable activity operators."""

import asyncio
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from test_activity_pipeline import dependencies
from test_camera_line_crossing import Store
from toposync.runtime.camera_providers import register_camera_provider
from toposync.runtime.config_store import Composition
from toposync.runtime.notifications import NotificationsRuntime
from toposync.runtime.notifications.occurrences import ImageBox, OccurrenceConflict
from toposync.runtime.pipelines import Lifecycle
from toposync.runtime.pipelines.occurrence_sink import RecordOccurrenceRuntime
from toposync_ext_cameras.pipelines.postprocess import CameraMappingRuntime
from toposync_ext_cameras.pipelines.recording_reference import RecordingReferenceRuntime
from toposync_ext_cameras.pipelines.tracked_objects import TrackedObjectsRuntime
from toposync_ext_vision.activity_evidence import ActivityEvidenceRuntime
from toposync_ext_vision.tracked_object_activity import TrackedObjectActivityRuntime


PROVIDER = "com.example.objects"
ORIGIN = {"camera_id": "yard", "source_id": "main", "binding_id": "bound"}
OBJECTIVE = {
    "objective_id": "yard-objects",
    "kind": "object_activity",
    "scope": {"camera_ids": ["yard"]},
}


def observation(identifier="p", label="person", stamp=10, action="new", **changes):
    return {
        "id": identifier,
        "label": label,
        "score": 0.9,
        "type": action,
        "frame_time": stamp,
        "start_time": 8,
        "binding_revision": "first",
        "box": [128, 96, 256, 240],
        "width": 640,
        "height": 480,
        "false_positive": False,
        "zones": ["patio"],
        "stationary": False,
        "snapshot": {"box": [1, 1, 2, 2]},
        "private_payload": "discarded",
        **changes,
    }


def calibration(geometry=None):
    points = [
        ("fit", 0.1, 0.1),
        ("fit", 0.9, 0.1),
        ("fit", 0.9, 0.9),
        ("fit", 0.1, 0.9),
        ("fit", 0.5, 0.1),
        ("fit", 0.5, 0.9),
        ("check", 0.3, 0.3),
        ("check", 0.7, 0.7),
    ]
    view = {
        "id": "fixed",
        "stream_scope": {"physical_view_id": "fixed", "compatible_source_ids": ["main"]},
        "projection_model": {
            "type": "camera_ray_ground_v2",
            "source_geometry": {"width": 640, "height": 480, **(geometry or {})},
            "lens": {"type": "identity_rectilinear_v1"},
            "correspondences": [
                {
                    "id": str(i),
                    "role": role,
                    "image": {"x": x, "y": y},
                    "world": {"x": 10 * x, "z": 10 * y},
                }
                for i, (role, x, y) in enumerate(points)
            ],
        },
        "projection_quality": {"status": "ready"},
    }
    return Store(
        Composition.model_validate(
            {
                "id": "plan",
                "name": "Yard",
                "elements": [
                    {
                        "id": "camera",
                        "type": "com.toposync.cameras.camera",
                        "name": "Camera",
                        "props": {"camera_id": "yard", "calibrated_views": [view]},
                    }
                ],
            }
        )
    )


class Pipeline:
    def __init__(self, path, *, source=None, notice="none", capacity=256, geometry=None):
        self.runtime = NotificationsRuntime(data_dir=path)
        self.store = self.runtime.occurrences
        self.queue = asyncio.Queue()
        self.closed = 0
        self.failures = []
        self.inspected = []
        self.context = SimpleNamespace(
            inspect=lambda state, packet=None, reason=None: self.inspected.append(reason),
            sleep=lambda seconds: asyncio.sleep(0),
        )
        services = dependencies(self.runtime)
        services.config_store = calibration(geometry)
        services.services.register("occurrences.visit_cursor", self.runtime.visit_cursor)
        services.services.register(
            "cameras.catalog.list",
            lambda: {
                "cameras": [
                    {
                        "id": "yard",
                        "enabled": True,
                        "name": "Yard",
                        "sources": [
                            {
                                "id": "main",
                                "enabled": True,
                                "name": "Data",
                                "kind": "data",
                                "view_id": "fixed",
                                **(source or {}),
                            }
                        ],
                    }
                ]
            },
        )

        async def events():
            try:
                while (item := await self.queue.get()) is not None:
                    yield item
            finally:
                self.closed += 1

        async def subscribe(**kwargs):
            assert kwargs == ORIGIN
            if self.failures:
                raise self.failures.pop(0)
            return events()

        async def reference(**kwargs):
            assert kwargs["binding_revision"] in {"first", "second"}
            assert kwargs["time_basis"] == "provider_observation"
            return {
                "provider": PROVIDER,
                "connection_id": "server",
                "resource_id": "camera",
                "timestamp": kwargs["timestamp"],
                "time_basis": kwargs["time_basis"],
            }

        register_camera_provider(
            services.services,
            provider_id=PROVIDER,
            subscribe_objects=subscribe,
            recording_reference=reference,
        )
        self.source = TrackedObjectsRuntime(
            {"provider_id": PROVIDER, **ORIGIN, "classes": ["person", "dog", "cat"]}, services
        )
        self.mapping = CameraMappingRuntime({"composition_id": "plan"}, services)
        self.activity = TrackedObjectActivityRuntime(
            {**OBJECTIVE, "maximum_active_members": capacity}, services
        )
        self.reference = RecordingReferenceRuntime(
            {"provider_id": PROVIDER, "binding_id": "bound"}, services
        )
        self.sink = RecordOccurrenceRuntime(
            {**OBJECTIVE, "title": "Objects", "notice": notice}, services
        )

    async def __aenter__(self):
        await self.source.prepare(None)
        await self.activity.prepare(None)
        await self.sink.prepare(None)
        return self

    async def __aexit__(self, *args):
        await self.source.shutdown()
        await self.sink.shutdown()

    async def send(self, message):
        await self.queue.put(message)
        packet = await self.source.produce(self.context)
        if packet is None:
            return []
        assert not packet.artifacts and "capture_evidence" not in packet.payload
        assert "private_payload" not in packet.payload["external_observation"]
        assert "snapshot" not in packet.payload["external_observation"]
        assert packet.preserve_update
        (mapped,) = await self.mapping.process_packet(packet, None)
        outputs = await self.activity.process_packet(mapped, self.context)
        for output in outputs:
            (referenced,) = await self.reference.process_packet(output, self.context)
            await self.sink.process_packet(referenced, self.context)
        return outputs

    def document(self, packet):
        return self.store.get(
            packet.metadata["recording_occurrence_id"], read_filter=lambda _: True
        )


def test_individual_tracks_use_exact_pixels_and_independent_clocks_without_media(tmp_path):
    async def scenario():
        async with Pipeline(tmp_path) as pipeline:
            (person,) = await pipeline.send(observation(label="Person"))
            (other,) = await pipeline.send(observation("q"))
            (dog,) = await pipeline.send(observation("d", "dog"))
            (cat,) = await pipeline.send(observation("c", "cat", box=[600, 100, 630, 230]))
            assert len({item.stream_id for item in (person, other, dog, cat)}) == 4
            assert not await pipeline.send(observation("x", "bird"))
            assert person.lifecycle == Lifecycle.OPEN
            assert not person.artifacts and person.payload["media"]["ts"] == 10
            assert person.payload["external_observation"]["label"] == "Person"
            assert person.payload["subject"]["category"] == "person"
            assert person.payload["subject"]["bbox01"] == [0.2, 0.2, 0.4, 0.5]
            assert len(person.payload["vision"]["tracks"]) == 1
            assert person.payload["subject"]["type"] == "event"
            (sample,) = pipeline.document(person)["evidence"].values()
            assert sample["image_box"] == {"width": 640, "height": 480, "box": [128, 96, 256, 240]}
            assert sample["position"] == pytest.approx([3, 5])
            assert pipeline.document(person)["access_scope"]["requires_composition_read"]
            assert not pipeline.document(cat)["access_scope"].get("requires_composition_read")
            assert sample["mapping_revision"] and sample["coordinate_reference"] == "plan"
            assert sample["capture_instance"] is None and sample["frame_sequence"] is None
            assert sample["recording_references"][0]["timestamp"] == 10
            assert "position" not in cat.payload["activity_observation"]
            assert "world_anchor" not in cat.payload["subject"]
            with pytest.raises(ValueError, match="capture provenance"):
                await ActivityEvidenceRuntime().process_packet(person, None)
            assert not await pipeline.send(observation())
            assert not await pipeline.send(observation(box=[101, 102, 201, 202]))
            assert "conflicting_object_position" in pipeline.inspected
            (update,) = await pipeline.send(observation(stamp=50, action="update"))
            assert update.stream_id == person.stream_id
            assert not await pipeline.send(observation(stamp=20, action="update"))
            (terminal,) = await pipeline.send(observation(stamp=50, action="end"))
            assert terminal.lifecycle == Lifecycle.CLOSE
            assert pipeline.document(person)["ended_at"] == 50
            assert len(pipeline.document(person)["evidence"]) == 2
            assert all(pipeline.document(item)["status"] == "OPEN" for item in (other, dog, cat))
            # The first sample was outside the calibrated area. The next one enters it.
            await pipeline.send(observation("c", "cat", stamp=51, action="update"))
            assert pipeline.document(cat)["access_scope"]["requires_composition_read"]
            await pipeline.send(observation("c", "cat", stamp=52, action="update", box=None))
            assert pipeline.document(cat)["access_scope"]["requires_composition_read"]
            assert not await pipeline.send(observation(stamp=60))
            assert not await pipeline.send(observation("unseen", action="end"))
            assert not await pipeline.send(observation("invalid", false_positive=True))
            (invalid,) = await pipeline.send(
                observation("d", "dog", stamp=20, action="update", false_positive=True)
            )
            assert invalid.lifecycle == Lifecycle.CLOSE
            assert pipeline.document(invalid)["close_reason"] == "false_positive"
            assert pipeline.document(invalid)["ended_at"] == 10
        assert pipeline.closed == 1

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "box",
    [
        [0, 0, 1],
        [1, 0, 1, 3],
        [1, 2, 3, 1],
        [-1, 0, 2, 2],
        [0, 0, 641, 480],
        [False, 0, 1, 1],
        [0, 0, 1, float("inf")],
        [0, float("nan"), 1, 2],
        ["1", 0, 3, 4],
    ],
)
def test_invalid_pixel_coordinates_are_rejected(box):
    with pytest.raises(ValidationError):
        ImageBox(width=640, height=480, box=box)


def test_invalid_geometry_keeps_observation_and_no_projection_is_reused(tmp_path):
    async def scenario():
        async with Pipeline(tmp_path) as pipeline:
            assert not await pipeline.send(observation(score=float("nan")))
            (person,) = await pipeline.send(observation())
            for i, (fields, reason) in enumerate(
                [
                    ({"box": [1, 3, 0, 5]}, "invalid_box"),
                    ({"box": None, "position_reason": "invalid_box"}, "invalid_box"),
                    ({"box": None}, "missing_box"),
                    ({"width": None, "height": None}, "missing_dimensions"),
                ]
            ):
                (packet,) = await pipeline.send(
                    observation(stamp=11 + i, action="update", **fields)
                )
                sample = packet.payload["activity_observation"]
                assert sample["image_box_reason"] == reason
                assert not set(sample) & {"position", "image_box", "coordinate_reference"}
                assert "bbox01" not in packet.payload["subject"]
            assert len(pipeline.document(person)["evidence"]) == 5

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "source",
    [
        {"has_ptz": True},
        {"view_id": "another"},
        {"view_id": ""},
        {"kind": "video", "width": 1920, "height": 1080},
    ],
)
def test_unsafe_projection_never_enters_trajectory(tmp_path, source):
    async def scenario():
        async with Pipeline(tmp_path, source=source) as pipeline:
            (person,) = await pipeline.send(observation())
            (sample,) = pipeline.document(person)["evidence"].values()
            assert sample["image_box"] and sample["position"] is None
            assert "world_anchor" not in person.payload["subject"]
            assert person.payload["mapping"]["status"] == "unmapped"
            assert "world_anchor" not in person.payload["vision"]["tracks"][0]
            assert "world" not in person.payload

    asyncio.run(scenario())


def test_disconnect_resume_and_initial_partial_update_do_not_invent_arrivals(tmp_path):
    async def scenario():
        async with Pipeline(tmp_path, notice="simulated") as pipeline:
            (partial,) = await pipeline.send(observation(action="update"))
            assert partial.lifecycle == Lifecycle.UPDATE
            assert pipeline.document(partial)["coverage"]["gaps"]
            assert pipeline.document(partial)["continuity_uncertain"]
            (dog,) = await pipeline.send(observation("d", "dog"))
            controls = await pipeline.send({"type": "interrupted", "reason": "queue_overflow"})
            assert {item.stream_id for item in controls} == {dog.stream_id, partial.stream_id}
            assert all(item.lifecycle == Lifecycle.UPDATE for item in controls)
            assert all("position" not in item.payload["activity_observation"] for item in controls)
            assert not await pipeline.send({"type": "interrupted", "reason": "lost"})
            assert not await pipeline.send(observation(action="update"))
            assert not await pipeline.send(None)
            assert pipeline.closed == 1
            (resumed,) = await pipeline.send(observation(action="update", stamp=100))
            assert resumed.stream_id == partial.stream_id
            assert pipeline.document(resumed)["visit_update_sequence"] == 3
            assert pipeline.document(resumed)["observation_state"] == "observing"
            assert pipeline.document(dog)["observation_state"] == "interrupted"
            assert not pipeline.store.deliveries(pipeline.document(partial)["id"])
            assert len(pipeline.store.deliveries(pipeline.document(dog)["id"])) == 1
            assert len(pipeline.document(dog)["evidence"]) == 1
        assert pipeline.closed == 2

    asyncio.run(scenario())


@pytest.mark.parametrize("saturated", [False, True])
def test_runtime_restart_reuses_last_confirmed_evidence_even_after_truncation(tmp_path, saturated):
    async def scenario():
        async with Pipeline(tmp_path) as first:
            if saturated:
                first.store.maximum_evidence = 1
            (person,) = await first.send(observation())
            await first.send(observation(action="update", stamp=15))
            # Simulate recovery following an unclean process termination.
            assert first.store.recover() == 1 and first.store.recover() == 0
            assert first.document(person)["observation_state"] == "interrupted"
            evidence = first.document(person)["evidence"]
        async with Pipeline(tmp_path) as second:
            assert not await second.send(observation(action="update", stamp=15))
            (ended,) = await second.send(observation(action="end", stamp=40, box=None))
            assert ended.stream_id == person.stream_id
            closed = second.document(person)
            assert closed["status"] == "CLOSE" and closed["ended_at"] == 15
            assert closed["visit_update_sequence"] == 3
            assert closed["evidence"] == evidence
        async with Pipeline(tmp_path) as third:
            assert not await third.send(observation(action="new", stamp=80))

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "corruption",
    [
        "DELETE FROM occurrence_visit_cursor",
        "UPDATE occurrence_visit_cursor SET evidence_id='other'",
        "UPDATE occurrence_visit_cursor SET sequence=0",
        "UPDATE occurrence_visit_cursor SET observed_at=1",
    ],
)
def test_uncertain_cursor_wrong_scope_and_tombstones_cannot_restart_a_track(tmp_path, corruption):
    async def scenario():
        async with Pipeline(tmp_path) as first:
            (person,) = await first.send(observation())
            sample = person.payload["activity_observation"]
            query = {
                key: sample[key]
                for key in (
                    "episode_id",
                    "member_id",
                    "participant_id",
                    "category",
                    "clock_domain",
                )
            }
            cursor = await first.runtime.visit_cursor(**OBJECTIVE, **query)
            assert not set(cursor) & {"position", "image_box", "recording_references"}
            with pytest.raises(OccurrenceConflict):
                await first.runtime.visit_cursor(
                    **{**OBJECTIVE, "scope": {"camera_ids": ["other"]}}, **query
                )
        with pytest.raises(OccurrenceConflict):
            await first.runtime.visit_cursor(**OBJECTIVE, **query)
        async with Pipeline(tmp_path) as second:
            second.runtime.store._conn.execute(corruption)
            assert not await second.send(observation(action="update", stamp=15))
            assert "occurrence_visit_cursor_unavailable" in second.inspected
            saved = second.document(person)
            second.store.erase(saved["id"], expected_revision=saved["revision"])
            assert not await second.send(observation(action="update", stamp=30))
            assert "occurrence_unavailable" in second.inspected

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "geometry",
    [
        {"mirror_x": True},
        {"mirror_y": True},
        {"rotation_degrees": 180},
        {"content_rect": {"top_left": {"x": 0.1, "y": 0.1}, "bottom_right": {"x": 0.9, "y": 0.9}}},
        {"width": 1920, "height": 1080},
    ],
)
def test_transformed_calibration_and_aspect_changes_require_explicit_registration(
    tmp_path, geometry
):
    async def scenario():
        async with Pipeline(tmp_path, geometry=geometry) as pipeline:
            (person,) = await pipeline.send(observation())
            assert person.payload["mapping"]["status"] == "unmapped"
            assert "world_anchor" not in person.payload["vision"]["tracks"][0]
            assert "position" not in person.payload["activity_observation"]

    asyncio.run(scenario())


def test_resubscribe_after_binding_failure_and_cancel_pending_read(tmp_path):
    async def scenario():
        async with Pipeline(tmp_path) as pipeline:
            pipeline.failures.extend([ValueError("disabled binding"), OSError("temporary failure")])
            for _ in range(2):
                gap = await pipeline.source.produce(pipeline.context)
                assert gap.payload["external_observation"]["type"] == "interrupted"
            (person,) = await pipeline.send(observation())
            assert person.lifecycle == Lifecycle.OPEN
            read = asyncio.create_task(pipeline.source.produce(pipeline.context))
            await asyncio.sleep(0)
            await pipeline.source.shutdown()
            with pytest.raises(asyncio.CancelledError):
                await read
            assert pipeline.closed == 1

    asyncio.run(scenario())


def test_changed_binding_and_reused_track_number_never_merge_visits(tmp_path):
    async def scenario():
        async with Pipeline(tmp_path) as pipeline:
            (first,) = await pipeline.send(observation())
            interrupted, replacement = await pipeline.send(observation(binding_revision="second"))
            assert interrupted.stream_id == first.stream_id
            assert pipeline.document(first)["observation_state"] == "interrupted"
            assert (
                replacement.lifecycle == Lifecycle.OPEN and replacement.stream_id != first.stream_id
            )
            (newer,) = await pipeline.send(
                observation(binding_revision="second", stamp=200, start_time=199)
            )
            assert newer.stream_id != replacement.stream_id
            assert pipeline.document(replacement)["status"] == "OPEN"

    asyncio.run(scenario())


def test_bounded_consumer_interruption_never_closes_unrelated_object(tmp_path):
    async def scenario():
        async with Pipeline(tmp_path, capacity=1) as pipeline:
            (person,) = await pipeline.send(observation())
            (control,) = await pipeline.send(observation("dog", "dog"))
            assert "object_capacity" in pipeline.inspected
            assert len(pipeline.activity.members) == 1
            assert control.stream_id == person.stream_id
            assert pipeline.document(control)["observation_state"] == "interrupted"
            (end,) = await pipeline.send(observation(stamp=30, action="end", box=None))
            assert pipeline.document(end)["ended_at"] == 10
            (late,) = await pipeline.send(observation("dog", "dog", stamp=35, action="update"))
            assert pipeline.document(late)["continuity_uncertain"]

    asyncio.run(scenario())


def test_restart_then_live_update_continues_sequence_without_renewing_retention(tmp_path):
    async def scenario():
        async with Pipeline(tmp_path) as first:
            (person,) = await first.send(observation())
            await first.send(observation(action="update", stamp=25))
            original = first.document(person)
        async with Pipeline(tmp_path) as second:
            (update,) = await second.send(observation(action="update", stamp=30))
            assert update.stream_id == person.stream_id and update.lifecycle == Lifecycle.UPDATE
            continued = second.document(person)
            assert continued["visit_update_sequence"] == 3
            assert continued["observation_state"] == "observing" and continued["coverage"]["gaps"]
            assert continued["expires_at"] == original["expires_at"]
            assert len(continued["evidence"]) == 3
            second.store.expire(now=continued["expires_at"])
        async with Pipeline(tmp_path) as third:
            assert not await third.send(observation(action="new", stamp=90))

    asyncio.run(scenario())


FIXED_VIDEO = {"kind": "video", "width": 640, "height": 480, "has_ptz": False}


def register_static_plane(pipeline):
    from toposync_ext_cameras.processing.panorama_mapping import estimate_image_plane_mapping

    job = {
        "id": "plane",
        "revision": 7,
        "camera_id": "yard",
        "composition_id": "plan",
        "source_id": "main",
        "source_panorama": {
            "id": "reference",
            "compatible": True,
            "crop": {"u_start": 0, "v_start": 0, "u_width": 1, "v_height": 1},
            "geometry": {
                "projection": "image_plane",
                "reference_frame": "source_image",
                "framing": "fixed",
                "source_size": [640, 480],
            },
        },
        "solution": estimate_image_plane_mapping([
            {"id": str(index), "image_u": u, "image_v": v, "world_x": u * 10, "world_z": v * 10}
            for index, (u, v) in enumerate([(0.1, 0.1), (0.9, 0.1), (0.9, 0.9), (0.1, 0.9)])
        ]),
    }

    def active(*, camera_id, composition_id, source_id, required_view_id):
        if (camera_id, composition_id, source_id, required_view_id) != ("yard", "plan", "main", "fixed"):
            return {"applies": True, "reason": "panorama_source_mismatch"}
        return {"applies": True, "job": job}

    pipeline.mapping._dependencies.services.register("cameras.panorama.get_active", active)
    return job


def test_external_static_plane_preserves_observation_in_history_without_video(tmp_path):
    async def scenario():
        async with Pipeline(tmp_path, source=FIXED_VIDEO) as pipeline:
            register_static_plane(pipeline)
            pipeline.mapping._config.qualify_passage_exposure = True
            for index, x in enumerate((192, 256, 320)):
                stamp = 10.25 + index
                (person,) = await pipeline.send(observation(
                    stamp=stamp, action="update" if index else "new", box=[x - 32, 96, x + 32, 240]
                ))
                assert not person.artifacts and "capture_evidence" not in person.payload
                assert "passage_view" not in person.payload
                assert person.metadata["pose_evidence"] == "fixed_external_observation"
                assert person.payload["mapping"]["pose_evidence"] == "fixed_external_observation"
                assert person.payload["mapping"]["projection_model"] == "panorama_image_ground_v1"
                evidence = pipeline.document(person)["evidence"]
                assert len(evidence) == index + 1
                sample = next(item for item in evidence.values() if item["observed_at"] == stamp)
                assert sample["position"] == pytest.approx([3 + index, 5])
                assert sample["mapping_revision"] == "7" and sample["coordinate_reference"] == "plan"
                assert sample["capture_instance"] is None and sample["frame_sequence"] is None
                assert sample["recording_references"][0]["timestamp"] == stamp

            (outside,) = await pipeline.send(observation(
                stamp=14, action="update", box=[1, 96, 31, 240]
            ))
            assert outside.payload["mapping"]["reason"] == "outside_calibrated_ground"
            assert outside.payload["mapping"]["status"] == "unmapped"
            assert "world_anchor" not in outside.payload
            assert "world_anchor" not in outside.payload["vision"]["tracks"][0]
            assert "position" not in outside.payload["activity_observation"]
            evidence = pipeline.document(outside)["evidence"]
            assert len(evidence) == 4
            assert next(item for item in evidence.values() if item["observed_at"] == 14)["position"] is None

    asyncio.run(scenario())


@pytest.mark.parametrize("source,fields,change", [
    ({"has_ptz": True}, {}, None),
    ({"view_id": "other"}, {}, None),
    ({"view_id": ""}, {}, None),
    ({"width": 1280, "height": 960}, {}, None),
    ({"kind": "data"}, {}, None),
    ({}, {"width": 1280, "height": 960}, None),
    ({}, {"width": None}, None),
    ({}, {"box": None}, None),
    ({}, {"box": [1, 0, 641, 480]}, None),
    ({}, {"frame_crop": {"left": 1}}, None),
    ({}, {"mirror_x": True}, None),
    ({}, {"rotation_degrees": 180}, None),
    ({}, {"content_rect": {"left": 1}}, None),
    ({}, {"ptz_motion_epoch": 2}, None),
    ({}, {"frame_warp": {"angle": 90}}, None),
    ({}, {"view_id": "other"}, None),
    ({}, {"camera_id": "other"}, None),
    ({}, {"source_id": "other"}, None),
    ({}, {"ptz_geometry_safe": False}, None),
    ({}, {"geometry_safe": False}, None),
    ({}, {"pan_tilt_zoom_state": {"move_status": "moving"}}, None),
    ({}, {}, lambda job: job.update(camera_id="other")),
    ({}, {}, lambda job: job.update(source_id="other")),
    ({}, {}, lambda job: job.update(composition_id="other")),
    ({}, {}, lambda job: job.update(revision=0)),
    ({}, {}, lambda job: job["solution"]["quality"].update(status="review")),
    ({}, {}, lambda job: job["solution"].update(type="panorama_ray_ground_v1")),
    ({}, {}, lambda job: job["source_panorama"].update(compatible=False)),
    ({}, {}, lambda job: job["source_panorama"]["geometry"].update(framing="movable")),
    ({}, {}, lambda job: job["source_panorama"]["geometry"].update(source_size=[1280, 960])),
    ({}, {}, lambda job: job["source_panorama"]["crop"].update(u_start=0.1, u_width=0.9)),
])
def test_external_plane_requires_matching_fixed_geometry(tmp_path, source, fields, change):
    async def scenario():
        async with Pipeline(tmp_path, source={**FIXED_VIDEO, **source}) as pipeline:
            job = register_static_plane(pipeline)
            if change:
                change(job)
            (person,) = await pipeline.send(observation(**fields))
            assert person.payload["mapping"]["status"] == "unmapped"
            assert "world_anchor" not in person.payload["vision"]["tracks"][0]
            (sample,) = pipeline.document(person)["evidence"].values()
            assert sample["position"] is None and sample["recording_references"]

    asyncio.run(scenario())


@pytest.mark.parametrize("change", [
    lambda packet: packet.payload["external_observation"].update(frame_time=9),
    lambda packet: packet.payload["external_observation"].pop("binding_revision"),
    lambda packet: packet.payload["media"].update(ts=12),
    lambda packet: packet.payload["vision"]["tracks"][0].update(bbox01=[0.1, 0.1, 0.5, 0.5]),
    lambda packet: packet.payload["vision"]["tracks"][0].update(source_tracking_id="another"),
    lambda packet: packet.payload.update(frame_crop={"left": 1}),
    lambda packet: packet.payload.update(frame_warp={"angle": 90}),
    lambda packet: packet.payload.update(capture_evidence={}),
    lambda packet: packet.payload.update(camera_id="another"),
    lambda packet: packet.metadata.update(ptz_view_requires_qualification=True),
    lambda packet: packet.payload.update(image_geometry={"rotation_degrees": 90}),
    lambda packet: packet.payload.update(resized_from=[1280, 960]),
    lambda packet: packet.payload.update(pan_tilt_zoom_state={"move_status": "moving"}),
    lambda packet: packet.metadata.update(ptz_geometry_safe=False),
    lambda packet: packet.metadata.update(ptz_motion_epoch=1),
])
def test_external_plane_rejects_mixed_evidence(tmp_path, change):
    async def scenario():
        async with Pipeline(tmp_path, source=FIXED_VIDEO) as pipeline:
            register_static_plane(pipeline)
            await pipeline.queue.put(observation())
            packet = await pipeline.source.produce(pipeline.context)
            change(packet)
            (mapped,) = await pipeline.mapping.process_packet(packet, None)
            assert mapped.payload["mapping"]["status"] == "unmapped"
            assert "world_anchor" not in mapped.payload
            assert "world_anchor" not in mapped.payload["vision"]["tracks"][0]

    asyncio.run(scenario())
