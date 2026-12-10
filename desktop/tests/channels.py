"""Pass the original installed Desktop interpreter as the only argument."""

from pathlib import Path
import subprocess
import sys
import tempfile
import secrets

import httpx
from toposync_desktop.identity import binaries

ffmpeg, engine = binaries()
for args in (
    [
        str(ffmpeg),
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        "testsrc=size=320x240:rate=10",
        "-t",
        "1",
        "-f",
        "null",
        "-",
    ],
    [str(engine), "--version"],
):
    subprocess.run(args, check=True, timeout=30)
with tempfile.TemporaryDirectory() as temporary, httpx.Client(trust_env=False) as browser:
    children = []
    try:
        for name, python, host, port in [
            ("stable", sys.argv[1], "127.0.0.1", 39740),
            ("preview", sys.executable, "localhost", 39741),
        ]:
            root = Path(temporary) / name
            root.mkdir()
            proc = subprocess.Popen(
                [python, "-I", "-B", "-m", "toposync_desktop.server_child", str(root), str(port)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
            children.append(proc)
            assert proc.stdout.readline().strip() == b"DESKTOP_READY"
            url = f"http://{host}:{port}"
            status = browser.get(url + "/api/auth/status").json()
            assert status["requires_setup"]
            assert status.get("desktop_channel") == ("preview" if name == "preview" else None)
            response = browser.post(
                url + "/api/auth/setup",
                json=dict(username=name, display_name=name, password=secrets.token_hex(18)),
            )
            assert response.status_code == 200
            if name == "stable":
                stable = url
        extensions = browser.get(url + "/api/extensions").json()
        ids = {item["id"] for item in extensions}
        assert (
            len(ids) == 9 and "com.toposync.streaming" not in ids and "com.toposync.ai" not in ids
        ), ids
        assert browser.get(url + "/api/health", headers={"Origin": stable}).status_code == 403
        assert browser.get(url + "/api/extensions").status_code == 200
        assert browser.get(stable + "/api/extensions").status_code == 200
        assert browser.post(url + "/api/auth/logout").status_code in (200, 204)
        assert browser.get(url + "/api/extensions").status_code in (401, 403)
        assert browser.get(stable + "/api/extensions").status_code == 200
        print("Isolated sessions and media tools passed")
    finally:
        for proc in children:
            proc.stdin.close()
            proc.wait(timeout=60)
