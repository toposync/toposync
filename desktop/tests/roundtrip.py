"""Run with the private interpreter and a disposable profile on a real display or Xvfb."""

import http.client
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch
from PySide6.QtCore import QSize
from toposync_desktop.app import Controller, QApplication, QDesktopServices, QProcess
from toposync_desktop.identity import HOST, PREVIEW

app = QApplication([])
app.setQuitOnLastWindowClosed(False)


def until(test):
    start = time.monotonic()
    while not test():
        app.processEvents()
        time.sleep(0.02)
        assert time.monotonic() - start < 120
    print(round(time.monotonic() - start, 2), flush=True)


def request(path, body=None):
    c = http.client.HTTPConnection("127.0.0.1", w.port, timeout=10)
    c.request(
        "GET" if body is None else "POST",
        path,
        json.dumps(body) if body else None,
        {"Host": f"{HOST}:{w.port}", "Content-Type": "application/json"},
    )
    r = c.getresponse()
    data = r.read()
    c.close()
    return r.status, json.loads(data)


with (
    tempfile.TemporaryDirectory() as temp,
    patch.object(QDesktopServices, "openUrl", return_value=True) as browser,
):
    os.environ["TOPOSYNC_AUTH_MODE"] = "bypass"
    root = Path(temp)
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        (root / "port").write_text(str(busy.getsockname()[1]))
        w = Controller(root)
        assert not w.windowIcon().pixmap(64).isNull()
        assert w.tray.icon().isMask() == (sys.platform == "darwin")
        for size in (16, 18, 24, 36):
            mark = w.tray.icon().pixmap(QSize(size, size), 1.0).toImage()
            assert mark.width() == mark.height() == size
            assert mark.pixelColor(size // 2, 3 * size // 4).alpha() == 0
            wall = mark.pixelColor(size // 5, 3 * size // 4)
            assert wall.alpha() == 255 and wall.name() in ("#000000", "#ffffff")
        until(lambda: w.phase == "failed")
        assert w.code == 22 and not browser.called
    print("tray", w.tray.isSystemTrayAvailable(), flush=True)
    for initial in (True, False):
        w.start()
        until(lambda: w.phase != "starting")
        assert w.phase == "active", w.code
        assert w.isVisible() != w.tray.isSystemTrayAvailable()
        if PREVIEW:
            c = http.client.HTTPConnection("127.0.0.1", w.port)
            c.request("GET", "/api/health")
            assert c.getresponse().status == 403
            c.close()
        status, data = request("/api/auth/status")
        assert status == 200 and data["requires_setup"] == initial
        account = dict(username="tester", password="Pilot-Password-219!", display_name="Tester")
        assert request("/api/auth/setup" if initial else "/api/auth/login", account)[0] == 200
        assert request("/api/config")[0] in (401, 403)
        assert (
            subprocess.run(
                [sys.executable, "-I", "-B", "-m", "toposync_desktop.server_child", temp, "8000"]
            ).returncode
            == 21
        )
        w.open()
        w.stop()
        until(lambda: w.process.state() == QProcess.NotRunning)
        assert w.process.exitCode() == 0
    assert browser.call_count == 4
