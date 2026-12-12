"""Instrumento de latência: persistência real fora do loop, sem inferência biométrica."""

import asyncio
import threading
import time

from scripts.identity.benchmark_pipeline import persist_notification
from toposync.runtime.notifications.store import NotificationStore


def test_notification_storage_does_not_block_event_loop(tmp_path):
    entered = threading.Event()
    release = threading.Event()
    worker_threads = []

    class SlowStore(NotificationStore):
        def upsert(self, **values):
            worker_threads.append(threading.get_ident())
            entered.set()
            if not release.wait(timeout=2):
                raise TimeoutError("The event loop could not release storage")
            return super().upsert(**values)

    async def scenario():
        store = SlowStore(tmp_path / "notifications.sqlite3")
        loop_thread = threading.get_ident()
        task = asyncio.create_task(
            persist_notification(store, {"type": "event", "title": "Benchmark fixture"})
        )
        try:
            assert await asyncio.to_thread(entered.wait, 1)
            released_at = time.perf_counter()
            release.set()
            record, created, started, completed = await asyncio.wait_for(task, 2)
            assert len(worker_threads) == 1
            assert worker_threads[0] != loop_thread
            assert started <= released_at <= completed <= time.perf_counter()
            assert created and store.get(record.id).title == "Benchmark fixture"
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())


def test_two_sources_deliver_distinct_visits_to_shared_subscriber(tmp_path, monkeypatch):
    import hashlib
    from PIL import Image
    from scripts.identity import benchmark_pipeline as benchmark

    photos = []
    for index, species in enumerate(("person", "cat", "dog")):
        path = tmp_path / f"{species}.png"
        Image.new("RGB", (16, 16), (index, 0, 0)).save(path)
        photos.append((species, path.name, hashlib.sha256(path.read_bytes()).hexdigest()))
    monkeypatch.setattr(benchmark, "SOURCES", photos)
    report = asyncio.run(benchmark.trial(
        tmp_path, tmp_path / "results", enabled=False, published=True, sources=2, visits=3, interval=.02
    ))
    assert report["measured_visits"] == report["warmup_visits_excluded"] == 6
    assert report["measured_packets"] == 18
    assert report["pet_model_id"] is None
    for source, first in enumerate(report["first_notifications"]):
        assert (first["source_index"], first["visit"], first["phase"]) == (source, source, "open")
        assert first["runtime_start_to_notification_ms"] >= first["source_to_notification_ms"] > 0
    assert len(report["first_notifications"]) == 2
    for source in range(2):
        rows = [row for row in report["per_packet_timings"] if row["source_index"] == source]
        assert len(rows) == 9
        rates = report["actual_rates_per_source"][source]
        for field, rate in (("emitted_s", "emitted_hz"), ("delivered_s", "delivered_hz")):
            times = [row[field] for row in rows]
            assert rates[rate] == (len(rows) - 1) / (max(times) - min(times))
        assert {row["species"] for row in rows} == {"person", "cat", "dog"}
        assert [row["phase"] for row in rows] == ["open", "update", "close"] * 3

    assert report["node_processing_p95_ms_including_warmup"]["source"] is not None

    # Coalescing all visits into one record must fail even when every callback arrives.
    import json
    import pytest

    persist = NotificationStore.upsert

    def coalesce(store, **values):
        return persist(store, **{**values, "dedupe_key": "one-key", "payload": {}})

    monkeypatch.setattr(NotificationStore, "upsert", coalesce)
    output = tmp_path / "coalesced"
    with pytest.raises(AssertionError):
        asyncio.run(benchmark.trial(tmp_path, output, enabled=False, sources=2, visits=3, interval=.02))
    failure = json.loads((output / "failure.json").read_text())
    assert failure["warmup_complete"] and failure["source_packets_emitted"] == 36
    assert failure["notification_callbacks"] == 36 and failure["notification_incomplete_visits"] == {}
    assert failure["notifications_created"] == failure["distinct_notifications"] == 1
    assert failure["recognition_incomplete_visits"] is None

    async def fail_start(runtime):
        raise RuntimeError("startup interrupted")

    monkeypatch.setattr(benchmark.PipelineRuntime, "start", fail_start)
    early = tmp_path / "early"
    with pytest.raises(RuntimeError, match="startup interrupted"):
        asyncio.run(benchmark.trial(tmp_path, early, enabled=False, sources=2, visits=3, interval=.02))
    failure = json.loads((early / "failure.json").read_text())
    assert failure["error_type"] == "RuntimeError"
    assert failure["first_notifications"] == [] and failure["notification_callbacks"] == 0


