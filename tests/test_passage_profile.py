import asyncio
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import numpy as np

from toposync.runtime.config_store import Composition
from toposync.runtime.pipelines.runtime import Artifact, Packet
from toposync.runtime.services import ServiceRegistry
from toposync_ext_cameras.passage_exposure import (
    PassageExposureRuntime,
    civil_observation_time,
    qualified_ground_tiles,
)
from toposync_ext_cameras.processing.composition_revision import composition_revision
from toposync_ext_cameras.passage_profile import PassageProfileStore, _local_bucket
from toposync_ext_cameras.unusual_passage import UnusualPassageRuntime

BASE = datetime(2025, 5, 1, tzinfo=timezone.utc).timestamp()
SCOPE = dict(
    composition_id="house",
    camera_id="front",
    source_id="main",
    view_id="fixed",
    barrier_id="wall",
    geometry_revision="r1",
    mapping_revision="calibration",
)


def event(timestamp, identifier="pulse", **updates):
    return {
        **SCOPE,
        "category": "person",
        "policy": "permitted",
        "occurrence_id": identifier,
        "occurred_at": timestamp,
        "location_bin": "opening:gate",
        **updates,
    }


def expose(store, start, seconds, **scope):
    for offset in range(0, seconds, 60):
        begin = start + offset
        end = begin + min(60, seconds - offset)
        store.record_exposure(
            {
                **SCOPE,
                **scope,
                "start_at": begin,
                "end_at": end,
                "categories": ["person"],
                "qualified": True,
                "location_bins": ["*"],
            },
            "UTC",
            56,
            now=end,
        )


def test_rarity_requires_observed_nights_and_uses_preceding_days(tmp_path):
    store = PassageProfileStore(tmp_path)
    for day in range(6):
        date = BASE + day * 86400
        expose(store, date + 12 * 3600, 3600)
        for n in range(18):
            ts = date + 12 * 3600 + 120 + n
            store.decide(event(ts, f"{day}-{n}"), "UTC", 56, now=ts)
    at = BASE + 7 * 86400 + 3 * 3600
    first = store.decide(event(at), "UTC", 56, now=at)
    assert first["mature"] and not first["unusual_time"]
    for day in range(6):
        expose(store, BASE + day * 86400 + 3 * 3600, 3600)
    sober = store.decide(event(at + 1, "night"), "UTC", 56, now=at + 1)
    assert sober["unusual_time"] and sober["unusual_location_at_time"]
    assert not sober["unusual_location"]
    assert sober["support"]["period_hours"] == 6
    assert store.status("front", "house", zone_name="UTC", now=at + 1)["learning_state"] == "ready"
    assert (
        store.status("front", "house", zone_name="Europe/Berlin", now=at + 1)["learning_state"]
        == "learning"
    )
    assert store.decide(event(at), "UTC", 56, now=at + 2) == first
    rare = store.decide(event(at + 2, "side", location_bin="side"), "UTC", 56, now=at + 2)
    assert rare["unusual_location"]
    unknown = store.decide(
        event(at + 3, "ambiguous", location_bin=None, policy="ambiguous"), "UTC", 56, now=at + 3
    )
    assert unknown["unusual_time"] and not unknown["unusual_location"]
    no_clock = store.decide(event(None, "relative", location_bin="side"), "UTC", 56, now=at + 4)
    assert no_clock["unusual_location"] and not no_clock["unusual_time"]
    revised = store.decide(event(at + 5, "edited", geometry_revision="r2"), "UTC", 56, now=at + 5)
    assert not revised["mature"]


