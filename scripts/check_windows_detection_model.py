"""Exercise the same local preparation path used by a camera preset on Windows."""
import argparse
import base64
import json
import os
import time
import urllib.error
import urllib.request
import tempfile
from pathlib import Path

import numpy as np
import onnxruntime as ort

from toposync_ext_vision.registry import build_default_model_registry
from toposync_ext_vision.registry.local_build import run_local_builder


def prepare_with_service(root: Path) -> Path:
    auth = base64.b64encode(("toposync:" + os.environ["TOPOSYNC_TEST_WORKER_PASSWORD"]).encode()).decode()
    headers = {"Authorization": f"Basic {auth}", "Content-Type": "application/json"}
    url = "http://127.0.0.1:49321/api/processing"
    def request(path, payload=None):
        data = json.dumps(payload).encode() if payload is not None else None
        with urllib.request.urlopen(urllib.request.Request(url + path, data=data, headers=headers), timeout=30) as response:
            return json.load(response)

    for attempt in range(40):
        try:
            request("/status")
            break
        except urllib.error.URLError:
            if attempt == 39:
                raise
            time.sleep(3)
    request("/vision/models/rfdetr_det_medium/install", {"mode": "local_build", "acknowledge_upstream_terms": True})
    for _ in range(180):
        catalog = request("/status")["vision"]["task_catalogs"]["detection"]["items"]
        medium = next(item for item in catalog if item["model_id"] == "rfdetr_det_medium")
        job = medium.get("install_job") or {}
        if job.get("status") in {"failed", "cancelled"}:
            raise RuntimeError("The service failed to prepare RF-DETR Medium")
        if medium["artifact_exists"]:
            model = Path(medium["artifact_path"]).resolve()
            if not model.is_relative_to(root.resolve()) or not model.is_file():
                raise ValueError("Unexpected installed model location")
            return model
        time.sleep(8)
    raise TimeoutError("The processing service did not prepare RF-DETR Medium")


def infer(model: Path, manifest) -> None:
    session = ort.InferenceSession(str(model), providers=["CPUExecutionProvider"])
    image = session.get_inputs()[0]
    frame = np.zeros((1, 3, manifest.input.height, manifest.input.width), dtype=np.float32)
    outputs = session.run(None, {image.name: frame})
    if not outputs or any(not np.isfinite(output).all() for output in outputs):
        raise ValueError("The exported detector did not produce finite output")
    print("RF-DETR Medium exported and executed on CPU")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--service-root", type=Path)
    args = parser.parse_args()
    manifest = build_default_model_registry().resolve_detector_manifest("rfdetr_det_medium")
    if args.service_root:
        infer(prepare_with_service(args.service_root), manifest)
        return
    with tempfile.TemporaryDirectory() as folder:
        result = run_local_builder(manifest, data_dir=Path(folder), job_id="windows-qualification")
        infer(Path(result["output_path"]), manifest)


if __name__ == "__main__":
    main()
