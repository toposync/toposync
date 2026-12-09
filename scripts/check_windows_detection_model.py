"""Exercise the same local preparation path used by a camera preset on Windows."""
import tempfile
from pathlib import Path

import numpy as np
import onnxruntime as ort

from toposync_ext_vision.registry import build_default_model_registry
from toposync_ext_vision.registry.local_build import run_local_builder


def main() -> None:
    manifest = build_default_model_registry().resolve_detector_manifest("rfdetr_det_medium")
    with tempfile.TemporaryDirectory() as folder:
        result = run_local_builder(manifest, data_dir=Path(folder), job_id="windows-qualification")
        session = ort.InferenceSession(result["output_path"], providers=["CPUExecutionProvider"])
        image = session.get_inputs()[0]
        frame = np.zeros((1, 3, manifest.input.height, manifest.input.width), dtype=np.float32)
        outputs = session.run(None, {image.name: frame})
        if not outputs or any(not np.isfinite(output).all() for output in outputs):
            raise ValueError("The exported detector did not produce finite output")
        print("RF-DETR Medium exported and executed on CPU")


if __name__ == "__main__":
    main()