def test_seeded_gallery_measures_authorized_names_and_keeps_backup_intact(tmp_path, monkeypatch):
    import hashlib
    import json
    import pytest
    from PIL import Image
    from scripts.identity import benchmark_pipeline as benchmark
    from test_identity_store import enroll, evidence, policy
    from toposync_ext_vision.identity import pipelines
    from toposync_ext_vision.identity.store import IdentityStore

    photos = []
    fixture = tmp_path / "fixture"
    fixture.mkdir()
    source = IdentityStore(tmp_path / "seeds", scope="offline-load-fixture")
    expected = {}
    try:
        for species in ("person", "cat", "dog"):
            photo = tmp_path / f"{species}.png"
            Image.new("RGB", (16, 16)).save(photo)
            photos.append((species, photo.name, hashlib.sha256(photo.read_bytes()).hexdigest()))
            expected[species], _, _ = enroll(source, event=species, species=species, name=species)
            source.close_occurrence(species)
        source.backup_to(fixture / "backup")
    finally:
        source.close()
    backup = fixture / "backup/gallery.sqlite3"
    digest = hashlib.sha256(backup.read_bytes()).hexdigest()
    manifest = {"expected_identities": expected, "policies": [policy(s).model_dump() for s in expected]}
    (fixture / "fixture.json").write_text(json.dumps(manifest))

    used_models = set()

    async def extract(self, packet, context):
        used_models.add(self.config.pet_model_id)
        if packet.lifecycle == benchmark.Lifecycle.CLOSE:
            return [packet]
        sample = evidence(pipelines.occurrence_key(packet), species=packet.payload["subject"]["category"],
                          capture=packet.packet_id, observed_at=benchmark.resolve_media_ts(packet))
        sample = sample.model_copy(update={"camera_id": packet.payload["camera_id"],
                                           "source_id": packet.payload["source_stream_id"]})
        return [packet.with_artifact(benchmark.Artifact(name=pipelines.PRIVATE_EVIDENCE_ARTIFACT,
            data=json.dumps({"evidence": sample.model_dump()}).encode(), private=True))]

    monkeypatch.setattr(benchmark, "SOURCES", photos)
    monkeypatch.setattr(pipelines.IdentityEvidenceRuntime, "process_packet", extract)
    result = asyncio.run(benchmark.trial(tmp_path, tmp_path / "result", enabled=True, parallel=True,
        sources=2, visits=3, interval=.05, gallery_fixture=fixture, pet_model_id="open_noodle_pet_base_experiment"))
    assert used_models == {result["pet_model_id"]} == {"open_noodle_pet_base_experiment"}
    assert result["reference_identities_at_start"] == result["references_at_start"] == 3
    assert result["usable_inference_observations_by_species"] == {"person": 8, "cat": 8, "dog": 8}
    lookup = result["private_name_lookup"]
    assert lookup["recognized_packet_outcomes"] == {"correct_name": 18}
    packets = result["per_packet_timings"]
    assert lookup["packets_with_correct_name"] == len(packets) == 18
    assert lookup["source_to_correct_name_p95_ms"] >= result["source_to_resolver_p95_ms"]
    for packet in packets:
        assert packet["private_name_outcome"] == "correct_name"
        assert packet["source_to_correct_name_ms"] > 0
        assert packet["correct_name_wait_after_notification_ms"] == max(
            0, packet["source_to_correct_name_ms"] - packet["milliseconds"]
        )
    assert lookup["visits_with_correct_name"] == lookup["visits_with_correct_name_at_close"] == 6
    assert lookup["visits_with_wrong_name"] == 0 and lookup["visit_open_to_first_correct_name_p95_ms"] > 0
    with monkeypatch.context() as missing:
        missing.setattr(IdentityStore, "inspection_identity", lambda *args, **kwargs: None)
        withheld = asyncio.run(benchmark.trial(
            tmp_path, tmp_path / "withheld", enabled=True, parallel=True,
            visits=3, interval=.05, gallery_fixture=fixture,
        ))
    unavailable = withheld["private_name_lookup"]
    assert unavailable["recognized_packet_outcomes"] == {"name_unavailable": 9}
    assert unavailable["packets_with_correct_name"] == 0
    assert unavailable["source_to_correct_name_p95_ms"] is None
    assert unavailable["correct_name_wait_after_notification_p95_ms"] is None
    for packet in withheld["per_packet_timings"]:
        assert packet["private_name_outcome"] == "name_unavailable"
        assert packet["source_to_correct_name_ms"] is None
        assert packet["correct_name_wait_after_notification_ms"] is None

    legacy = {**manifest, "policies": [p.copy() for p in manifest["policies"]]}
    next(p for p in legacy["policies"] if p["species"] == "cat").pop("calibrated_without_illumination_metadata")
    (fixture / "fixture.json").write_text(json.dumps(legacy))
    invalid_output = tmp_path / "unqualified"
    with pytest.raises(ValueError, match="calibrated without illumination metadata for cat"):
        asyncio.run(benchmark.trial(tmp_path, invalid_output, enabled=True, parallel=True,
            visits=3, interval=.05, gallery_fixture=fixture))
    assert not (invalid_output / "gallery").exists()

    mismatched = {**manifest, "policies": [p.copy() for p in manifest["policies"]]}
    next(p for p in mismatched["policies"] if p["species"] == "dog")["embedding_space"] = "different-model"
    (fixture / "fixture.json").write_text(json.dumps(mismatched))
    with pytest.raises(ValueError, match="observed embedding space of dog"):
        asyncio.run(benchmark.trial(tmp_path, tmp_path / "mismatched", enabled=True, parallel=True,
            visits=3, interval=.05, gallery_fixture=fixture))

    expected["dog"] = expected["cat"]
    (fixture / "fixture.json").write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="confirmed reference identity"):
        asyncio.run(benchmark.trial(tmp_path, tmp_path / "invalid", enabled=False, visits=3, interval=.05, gallery_fixture=fixture))
    assert hashlib.sha256(backup.read_bytes()).hexdigest() == digest