def test_time_rarity_requires_exposure_near_the_observed_clock_time_on_distinct_days(tmp_path):
    store = PassageProfileStore(tmp_path)
    for day in range(6):
        date = BASE + day * 86400
        expose(store, date, 3600)
        expose(store, date + 12 * 3600, 3600)
        # Valid crossings, although coverage of the entire barrier was lost at this hour.
        for n in range(18):
            for hour in (5, 12):
                ts = date + hour * 3600 + 900 + n
                store.decide(event(ts, f"{day}-{hour}-{n}"), "UTC", 56, now=ts)
    at = BASE + 7 * 86400 + 5 * 3600 + 900
    incomparable = store.decide(event(at), "UTC", 56, now=at)
    assert incomparable["mature"] and incomparable["support"]["period_hours"] == 6
    assert incomparable["support"]["nearby_days"] == 0
    assert incomparable["reasons"] == []
    rare_section = store.decide(event(at, "section", location_bin="other"), "UTC", 56, now=at)
    assert rare_section["reasons"] == ["unusual_location"]

    # Other positive observations in this time neighborhood refute temporal rarity,
    # even though covering the whole wall was possible only just before the crossings.
    for day in range(4):
        expose(store, BASE + day * 86400 + 4 * 3600 + 45 * 60, 1800)
    ready = store.decide(event(at, "covered"), "UTC", 56, now=at)
    assert not ready["unusual_time"] and not ready["unusual_location_at_time"]
    assert ready["support"]["nearby_days"] == 4 and ready["support"]["nearby_hours"] == 2
    assert (
        ready["support"]["partial_passage_days"] == ready["support"]["partial_location_days"] == 6
    )
    other = store.decide(event(at, "other-section", location_bin="other"), "UTC", 56, now=at)
    assert other["reasons"] == ["unusual_location"]


def test_replaying_a_legacy_temporal_decision_cannot_recreate_unqualified_alert(tmp_path):
    import json
    import sqlite3

    store = PassageProfileStore(tmp_path)
    for day in range(6):
        at = BASE + day * 86400
        expose(store, at, 3600)
        for i in range(16):
            store.decide(event(at + i, f"{day}-{i}"), "UTC", 56, now=at + i)
    at = BASE + 7 * 86400
    candidate = event(at, location_bin="side")
    decision = store.decide(candidate, "UTC", 56, now=at)
    assert decision["unusual_location"]
    for spatial, expected in ((False, []), (True, ["unusual_location"])):
        legacy = {
            **decision,
            "version": 1,
            "unusual_time": True,
            "unusual_location": spatial,
            "reasons": ["unusual_time", *expected],
        }
        with sqlite3.connect(store.path) as db:
            db.execute("UPDATE seen SET decision=? WHERE instant=?", (json.dumps(legacy), at))
        first = store.decide(candidate, "UTC", 56, now=at + 1)
        second = store.decide(candidate, "UTC", 56, now=at + 2)
        assert first == second and first["reasons"] == expected and not first["unusual_time"]
    assert store.describe("front", "house", now=at + 2)["event_count"] == 97


def test_exposure_is_union_and_erase_fences_replay(tmp_path):
    store = PassageProfileStore(tmp_path)
    expose(store, BASE, 60)
    expose(store, BASE + 30, 60)
    expose(store, BASE + 30, 60)
    expose(store, BASE, 90, barrier_id="second")
    at = BASE + 100
    with ThreadPoolExecutor(max_workers=4) as pool:
        decisions = list(pool.map(lambda _: store.decide(event(at), "UTC", 56, now=at), range(8)))
    assert all(item == decisions[0] for item in decisions)
    result = store.describe("front", "house", now=at + 1)
    assert result["event_count"] == 1 and result["observed_hours"] == 0.025
    assert store.status("front", "house", zone_name="UTC", now=at + 1)["observed"]
    assert not store.status("front", "house", zone_name="UTC", now=at + 600)["observed"]
    store.erase("front", "house", now=at + 2)
    assert store.decide(event(at), "UTC", 56, now=at + 3)["state"] == "reset"
    assert store.describe("front", "house", now=at + 4)["event_count"] == 0
    assert store.describe("front", "other", now=at + 4)["event_count"] == 0


