"""Run the real tray in an isolated profile. Only Playwright may open the test URL."""
import os
from pathlib import Path
import sys
import threading
import time

from toposync_desktop import app

profile, port, run = sys.argv[1:]
root = Path(profile)
evidence = Path(run)
(root / "port").write_text(port)
app.profile = lambda: root


def opened(url):
    proof = url.fragment().removeprefix("desktop=")
    assert proof
    pending = evidence / "desktop-pending"
    pending.write_text(proof, encoding="ascii")
    pending.replace(evidence / "desktop-open")
    return True


class Controller(app.Controller):
    def __init__(self, directory):
        super().__init__(directory)
        notify = self.tray.showMessage

        def record(title, message):
            notify(title, message)
            if (evidence / "tabs-closed").exists() and title == app.TITLE and message != self.status.text():
                with (evidence / "desktop-banner").open("a") as stream:
                    print(time.time_ns(), file=stream)

        self.tray.showMessage = record

        def watch():
            os.read(0, 1)
            self.quit_requested = True

        self.quit_requested = False
        threading.Thread(target=watch, daemon=True).start()

    def tick(self):
        if self.quit_requested and self.phase != "stopping":
            self.stop()
        else:
            super().tick()


app.QDesktopServices.openUrl = opened
app.Controller = Controller
sys.exit(app.main())
