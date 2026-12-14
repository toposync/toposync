"""A second launch reuses the first. Killing the controller releases the server."""

import subprocess
import socket
import tempfile
import time
from pathlib import Path
import sys

from toposync_desktop.server_child import lock

program = """
from pathlib import Path
from toposync_desktop import app
import sys
root=Path(sys.argv[1])
app.profile=lambda: root
def record(url):
    controller = next(w for w in app.QApplication.topLevelWidgets() if isinstance(w, app.Controller))
    with (root/'opened').open('a') as log:
        print(controller.process.processId(), url.toString().split("#")[0], file=log)
    return True
app.QDesktopServices.openUrl=record
sys.exit(app.main())
"""


def until(test):
    for _ in range(600):
        if test():
            return
        time.sleep(0.1)
    raise TimeoutError()


with tempfile.TemporaryDirectory() as directory:
    root = Path(directory)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        (root / "port").write_text(str(sock.getsockname()[1]))
    command = [sys.executable, "-I", "-B", "-c", program, directory]
    opened = root / "opened"
    server = None
    first = subprocess.Popen(command)
    try:
        until(lambda: opened.exists() and len(opened.read_text().splitlines()) == 1)
        if sys.platform == "win32":
            import _winapi

            # Take the handle before controller loss so PID reuse cannot race the wait.
            server_pid = int(opened.read_text().split()[0])
            server = _winapi.OpenProcess(_winapi.SYNCHRONIZE, False, server_pid)
        subprocess.run(command, check=True, timeout=15)
        until(lambda: len(opened.read_text().splitlines()) == 2)
        assert len(set(opened.read_text().splitlines())) == 1
        assert first.poll() is None
    finally:
        first.kill()
        first.wait()
        if server is not None:
            # server.lock is released before interpreter shutdown closes SQLite.
            try:
                if _winapi.WaitForSingleObject(server, 60_000) != _winapi.WAIT_OBJECT_0:
                    raise TimeoutError("Desktop server did not exit after controller loss")
            finally:
                _winapi.CloseHandle(server)

    def released():
        with (root / "server.lock").open("a+b") as guard:
            try:
                lock(guard)
                return True
            except OSError:
                return False

    until(released)

print("Reopen and controller loss passed")