def test_repeated_drawn_gate_ambiguity_generates_review_and_expires(tmp_path):
    store = PassageProfileStore(tmp_path)
    for day in range(3):
        for i in range(2):
            ts = BASE + 86400 * day + 100 * i
            store.decide(
                event(
                    ts,
                    f"near-{day}-{i}",
                    policy="ambiguous",
                    location_bin=None,
                    near_opening_id="gate",
                ),
                "UTC",
                7,
                now=ts,
            )
    result = store.describe("front", "house", now=BASE + 3 * 86400)
    assert result["geometry_suggestions"][0].pop("scope_id")
    assert result["geometry_suggestions"] == [
        dict(barrier_id="wall", opening_id="gate", passages=6, days=3)
    ]
    assert store.describe("front", "house", now=BASE + 11 * 86400)["event_count"] == 0


def test_visibility_cache_follows_frame_coverage_and_replacement_geometry():
    from toposync_ext_cameras.line_barriers import Barrier

    def wall(z):
        return Barrier(
            composition_id="house",
            id="wall",
            kind="wall",
            vertices=[{"x": 1, "z": z}, {"x": 4, "z": z}],
        )

    runtime = PassageExposureRuntime({"composition_id": "house"}, SimpleNamespace())
    runtime.barriers = [wall(1)]
    tiles = [[[0, 0], [5, 0], [5, 5], [0, 5]]]
    assert runtime._visible_barriers(tiles) == runtime.barriers
    assert not runtime._visible_barriers([])
    for point in tiles[0]:
        point[1] += 10
    assert not runtime._visible_barriers(tiles)
    runtime.barriers = [wall(11)]
    assert runtime._visible_barriers(tiles) == runtime.barriers


def test_timestamp_provenance_and_daylight_saving():
    at = datetime(2024, 11, 3, 5, 40, tzinfo=timezone.utc).timestamp()
    assert civil_observation_time({"media": {"ts": at}}) is None
    assert (
        civil_observation_time(
            {"media": {"ts": at, "time_reference": {"kind": "host_observation"}}}
        )
        == at
    )
    zone = ZoneInfo("America/New_York")
    assert _local_bucket(at, zone) == _local_bucket(at + 3600, zone)


def test_temporal_notice_uses_observed_civil_time_and_labels_the_local_reference_period():
    from toposync_ext_cameras.unusual_passage import _add_context

    signal = {
        "timezone": "America/Sao_Paulo",
        "period_hours": 6,
        "unusual_time": True,
        "unusual_location": False,
        "unusual_location_at_time": False,
        "reasons": ["unusual_time"],
        "support": {"period_passages": 1, "period_hours": 9, "days": 8, "nearby_days": 7},
    }
    # The receipt date is the next day in UTC. The crossing occurred before local midnight.
    at = datetime(2026, 12, 2, 2, 15, tzinfo=timezone.utc).timestamp()

    def text(instant, decision=signal):
        return _add_context(event(instant), decision)["notice_translations"]

    previous = text(at)
    assert (
        "Passagem às 23h15 (horário local). Entre 18h e meia-noite, houve 1 passagem em 9 horas de observação"
        in previous["pt-BR"]["description"]
    )
    assert (
        "Passage at 23:15 local time. Between 18:00 and midnight, the record shows 1 passage in 9 observed hours"
        in previous["en"]["description"]
    )
    following = text(at + 3600)
    assert "Passagem às 00h15 (horário local). Entre 00h e 06h" in following["pt-BR"]["description"]
    assert "Between 00:00 and 06:00" in following["en"]["description"]
    for invalid in (text(at, {**signal, "timezone": None}), text(None)):
        assert "horário local" not in invalid["pt-BR"]["description"]
        assert "Between " not in invalid["en"]["description"]
    spatial = text(
        at,
        {
            **signal,
            "unusual_time": False,
            "unusual_location": True,
            "reasons": ["unusual_location"],
            "support": {**signal["support"], "location_passages": 1, "located_passages": 50},
        },
    )
    assert "horário local" not in spatial["pt-BR"]["description"]


