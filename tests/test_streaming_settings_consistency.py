"""Exercise the streaming routes against a shared store and verify each commit from disk."""

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response

from test_streaming_models import _RunningEngineManagerStub
from toposync.runtime.config_store import ConfigStore, ProcessingServer, UserDataPaths
from toposync_ext_streaming.api.models import (
    EXTENSION_ID,
    StreamingEngineSettings,
    StreamingExtensionSettings,
    Transmission,
)
from toposync_ext_streaming.api.routes import create_streaming_router

pytestmark = pytest.mark.anyio
TRANSMISSIONS = "/api/streams/transmissions"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
async def store(tmp_path: Path) -> ConfigStore:
    store = ConfigStore(paths=UserDataPaths(tmp_path, tmp_path / "config.json", tmp_path / "files"))
    await store.upsert_processing_server(
        ProcessingServer(id="edge", name="Edge", kind="http", url="http://edge.invalid")
    )
    return store


@pytest.fixture
async def client(store: ConfigStore) -> AsyncIterator[AsyncClient]:
    app = FastAPI()
    app.state.config_store = store
    app.state.streaming_engine_manager = _RunningEngineManagerStub(data_dir=store.paths.data_dir)
    app.include_router(create_streaming_router())
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://fixture") as client:
        yield client


async def _seed(store: ConfigStore, *items: Transmission) -> None:
    settings = StreamingExtensionSettings(
        engine=StreamingEngineSettings(enabled=True), transmissions=list(items)
    )
    await store.patch_extension_settings(EXTENSION_ID, settings.model_dump(mode="json"))


async def _persisted(store: ConfigStore) -> list[tuple[str, str, str, str]]:
    fresh = ConfigStore(paths=store.paths)
    raw = await fresh.get_extension_settings(EXTENSION_ID)
    return sorted(
        (item["id"], item["host_server_id"], item["path"], item["name"])
        for item in raw["transmissions"]
    )


async def test_read_normalizes_partial_settings_without_writing(
    store: ConfigStore, client: AsyncClient
):
    await store.patch_extension_settings(EXTENSION_ID, {"engine": {"enabled": True}})
    path = store.paths.config_path
    before = path.read_bytes()
    settings = await client.get("/api/streams/settings")
    assert settings.status_code == 200
    assert settings.json()["engine"]["enabled"] is True
    assert settings.json()["transmissions"] == []
    listing = await client.get(TRANSMISSIONS)
    assert listing.status_code == 200 and listing.json() == []
    assert path.read_bytes() == before


@pytest.mark.parametrize("method", ["GET", "POST"])
async def test_invalid_settings_are_never_replaced_by_defaults(
    store: ConfigStore, client: AsyncClient, method: str
):
    await store.patch_extension_settings(EXTENSION_ID, {"transmissions": "invalid"})
    path = store.paths.config_path
    before = path.read_bytes()
    if method == "GET":
        response = await client.get("/api/streams/settings")
    else:
        response = await client.post(TRANSMISSIONS, json={"name": "New", "path": "new"})
    assert path.read_bytes() == before
    assert response.status_code == 503


def _synchronize_host_validation(store: ConfigStore, monkeypatch: pytest.MonkeyPatch) -> None:
    # Both requests have read the same revision when they validate the remote destination.
    barrier = asyncio.Barrier(2)
    list_servers = store.list_processing_servers
    calls = 0

    async def list_together():
        nonlocal calls
        calls += 1
        if calls <= 2:
            await asyncio.wait_for(barrier.wait(), timeout=5)
        return await list_servers()

    monkeypatch.setattr(store, "list_processing_servers", list_together)


async def _create(client: AsyncClient, name: str, path: str, host: str = "edge") -> Response:
    return await client.post(
        TRANSMISSIONS, json={"name": name, "path": path, "host_server_id": host}
    )


