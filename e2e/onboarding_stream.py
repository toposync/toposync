"""Local video fixture for the stable Desktop (no streaming extension required)."""
from contextlib import ExitStack
import os
import shutil
from pathlib import Path
import subprocess
import sys
import time

import cv2


def main():
    executable, port, directory = sys.argv[1:]
    root = Path(directory)
    host = f"127.0.0.1:{int(port)}"
    config = root / "camera.yml"
    config.write_text(
        f"rtspAddress: {host}\nrtspTransports: [tcp]\nrtmp: no\nhls: no\nwebrtc: no\nsrt: no\n"
        "paths:\n  onboarding: {}\n", encoding="utf-8",
    )
    ffmpeg = os.environ.get("FFMPEG_EXE") or shutil.which("ffmpeg")
    if not ffmpeg or not Path(ffmpeg).is_file():
        raise RuntimeError("Use FFMPEG_EXE to point to the test publisher")
    image = cv2.imread(str(Path(__file__).resolve().parents[1] / "docs-site/static/img/rtsp-placeholder-camera.jpg"))
    if image is None:
        raise RuntimeError("Missing test camera image")
    height, width = image.shape[:2]
    delayed = int(os.getenv("TOPOSYNC_ONBOARDING_PASSAGE_SECONDS", "0")) > 0
    video = os.getenv("TOPOSYNC_ONBOARDING_VIDEO")
    source = cv2.VideoCapture(video) if video else None
    if source and not source.isOpened():
        raise RuntimeError("Cannot open test video")
    # Keep a single RTSP session. Before release the scene contains no recognizable person.
    idle = cv2.resize(cv2.resize(image, (8, 5)), (width, height))
    with ExitStack() as stack:
        def start(args, **kw):
            process = subprocess.Popen(args, **kw)
            stack.callback(process.wait)
            stack.callback(process.terminate)
            return process

        log = stack.enter_context((root / "camera.log").open("wb"))
        server = start([executable, str(config)], stdout=log, stderr=log)
        time.sleep(0.6)
        if server.poll() is not None:
            raise RuntimeError("Local camera server failed")
        publisher = start([
            str(ffmpeg), "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "bgr24",
            "-s", f"{width}x{height}", "-r", "8", "-i", "pipe:0", "-an", "-c:v", "libx264",
            "-preset", "ultrafast", "-tune", "zerolatency", "-g", "8", "-pix_fmt", "yuv420p",
            "-f", "rtsp", "-rtsp_transport", "tcp", f"rtsp://{host}/onboarding",
        ], stdin=subprocess.PIPE, stderr=log)
        while server.poll() is None and publisher.poll() is None:
            start_at = time.monotonic()
            if delayed and (root / "passage").is_file():
                delayed = False
            frame = idle if delayed else image
            if not delayed and source:
                ok, current = source.read()
                if not ok:
                    source.set(cv2.CAP_PROP_POS_FRAMES, 0)
                    ok, current = source.read()
                if not ok:
                    raise RuntimeError("Cannot decode test video")
                frame = cv2.resize(current, (width, height))
            publisher.stdin.write(frame.tobytes())
            time.sleep(max(0, 0.125 - (time.monotonic() - start_at)))
        raise RuntimeError("Local camera stream stopped")


if __name__ == "__main__":
    main()