def test_empty_processed_frames_accumulate_exposure_without_crossing_gaps():
    composition = Composition.model_validate(
        {
            "id": "house",
            "name": "House",
            "elements": [
                {
                    "id": "wall",
                    "name": "Wall",
                    "type": "com.toposync.structural.wall",
                    "props": {"a": {"x": 2, "z": 4}, "b": {"x": 6, "z": 4}},
                }
            ],
        }
    )
    snapshot = SimpleNamespace(compositions=[composition])

    class Store:
        async def get_config(self):
            return snapshot

    runtime = PassageExposureRuntime(
        {"composition_id": "house"}, SimpleNamespace(config_store=Store())
    )
    frame = np.random.default_rng(2).integers(50, 180, (128, 128, 3), dtype=np.uint8)

    def packet(at, seq, active=True):
        item = Packet.create(
            stream_id="cam",
            artifacts={"main": Artifact(name="main", data=frame, mime_type="image/raw")},
            payload={
                "vision": {"task": "detection", "model_id": "model", "detections": []},
                "camera_id": "front",
                "source": {"source_id": "main", "kind": "camera"},
                "media": {"ts": at, "time_reference": {"kind": "host_observation"}},
                "capture_evidence": {
                    "capture_instance": "decoder",
                    "generation": 1,
                    "published_at": time.time(),
                    "sequence": seq,
                },
                "passage_view": {
                    "view_id": "fixed",
                    "composition_id": "house",
                    "mapping_revision": "calibration",
                },
            },
        )
        item.payload["passage_view"]["map_revision"] = composition_revision(composition)
        item.payload["passage_view"]["tiles"] = (
            qualified_ground_tiles(item, lambda uv: [uv[0] * 8, uv[1] * 8]) if active else []
        )
        return item

    async def execute():
        result = []
        for seq in range(18):
            result += await runtime.process_packet(
                packet(BASE + seq, seq + 1, active=(seq != 2)), None
            )
        assert len(result) == 1
        value = result[0].payload["passage_exposure"]
        assert value["start_at"] == BASE + 3 and value["end_at"] == BASE + 11
        assert not await runtime.process_packet(packet(BASE + 300, 300), None)

    asyncio.run(execute())


def test_restricted_pulse_survives_paused_learning_and_history_storage_failure(tmp_path):
    class Store:
        paths = SimpleNamespace(data_dir=tmp_path / "blocked")

        async def get_settings(self):
            return SimpleNamespace(core={"timezone": "UTC"})

    Store.paths.data_dir.write_text("This is a file")
    services = ServiceRegistry()
    validator = "composition_evidence.validate.cameras_line_crossing"
    services.register(validator, lambda evidence: True)
    runtime = UnusualPassageRuntime(
        {"learning_enabled": False}, SimpleNamespace(config_store=Store(), services=services)
    )
    packet = Packet.create(
        stream_id="passage",
        payload={
            "line_crossing": event(None, policy="restricted"),
            "composition_evidence": {
                "validator": validator,
                "composition_id": "house",
                "element_id": "wall",
                "revision": "r1",
                "camera_id": "front",
                "source_id": "main",
                "calibrated_view_id": "fixed",
                "map_revision": "r",
            },
        },
    )
    result = asyncio.run(runtime.process_packet(packet, None))[0].payload["unusual_passage"]
    assert result["should_notify"] and result["state"] == "history_unavailable"
    packet.payload["composition_evidence"]["element_id"] = "another-wall"
    assert asyncio.run(runtime.process_packet(packet, None)) == []
    packet.payload["composition_evidence"]["element_id"] = "wall"
    services.register(validator, lambda evidence: False)
    assert asyncio.run(runtime.process_packet(packet, None)) == []


def test_unobserved_seconds_do_not_train_location_or_time(tmp_path):
    store = PassageProfileStore(tmp_path)
    for day in range(5):
        ts = BASE + day * 86400
        expose(store, ts, 3600)
        for i in range(16):
            outside = ts + 5 * 3600 + i
            store.decide(event(outside, f"{day}-{i}"), "UTC", 56, now=outside)
    at = BASE + 7 * 86400 + 3 * 3600
    assert not store.decide(event(at, location_bin="rare"), "UTC", 56, now=at)["mature"]
    store.erase("front", "house", now=at + 1)
    assert store.decide(event(None), "UTC", 56, now=at + 5)["state"] == "reset"


