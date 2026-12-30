import asyncio

import pytest

from toposync.runtime.pipelines.runtime import (
    Artifact,
    ArtifactMemoryCounter,
    BoundedChannel,
    DropPolicy,
    KeyedBoundedChannel,
    Lifecycle,
    Packet,
    QueueOperationStatus,
)


def _channel(keyed, *, size=1, **options):
    if keyed:
        return KeyedBoundedChannel(
            name="events",
            maxsize=size,
            drop_policy=DropPolicy.KEYED_LATEST_ONLY,
            key_fn=lambda packet: packet.stream_id,
            **options,
        )
    return BoundedChannel(
        name="events", maxsize=size, drop_policy=DropPolicy.LATEST_ONLY, **options
    )


def _selected(stream="a"):
    return Packet.create(stream_id=stream, preserve_update=True).with_artifact(
        Artifact("main", b"image")
    )


@pytest.mark.parametrize("keyed", [False, True])
def test_preserved_update_waits_behind_open_and_survives_newer_update_and_close(keyed):
    async def scenario():
        counter = ArtifactMemoryCounter(limit_bytes=5)
        channel = _channel(keyed, pipeline_artifact_counter=counter)
        first = Packet.create(stream_id="a", lifecycle=Lifecycle.OPEN).with_artifact(
            Artifact("main", b"first")
        )
        chosen = _selected()
        close = Packet.create(stream_id="a", lifecycle=Lifecycle.CLOSE)
        assert (await channel.put(first)).accepted
        pending = asyncio.create_task(channel.put(chosen, timeout_s=1))
        await asyncio.sleep(0)
        assert not pending.done()
        assert (await channel.get(timeout_s=0)).item is first
        assert (await pending).accepted

        assert (
            await channel.put(Packet.create(stream_id="a"))
        ).status == QueueOperationStatus.DROPPED
        closing = asyncio.create_task(channel.put(close))
        await asyncio.sleep(0)
        assert not closing.done()
        assert (await channel.get(timeout_s=0)).item is chosen
        assert (await asyncio.wait_for(closing, 1)).accepted
        assert (await channel.get(timeout_s=0)).item is close
        assert counter.current_bytes == 0 and counter.max_bytes_seen == 5
        assert channel.metrics_snapshot().artifact_bytes_delivered == 10

    asyncio.run(scenario())


def test_keyed_channel_evicts_only_ordinary_updates_across_streams():
    async def scenario():
        channel = _channel(True, size=2)
        chosen = _selected("a")
        assert (await channel.put(chosen)).accepted
        assert (await channel.put(Packet.create(stream_id="b"))).accepted
        last = Packet.create(stream_id="a")
        assert (await channel.put(last)).accepted
        assert (await channel.get(timeout_s=0)).item is chosen
        assert (await channel.get(timeout_s=0)).item is last
        assert channel.depth == 0

    asyncio.run(scenario())


@pytest.mark.parametrize("keyed", [False, True])
@pytest.mark.parametrize("abort", ["timeout", "cancel", "revoke"])
def test_preserved_update_obeys_send_deadline_and_cancellation(keyed, abort):
    async def scenario():
        channel = _channel(keyed)
        assert (await channel.put(_selected())).accepted
        cancel = asyncio.Event()
        pending = asyncio.create_task(
            channel.put(
                _selected(),
                timeout_s=0.01 if abort == "timeout" else 5,
                cancel_event=cancel,
            )
        )
        await asyncio.sleep(0)
        assert not pending.done()
        if abort == "cancel":
            cancel.set()
        elif abort == "revoke":
            assert channel.revoke() == 1
        expected = (
            QueueOperationStatus.TIMEOUT if abort == "timeout" else QueueOperationStatus.CANCELED
        )
        assert (await asyncio.wait_for(pending, 1)).status == expected
        assert channel.depth == (0 if abort == "revoke" else 1)

    asyncio.run(scenario())


@pytest.mark.parametrize("keyed", [False, True])
def test_preserved_update_is_not_exempt_from_artifact_budget_or_invalidation(keyed):
    async def scenario():
        counter = ArtifactMemoryCounter(limit_bytes=5)
        channel = _channel(keyed, size=2, global_artifact_counter=counter)
        chosen = _selected()
        assert (await channel.put(chosen)).accepted
        assert (
            await channel.put(_selected("b"), timeout_s=0)
        ).status == QueueOperationStatus.DROPPED
        assert counter.max_bytes_seen == 5
        assert channel.discard(lambda packet: packet is chosen) == 1
        assert counter.current_bytes == 0

    asyncio.run(scenario())