@pytest.mark.parametrize("second_operation", ["create", "update"])
async def test_each_confirmed_change_survives_a_concurrent_write(
    store: ConfigStore, client: AsyncClient, monkeypatch: pytest.MonkeyPatch, second_operation: str
):
    existing = Transmission(name="Original", path="original", host_server_id="edge")
    await _seed(store, existing)
    _synchronize_host_validation(store, monkeypatch)
    if second_operation == "update":
        second = client.put(
            f"{TRANSMISSIONS}/{existing.id}",
            json={**existing.model_dump(mode="json"), "name": "Updated"},
        )
    else:
        second = _create(client, "Second", "second")

    first, other = await asyncio.gather(_create(client, "First", "first"), second)
    assert all(response.status_code in {200, 202, 409} for response in (first, other))
    assert first.is_success or other.is_success
    expected = [(existing.id, "edge", "original", "Original")]
    if first.is_success:
        expected.append((first.json()["id"], "edge", "first", "First"))
    if other.is_success:
        if second_operation == "update":
            expected[0] = (existing.id, "edge", "original", "Updated")
        else:
            expected.append((other.json()["id"], "edge", "second", "Second"))
    assert await _persisted(store) == sorted(expected)


async def test_path_conflict_is_scoped_to_the_normalized_host(
    store: ConfigStore, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    await _seed(store)
    _synchronize_host_validation(store, monkeypatch)
    responses = await asyncio.gather(
        _create(client, "One", " Front ", " EDGE "), _create(client, "Two", "front")
    )
    assert sorted(response.status_code for response in responses) in ([200, 409], [202, 409])
    winner = next(response.json() for response in responses if response.is_success)
    duplicate = await _create(client, "Duplicate", "FRONT", "Edge")
    assert duplicate.status_code == 409
    local = await _create(client, "Local", "front", "local")
    assert local.status_code in {200, 202}
    assert await _persisted(store) == sorted(
        [
            (winner["id"], "edge", "front", winner["name"]),
            (local.json()["id"], "local", "front", "Local"),
        ]
    )


async def test_reconciliation_cannot_overwrite_confirmed_creations(
    store: ConfigStore, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    orphan = Transmission(name="Orphan", path="orphan", generated_by="stream_publication")
    await _seed(store, orphan)
    ready = asyncio.Event()
    release = asyncio.Event()

    def pause_first_write(write):
        async def paused(*args, **kwargs):
            if not ready.is_set():
                ready.set()
                await release.wait()
            return await write(*args, **kwargs)

        return paused

    for operation in ("patch_extension_settings", "update_extension_settings"):
        monkeypatch.setattr(store, operation, pause_first_write(getattr(store, operation)))

    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        reconciliation = tasks.create_task(client.post("/api/streams/reconcile"))
        await ready.wait()
        first = await _create(client, "First", "first")
        second = await _create(client, "Second", "second")
        release.set()

    assert first.is_success and second.is_success
    response = reconciliation.result()
    if response.status_code == 409:
        response = await client.post("/api/streams/reconcile")
    assert response.status_code in {200, 202}
    assert await _persisted(store) == sorted(
        [
            (first.json()["id"], "edge", "first", "First"),
            (second.json()["id"], "edge", "second", "Second"),
        ]
    )


async def test_partial_items_keep_identity_across_reads_and_the_first_edit(
    store: ConfigStore, client: AsyncClient
):
    raw = {"transmissions": [{"name": "Office", "outputs": [{"protocol": "hls"}]}]}
    await store.patch_extension_settings(EXTENSION_ID, raw)
    original = (await client.get(TRANSMISSIONS)).json()[0]
    assert original["id"] and original["outputs"][0]["id"]
    assert original["created_at"] is None and original["updated_at"] is None
    assert (await client.get(TRANSMISSIONS)).json() == [original]
    assert await store.get_extension_settings(EXTENSION_ID) == raw
    edited = await client.put(
        f"{TRANSMISSIONS}/{original['id']}", json={**original, "name": "Updated"}
    )
    assert edited.is_success
    assert edited.json()["outputs"] == original["outputs"]
    assert edited.json()["created_at"] == original["created_at"]