def test_coverage_can_arrive_after_the_passage(tmp_path):
    store = PassageProfileStore(tmp_path)
    for day in range(5):
        ts = BASE + day * 86400
        for i in range(16):
            at = ts + 15 + i
            store.decide(event(at, f"{day}-{i}"), "UTC", 56, now=at)
        expose(store, ts, 3600)
    now = BASE + 7 * 86400 + 3 * 3600
    assert store.decide(event(now, location_bin="rare"), "UTC", 56, now=now)["unusual_location"]


def test_saved_mapping_qualifies_empty_live_frame_for_exposure(tmp_path):
    from toposync.runtime.config_store import AppConfig, ConfigStore, UserDataPaths
    from toposync.runtime.pipelines.execution import PipelineRuntimeDependencies
    from toposync_ext_cameras.pipelines.postprocess import CameraMappingRuntime

    pairs = [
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
        "projection_quality": {"status": "ready"},
        "projection_model": {
            "type": "camera_ray_ground_v2",
            "source_geometry": {"width": 128, "height": 128},
            "lens": {"type": "identity_rectilinear_v1"},
            "correspondences": [
                {
                    "id": str(i),
                    "role": role,
                    "image": {"x": u, "y": v},
                    "world": {"x": u * 10, "z": v * 10},
                }
                for i, (role, u, v) in enumerate(pairs)
            ],
        },
    }
    composition = {
        "id": "house",
        "name": "House",
        "elements": [
            {
                "id": "camera",
                "type": "com.toposync.cameras.camera",
                "props": {"camera_id": "front", "calibrated_views": [view]},
            },
            {
                "id": "wall",
                "type": "com.toposync.structural.wall",
                "props": {"a": {"x": 3, "z": 5}, "b": {"x": 7, "z": 5}},
            },
        ],
    }

    async def run():
        store = ConfigStore(
            paths=UserDataPaths(
                data_dir=tmp_path,
                config_path=tmp_path / "config.json",
                files_dir=tmp_path / "files",
            )
        )
        await store.save_config(
            AppConfig.model_validate(
                {"active_composition_id": "house", "compositions": [composition]}
            )
        )
        deps = PipelineRuntimeDependencies(config_store=store)
        mapper = CameraMappingRuntime(
            {"composition_id": "house", "camera_id": "front", "qualify_passage_exposure": True},
            deps,
        )
        observer = PassageExposureRuntime({"composition_id": "house"}, deps)
        image = np.random.default_rng(17).integers(40, 220, (128, 128, 3), dtype=np.uint8)
        outputs = []
        for i in range(10):
            packet = Packet.create(
                stream_id="source",
                artifacts={"main": Artifact(name="main", data=image, mime_type="image/raw")},
                payload={
                    "source": {
                        "device_id": "front",
                        "source_id": "main",
                        "view_id": "fixed",
                        "kind": "camera",
                    },
                    "camera_id": "front",
                    "source_stream_id": "source",
                    "frame_width": 128,
                    "frame_height": 128,
                    "media": {
                        "width": 128,
                        "height": 128,
                        "ts": BASE + i,
                        "time_reference": {"kind": "host_observation"},
                    },
                    "capture_evidence": {
                        "capture_instance": "capture",
                        "generation": 1,
                        "sequence": i + 1,
                        "published_at": time.time(),
                    },
                    "vision": {"task": "detection", "model_id": "fixture", "detections": []},
                },
            )
            mapped = (await mapper.process_packet(packet, SimpleNamespace()))[0]
            assert mapped.payload["passage_view"]["tiles"]
            outputs += await observer.process_packet(mapped, None)
        assert len(outputs) == 1 and outputs[0].payload["passage_exposure"]["barrier_id"] == "wall"
        packet.payload["media"].pop("time_reference")
        assert not await observer.process_packet(
            (await mapper.process_packet(packet, SimpleNamespace()))[0], None
        )

    asyncio.run(run())
