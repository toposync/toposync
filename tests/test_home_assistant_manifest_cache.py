from __future__ import annotations

import asyncio
import sys
import types
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
INTEGRATION_ROOT = REPO_ROOT / "integrations" / "home_assistant" / "custom_components" / "toposync"
sys.path.insert(0, str(REPO_ROOT))

for package_name, package_path in (
    ("integrations", REPO_ROOT / "integrations"),
    ("integrations.home_assistant", REPO_ROOT / "integrations" / "home_assistant"),
    (
        "integrations.home_assistant.custom_components",
        REPO_ROOT / "integrations" / "home_assistant" / "custom_components",
    ),
    ("integrations.home_assistant.custom_components.toposync", INTEGRATION_ROOT),
):
    package = types.ModuleType(package_name)
    package.__path__ = [str(package_path)]  # type: ignore[attr-defined]
    sys.modules.setdefault(package_name, package)

from integrations.home_assistant.custom_components.toposync.manifest import ToposyncManifestCache  # noqa: E402


class _FakeToposyncClient:
    def __init__(self, manifests: list[dict]) -> None:
        self._manifests = list(manifests)
        self.calls = 0

    async def get_cameras_manifest(self) -> dict:
        self.calls += 1
        if self._manifests:
            return self._manifests.pop(0)
        return {"cameras": []}


def test_manifest_cache_refreshes_camera_items_on_demand() -> None:
    client = _FakeToposyncClient(
        [
            {"cameras": [{"id": "front", "rtsp_url": "rtsp://toposync:8566/front"}]},
            {"cameras": []},
        ]
    )
    cache = ToposyncManifestCache(
        client,  # type: ignore[arg-type]
        manifest={"cameras": [{"id": "front", "rtsp_url": "rtsp://toposync:8554/front"}]},
        ttl_seconds=60.0,
    )

    cached = asyncio.run(cache.get_camera("front"))
    assert cached is not None
    assert cached["rtsp_url"] == "rtsp://toposync:8554/front"
    assert client.calls == 0

    refreshed = asyncio.run(cache.get_camera("front", force=True))
    assert refreshed is not None
    assert refreshed["rtsp_url"] == "rtsp://toposync:8566/front"
    assert client.calls == 1

    removed = asyncio.run(cache.get_camera("front", force=True))
    assert removed is None
    assert client.calls == 2


def test_manifest_failure_is_distinct_from_valid_removal_and_never_serves_old_urls():
    from integrations.home_assistant.custom_components.toposync.api import ToposyncApiError

    class Client:
        def __init__(self):
            self.value = None
            self.calls = 0

        async def get_cameras_manifest(self):
            self.calls += 1
            if isinstance(self.value, Exception):
                raise self.value
            return self.value

    async def run():
        camera = {"id": "front", "name": "Front", "rtsp_url": "rtsp://example.invalid/live"}
        client = Client()
        cache = ToposyncManifestCache(client, manifest={"cameras": [camera]})
        for value, reason in [
            (None, "invalid_manifest"),
            ({"cameras": [{"id": "a:b"}, {"id": "a_b"}]}, "invalid_manifest"),
            ({"unrelated": []}, "invalid_manifest"), ({"cameras": [camera, camera]}, "invalid_manifest"),
            ({"cameras": [{"id": ""}]}, "invalid_manifest"), ({"cameras": "broken"}, "invalid_manifest"),
            (ToposyncApiError("private", status=503), "temporary_failure"),
            (ToposyncApiError("private", status=404), "not_supported"),
            (ToposyncApiError("private", status=403), "permission_denied"),
            (ToposyncApiError("private", status=401), "authentication_failed"),
        ]:
            client.value = value
            assert await cache.get_camera("front", force=True) is None
            assert cache.error == reason
            count = client.calls
            assert await cache.get_camera("front") is None
            assert client.calls == count
            client.value = {"cameras": [camera]}
            assert await cache.get_camera("front", force=True) == camera
            assert cache.error is None
        client.value = {"cameras": []}
        assert await cache.get_camera("front", force=True) is None
        assert cache.error is None
        await cache.async_shutdown()

    asyncio.run(run())
