"""Preview-only profile preparation and browser isolation."""

import os
import shutil
import tempfile
from pathlib import Path
from .identity import CORE, HOST, binaries


def prepare(root):
    from toposync.runtime.config_store import _default_config

    ffmpeg, engine = binaries()
    os.environ.update(
        TOPOSYNC_STREAMING_FFMPEG_PATH=str(ffmpeg),
        TOPOSYNC_STREAMING_ENGINE_PATH=str(engine),
        PATH=str(engine.parent) + os.pathsep + os.environ.get("PATH", ""),
        LITELLM_LOCAL_MODEL_COST_MAP="True",
    )
    data = root / "data"
    stamp = root / "revision"
    previous = stamp.read_text() if stamp.exists() else None
    if previous != CORE:
        if previous:
            from packaging.version import Version

            if Version(previous) >= Version(CORE):
                raise ValueError("Restore the previous profile before downgrade")
        if data.exists() and any(data.iterdir()):
            backup = Path(tempfile.mkdtemp(prefix="backup-", dir=root))
            shutil.copytree(data, backup / "data", symlinks=True)
            (backup / "revision").write_text(previous or "unknown")
        else:
            data.mkdir(exist_ok=True)
            config = _default_config()
            config.settings.core.setdefault("extension_management", {})[
                "disabled_extension_ids"
            ] = ["com.toposync.streaming", "com.toposync.ai"]
            initial = root / "initial.tmp"
            initial.write_text(config.model_dump_json(), encoding="utf8")
            initial.replace(data / "config.json")
        pending = root / "revision.tmp"
        pending.write_text(CORE)
        pending.replace(stamp)


class LocalOrigin:
    def __init__(self, app, port):
        self.app = app
        self.authority = f"{HOST}:{port}".encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            hosts = [v for k, v in scope["headers"] if k == b"host"]
            origins = [v for k, v in scope["headers"] if k == b"origin"]
            if hosts != [self.authority] or (origins and origins != [b"http://" + self.authority]):
                if scope["type"] == "websocket":
                    await send(dict(type="websocket.close", code=1008))
                else:
                    await send(dict(type="http.response.start", status=403, headers=[]))
                    await send(dict(type="http.response.body", body=b"Invalid local origin"))
                return
        await self.app(scope, receive, send)
