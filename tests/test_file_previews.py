"""Thumbnail contracts with synthetic pixels and the real file authorization path."""

from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import os
import threading
import zlib

from PIL import Image, features
import pytest

from test_notification_authorization import restricted_history  # noqa: F401
from test_pipelines_api import _create_client
from toposync.runtime import file_previews


@pytest.fixture
def client(tmp_path, monkeypatch):
    with _create_client(tmp_path, monkeypatch) as instance:
        yield instance


def store(client, name, *, color="orange", size=(960, 540), **options):
    path = client.app.state.config_store.paths.files_dir / name
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path, **options)
    return path


@pytest.mark.parametrize("name", ["pipelines/test/frame.jpg", "another/image.PNG", "image.webp"])
def test_thumbnail_uses_original_authorization_and_never_changes_the_file(client, name):
    if name.endswith(".webp") and not features.check("webp"):
        pytest.skip("This Pillow build lacks WebP support")
    media_format = "WEBP" if features.check("webp") else "JPEG"
    path = store(client, name)
    url = "/files/" + name
    original = path.read_bytes()
    response = client.get(url + "?preview=1")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["content-type"] == f"image/{media_format.lower()}"
    assert response.headers["x-content-type-options"] == "nosniff"
    with Image.open(BytesIO(response.content)) as thumb:
        assert thumb.size == (384, 216)
        assert thumb.format == media_format
    for suffix in ("", "?preview=0"):
        assert client.get(url + suffix).content == original
    assert path.read_bytes() == original
    assert list(path.parent.iterdir()) == [path]


def test_orientation_no_upscaling_and_jpeg_fallback(client, monkeypatch):
    exif = Image.Exif()
    exif[274] = 6
    exif[270] = "private metadata"
    store(client, "portrait.jpeg", size=(70, 35), exif=exif)
    monkeypatch.setattr(features, "check", lambda feature: False)
    response = client.get("/files/portrait.jpeg?preview=1")
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/jpeg"
    with Image.open(BytesIO(response.content)) as thumb:
        assert thumb.format == "JPEG"
        assert thumb.size == (35, 70)
        assert not thumb.getexif()


def test_rejects_unknown_formats_animated_inputs_oversize_and_private_media(client):
    path = store(client, "photo.jpg")
    root = path.parent
    (root / "text.txt").write_text("some data")
    (root / "corrupt.jpg").write_bytes(b"invalid jpeg")
    (root / "disguised.jpg").write_bytes(b"GIF89a")
    Image.new("RGB", (20, 20), "blue").save(
        root / "animation.png",
        save_all=True,
        append_images=[Image.new("RGB", (20, 20), "red")],
    )
    for name in ("text.txt", "corrupt.jpg", "disguised.jpg", "animation.png"):
        assert client.get(f"/files/{name}?preview=1").status_code == 415
    assert client.get("/files/text.txt").content == b"some data"
    assert client.get("/files/unknown.jpg?preview=1").status_code == 404
    store(client, "pipelines/activity-media/secret.png")
    assert client.get("/files/pipelines/activity-media/secret.png?preview=1").status_code == 404
    # The oversized header must fail before any large raster allocation.
    huge = store(client, "huge.png", size=(1, 1))
    data = bytearray(huge.read_bytes())
    data[16:24] = (4600).to_bytes(4, "big") + (4000).to_bytes(4, "big")
    data[29:33] = zlib.crc32(data[12:29]).to_bytes(4, "big")
    huge.write_bytes(data)
    assert client.get("/files/huge.png?preview=1").status_code == 413
    with path.open("wb") as stream:
        stream.truncate(file_previews.MAX_SOURCE_BYTES + 1)
    assert client.get("/files/photo.jpg?preview=1").status_code == 413


def test_cache_revision_tracks_replacements_and_deletion(client):
    path = store(client, "frame.png", color="red", size=(8, 8))
    url = "/files/frame.png?preview=1"
    first = client.get(url)
    assert first.status_code == 200
    before = path.stat()
    replacement = store(client, "new.png", color="blue", size=(8, 8))
    os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
    replacement.replace(path)
    second = client.get(url)
    assert second.status_code == 200 and first.content != second.content
    path.unlink()
    assert client.get(url).status_code == 404


def test_replacement_during_generation_discards_old_pixels(client, monkeypatch):
    original = store(client, "a.png")
    new = store(client, "b.png", color="blue")
    encode = file_previews._encode

    def replace(*args):
        data = encode(*args)
        new.replace(original)
        return data

    monkeypatch.setattr(file_previews, "_encode", replace)
    assert client.get("/files/a.png?preview=1").status_code == 404
    monkeypatch.setattr(file_previews, "_encode", encode)
    assert client.get("/files/a.png?preview=1").status_code == 200


@pytest.mark.parametrize("revoke_during_generation", [False, True])
def test_revocation_prevents_cached_and_in_flight_delivery(
    restricted_history,  # noqa: F811
    monkeypatch,
    revoke_during_generation,
):
    client, _, user = restricted_history
    store(client, "evidence/allowed.jpg")
    encode = file_previews._encode
    calls = []

    def revoke():
        client.app.state.auth.store.upsert_grant(
            user_id=user,
            action="core:camera:read",
            resource_type="core:camera",
            include=["front"],
            exclude=["front"],
        )

    def count(*args):
        calls.append(1)
        data = encode(*args)
        if revoke_during_generation:
            revoke()
        return data

    monkeypatch.setattr(file_previews, "_encode", count)
    denied = client.get("/files/evidence/private.jpg?preview=1")
    assert denied.status_code == 404
    assert denied.headers["cache-control"] == "private, no-store"
    assert calls == []
    url = "/files/evidence/allowed.jpg?preview=1"
    if not revoke_during_generation:
        assert client.get(url).status_code == 200
        assert client.get(url).status_code == 200
        revoke()
    assert client.get(url).status_code == 404
    assert client.get(url).status_code == 404
    assert calls == [1]


def test_parallel_reads_encode_once_per_file_off_the_event_loop(client, monkeypatch):
    store(client, "one.png")
    store(client, "two.png")
    encode = file_previews._encode
    started = threading.Event()
    release = threading.Event()
    calls = []
    active = 0

    def wait(*args):
        nonlocal active
        active += 1
        calls.append(active)
        started.set()
        assert release.wait(5)
        result = encode(*args)
        active -= 1
        return result

    monkeypatch.setattr(file_previews, "_encode", wait)
    with ThreadPoolExecutor(max_workers=8) as executor:
        pending = [
            executor.submit(client.get, f"/files/{name}.png?preview=1")
            for name in ["one", "two"] * 4
        ]
        assert started.wait(2)
        # The normal file route is still available while the only encoder is busy.
        assert client.get("/files/one.png").status_code == 200
        release.set()
        assert all(future.result().status_code == 200 for future in pending)
    assert calls == [1, 1]


def test_cache_evicts_by_actual_bytes_and_recent_usage(tmp_path, monkeypatch):
    cache = file_previews.FilePreviews()
    monkeypatch.setattr(file_previews, "MAX_CACHE_BYTES", 20)
    monkeypatch.setattr(file_previews, "_encode", lambda content, _: (content, "image/webp"))
    paths = [tmp_path / f"{index}.jpg" for index in range(4)]
    for path, size in zip(paths, [10, 9, 10, 21]):
        path.write_bytes(bytes(size))
    for index in [0, 1, 0, 2, 3]:
        cache.read(paths[index], lambda: None)
        assert cache._bytes == sum(len(value.content) for value in cache._cache.values()) <= 20
    assert list(cache._cache) == [paths[0], paths[2]]
