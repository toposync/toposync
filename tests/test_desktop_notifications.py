import asyncio
from types import SimpleNamespace

from desktop.src.toposync_desktop.alerts import sign, verify
from desktop.src.toposync_desktop.notifications import DesktopNotifications, Preferences


def test_signed_actions_are_short_lived_and_single_use(monkeypatch):
    monkeypatch.setattr("time.time_ns", lambda: 123)
    proof = sign(b"key", "bind")
    assert verify(b"key", proof, 300, 0) == (123, "bind")
    assert not verify(b"key", proof, 300, 123)
    assert not verify(b"key", proof.replace("bind", "high"), 300, 0)
    assert not verify(b"other", proof, 300, 0)
    monkeypatch.setattr("time.time_ns", lambda: 301_000_000_000)
    assert not verify(b"key", proof, 300, 0)


def test_desktop_filters_duplicates_and_discards_stale_queue(tmp_path):
    async def exercise():
        channel = DesktopNotifications(tmp_path, "1234:ff")
        sent = []
        channel.send = sent.append
        channel.resolve = lambda identifier, token: identifier.split("-")[0]
        channel.enqueue("high-before-login")
        assert channel.queue.empty()
        channel.session = SimpleNamespace(token_id="session")
        for key in ("silent", "low", "medium", "high", "high"):
            channel.enqueue(key)
        await channel.worker
        assert sent == ["high"]
        channel.enqueue("high-before-change")
        channel.preferences = Preferences(minimum_priority="low")
        channel.enqueue("low-after-change")
        await channel.worker
        assert sent == ["high", "low"]
        for index in range(80):
            channel.enqueue(f"high-{index}")
        assert channel.queue.qsize() == len(channel.recent) == 64
        channel.last_open += 1
        await channel.worker
        channel.preferences = Preferences(enabled=False)
        channel.enqueue("high-disabled")
        assert channel.queue.empty()
        assert sent == ["high", "low"]

    asyncio.run(exercise())


def test_only_new_visible_live_pipeline_notifications_are_forwarded(tmp_path):
    from toposync.runtime.notifications.runtime import NotificationsRuntime

    async def exercise():
        runtime = NotificationsRuntime(data_dir=tmp_path)
        sent = []
        runtime.on_live_notification = sent.append
        data = dict(type="example", title="Event", payload={"priority": "medium"})
        await runtime.upsert(**data)
        await runtime.upsert(type="example", title="Hidden", payload={"priority": "silent"}, live_pipeline=True)
        original = await runtime.upsert(**data, dedupe_key="one", live_pipeline=True)
        await runtime.upsert(**dict(data, payload={"priority": "high"}), dedupe_key="one", live_pipeline=True)
        assert sent == [original["id"]]

    asyncio.run(exercise())
