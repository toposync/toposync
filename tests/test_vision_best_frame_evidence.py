"""A saved selection and detector confidence are independent notification policies."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import numpy as np
import pytest

from toposync.runtime.pipelines.execution import PipelineRuntimeDependencies
from toposync.runtime.pipelines.operators_sinks import NotifyRuntime, StoreImagesRuntime
from toposync.runtime.pipelines.runtime import Artifact, Lifecycle, Packet
from toposync.runtime.pipelines.storage import PipelineStorageManager
from toposync_ext_vision.processing.tasks.best_frame import BestFrameRuntime
from toposync_ext_vision.processing.tasks.crop_objects import VisionCropObjectsRuntime


async def run_blocking(function, *args, concurrency_key=None, **kwargs):
    return function(*args, **kwargs)


CONTEXT = SimpleNamespace(pipeline_name="passage", node_id="evidence", run_blocking=run_blocking)


def observation(lifecycle, index, *, stored=None, confidence=0.9, size=0.25):
    return Packet.create(
        stream_id="camera:front",
        lifecycle=lifecycle,
        payload={
            "camera_id": "front",
            "source_stream_id": "camera:front",
            "event_id": "one",
            "frame_ts": float(index),
            "capture_evidence": {"capture_instance": "decoder", "generation": 1, "sequence": index},
            "subject": {
                "type": "event",
                "id": "one",
                "category": "person",
                "confidence": confidence,
                "lifecycle_epoch": "epoch",
                "lifecycle_sequence": 1,
                "bbox01": [0.1, 0.1, 0.1 + size, 0.1 + size],
            },
            "stored_images": stored or {},
        },
    )


def entry(path, timestamp, confidence=0.5):
    return {"rel_path": path, "stored_ts_ms": timestamp, "confidence": confidence}


@pytest.mark.parametrize("shutdown", [False, True])
@pytest.mark.parametrize(
    "policy, live, final",
    [
        ({}, "other.png", "confident.png"),
        ({"stored_image_policy": "latest_for_input"}, "selected.png", "selected.png"),
    ],
)
def test_live_and_terminal_image_obey_input_policy(shutdown, policy, live, final):
    async def scenario():
        write = AsyncMock()
        notify = NotifyRuntime(
            {"input_artifact_name": " crop ", "update_interval_seconds": 0, **policy},
            PipelineRuntimeDependencies(notifications_upsert=write),
        )
        await notify.process_packet(
            observation(
                Lifecycle.OPEN,
                1,
                stored={
                    "crop": [entry("confident.png", 1000, 0.99)],
                },
            ),
            CONTEXT,
        )
        await notify.process_packet(
            observation(
                Lifecycle.UPDATE,
                2,
                stored={
                    "crop": [
                        entry("tie.png", 2000),
                        entry("selected.png", 2000, 0.1),
                        entry("late.png", 1500),
                        entry("", 4000),
                    ],
                    "main": [entry("other.png", 3000)],
                },
            ),
            CONTEXT,
        )
        assert write.await_args.kwargs["image_path"] == live
        if shutdown:
            await notify.shutdown()
        else:
            await notify.process_packet(observation(Lifecycle.CLOSE, 3), CONTEXT)
        assert write.await_args.kwargs["image_path"] == final
        assert write.await_args.kwargs["payload"]["status"] == "closed"

    asyncio.run(scenario())


def test_input_policy_never_falls_back_to_unsaved_artifact_other_key_or_previous_occurrence():
    async def scenario():
        write = AsyncMock()
        notify = NotifyRuntime(
            {"stored_image_policy": "latest_for_input"},
            PipelineRuntimeDependencies(notifications_upsert=write),
        )
        await notify.process_packet(
            observation(
                Lifecycle.OPEN,
                1,
                stored={
                    "main": [entry("previous.png", 1000)],
                },
            ),
            CONTEXT,
        )
        await notify.process_packet(observation(Lifecycle.CLOSE, 2), CONTEXT)
        assert write.await_args.kwargs["image_path"] == "previous.png"
        current = observation(Lifecycle.OPEN, 3, stored={"crop": [entry("other.png", 3000)]})
        await notify.process_packet(
            current.with_artifact(Artifact("main", reference="unselected.png")), CONTEXT
        )
        assert write.await_args.kwargs["image_path"] is None
        await notify.shutdown()
        assert write.await_args.kwargs["image_path"] is None

    asyncio.run(scenario())


def test_throttled_selection_survives_failed_close_and_retry():
    async def scenario():
        write = AsyncMock(side_effect=[None, OSError("write failed"), None])
        notify = NotifyRuntime(
            {"stored_image_policy": "latest_for_input", "update_interval_seconds": 60},
            PipelineRuntimeDependencies(notifications_upsert=write),
        )
        await notify.process_packet(observation(Lifecycle.OPEN, 1), CONTEXT)
        await notify.process_packet(
            observation(
                Lifecycle.UPDATE,
                2,
                stored={
                    "main": [entry("selected.png", 2000)],
                },
            ),
            CONTEXT,
        )
        assert write.await_count == 1
        with pytest.raises(OSError, match="write failed"):
            await notify.process_packet(observation(Lifecycle.CLOSE, 3), CONTEXT)
        await notify.shutdown()
        assert write.await_args_list[-1] == write.await_args_list[-2]
        assert write.await_args.kwargs["image_path"] == "selected.png"

    asyncio.run(scenario())


def test_delayed_batch_cannot_evict_newer_input_from_bounded_history():
    async def scenario():
        write = AsyncMock()
        notify = NotifyRuntime(
            {"stored_image_policy": "latest_for_input"},
            PipelineRuntimeDependencies(notifications_upsert=write),
        )
        await notify.process_packet(
            observation(
                Lifecycle.OPEN,
                1,
                stored={
                    "main": [entry("latest.png", 1000)],
                },
            ),
            CONTEXT,
        )
        await notify.process_packet(
            observation(
                Lifecycle.UPDATE,
                2,
                stored={
                    "main": [entry(f"late-{index}.png", index) for index in range(1, 65)],
                },
            ),
            CONTEXT,
        )
        await notify.shutdown()
        assert write.await_args.kwargs["image_path"] == "latest.png"
        assert len(write.await_args.kwargs["payload"]["stored_images"]["main"]) == 64

    asyncio.run(scenario())


@pytest.mark.parametrize("key", ["main", "evidence"])
@pytest.mark.parametrize("failed_save", [False, True])
def test_passage_stores_only_improvements_and_closes_with_lower_confidence_winner(
    tmp_path, key, failed_save
):
    async def scenario():
        write, legacy_write = AsyncMock(), AsyncMock()
        files = tmp_path / "files"
        manager = PipelineStorageManager(data_dir=tmp_path, files_dir=files)
        dependencies = PipelineRuntimeDependencies(
            files_dir=files, pipeline_storage_manager=manager, notifications_upsert=write
        )
        selector = BestFrameRuntime(
            {"strategy": "passage", "weights": {"size": 1}, "minimum_improvement": 0.05}
        )
        crop = VisionCropObjectsRuntime(
            {
                "output_artifact_name": "evidence",
                "missing_policy": "pass_through",
                "fallback_to_detections": False,
            }
        )
        store = StoreImagesRuntime({"format": "png", "input_artifact_name": key}, dependencies)
        notify = NotifyRuntime(
            {"stored_image_policy": "latest_for_input", "input_artifact_name": key}, dependencies
        )
        legacy = NotifyRuntime(
            {"input_artifact_name": key},
            PipelineRuntimeDependencies(notifications_upsert=legacy_write),
        )
        context = SimpleNamespace(
            **vars(CONTEXT), metrics=SimpleNamespace(error_count=0), logger=Mock()
        )

        async def publish(lifecycle, index, size, confidence):
            packet = observation(
                lifecycle,
                index,
                size=size,
                confidence=confidence,
                stored={
                    "main": [entry("inherited.png", 9000)],
                    "other": [entry("other.png", 10000)],
                },
            )
            if lifecycle != Lifecycle.CLOSE:
                frame = np.full((96, 96, 3), 40 * index, dtype=np.uint8)
                packet = packet.with_artifact(
                    Artifact("main", data=frame, reference="inherited.png")
                )
            [selected] = await selector.process_packet(packet, context)
            if key == "evidence":
                [selected] = await crop.process_packet(selected, context)
            [saved] = await store.process_packet(selected, context)
            await notify.process_packet(saved, context)
            await legacy.process_packet(saved, context)
            return selected.payload["best_frame"]

        try:
            decisions = [
                await publish(Lifecycle.OPEN, 1, 0.50, 0.96),
                await publish(Lifecycle.UPDATE, 2, 0.53, 0.91),
                await publish(Lifecycle.UPDATE, 3, 0.80, 0.73),
                await publish(Lifecycle.UPDATE, 4, 0.70, 0.99),
            ]
            assert [item["quality"] for item in decisions] == pytest.approx(
                [0.50, 0.53, 0.80, 0.70]
            )
            assert [item["selected"] for item in decisions] == [True, False, True, False]
            if failed_save:
                with patch.object(manager, "store_blob", side_effect=OSError("disk full")):
                    assert (await publish(Lifecycle.UPDATE, 5, 0.90, 0.98))["selected"]
                assert context.metrics.error_count == 1
            assert not (await publish(Lifecycle.CLOSE, 6, 0.70, 0.99))["selected"]
            final = write.await_args.kwargs
            assert final["payload"]["status"] == "closed"
            saved_images = final["payload"]["stored_images"][key]
            assert [item["confidence"] for item in saved_images] == [0.96, 0.73]
            assert legacy_write.await_args.kwargs["image_path"] == saved_images[0]["rel_path"]
            assert final["image_path"] == saved_images[1]["rel_path"]
            assert (files / final["image_path"]).is_file()
            assert len(list(files.rglob("*.png"))) == 2
        finally:
            await selector.shutdown()
            await notify.shutdown()
            await legacy.shutdown()
            manager.close()

    asyncio.run(scenario())
