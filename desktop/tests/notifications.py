"""Exercise real Desktop session binding without a browser or personal profile."""
from http.cookiejar import CookieJar
import json
from pathlib import Path
import socket
import tempfile
import time
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import build_opener, HTTPCookieProcessor, ProxyHandler, Request

from toposync_desktop.app import QApplication, Controller, QDesktopServices, QProcess
from toposync_desktop.identity import HOST

app = QApplication([])
app.setQuitOnLastWindowClosed(False)


def until(condition):
    deadline = time.monotonic() + 90
    while not condition():
        app.processEvents()
        time.sleep(.02)
        assert time.monotonic() < deadline


with tempfile.TemporaryDirectory() as temp, patch.object(QDesktopServices, "openUrl", return_value=True) as browser:
    root = Path(temp)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        (root / "port").write_text(str(sock.getsockname()[1]))
    controller = Controller(root)
    try:
        until(lambda: controller.phase != "starting")
        assert controller.phase == "active", controller.code
        origin = f"http://{HOST}:{controller.port}"
        local = "/api/desktop/notifications"
        client = build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()))

        def request(path, body=None, *, method=None, status=200):
            headers = {"Content-Type": "application/json", "Origin": origin, "X-Toposync-Desktop": "1"}
            data = None if body is None else json.dumps(body).encode()
            try:
                with client.open(Request(origin + path, data, headers, method=method), timeout=10) as response:
                    assert response.status == status
                    return json.load(response)
            except HTTPError as error:
                assert error.code == status, (path, error.code, status)

        request("/api/auth/setup", dict(username="tester", password="Pilot-Password-219!", display_name="Tester"))
        if not controller.alerts:
            print("No graphical notification service")
        else:
            proof = browser.call_args.args[0].fragment().removeprefix("desktop=")
            request(local, status=403)
            prefs = request(local + "/bind", dict(proof=proof))
            assert prefs == dict(enabled=True, minimum_priority="high", revision=0)
            request(local + "/bind", dict(proof=proof), status=403)
            disabled = request(local, dict(prefs, enabled=False), method="PUT")
            request(local + "/test", {}, status=409)
            request(local, prefs, method="PUT", status=409)
            updated = request(local, dict(disabled, enabled=True, minimum_priority="low"), method="PUT")
            assert request(local) == updated
            with patch.object(controller.tray, "showMessage", wraps=controller.tray.showMessage) as banner:
                request(local + "/test", {})
                request(local + "/test", {}, status=429)
                until(lambda: banner.call_count == 1)
                print("Banner requested", flush=True)
                controller.tray.messageClicked.emit()
                assert browser.call_args.args[0].query() == "notices=1"
            request("/api/auth/logout", {})
            request(local, status=401)
    finally:
        controller.stop()
        until(lambda: controller.process.state() == QProcess.NotRunning)
print("Desktop notification checks passed")
