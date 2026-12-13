"""Exercise the installed storage code with disposable Desktop-shaped profiles."""
from pathlib import Path
from tempfile import TemporaryDirectory
import io
import time

from PIL import Image
from toposync.runtime.notifications.activity_media import ActivityMediaStore, CaptureSettings
from toposync.runtime.pipelines.storage import PipelineStorageManager, PipelineStorageSettings


def check_profile(root):
    data = root / "data"
    files = data / "files"
    settings = PipelineStorageSettings(min_free_bytes=1)
    output = io.BytesIO()
    Image.new("RGB", (32, 24), "green").save(output, "WEBP")
    blob = output.getvalue()
    now = time.time()
    occurrence = "a" * 64
    manager = PipelineStorageManager(data_dir=data, files_dir=files, settings=settings)
    try:
        identifier = ActivityMediaStore(manager).add(
            {"id": occurrence, "expires_at": now + 600},
            {"evidence_id": "sample", "participant_id": "subject", "observed_at": now},
            blob, {"kind": "rectangle"}, CaptureSettings(),
        )
        [image] = files.glob("pipelines/activity-media/*/*.webp")
        assert len(str(image.relative_to(root))) == 76
        assert not list(files.rglob("*.tmp"))
    finally:
        manager.close()
    manager = PipelineStorageManager(data_dir=data, files_dir=files, settings=settings)
    try:
        media = ActivityMediaStore(manager)
        assert media.read(occurrence, identifier) == blob
        media.remove(occurrence)
        assert not image.exists()
    finally:
        manager.close()


if __name__ == "__main__":
    with TemporaryDirectory() as folder:
        check_profile(Path(folder))
        check_profile(Path(folder) / ("long profile " + "x" * 60))
