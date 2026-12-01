# Toposync Vision CUDA bundle

Alternative Toposync application bundle with ONNX Runtime GPU (`onnxruntime-gpu`) for NVIDIA acceleration.

This bundle is intended for environments where the CUDA runtime is available and you want the first-party `vision` stack to use `CUDAExecutionProvider` when present.

Keep exactly one ONNX Runtime distribution in the environment. Stop the service and remove the previous selector bundle and all `onnxruntime`, `onnxruntime-gpu`, and `onnxruntime-directml` distributions before switching; reinstall this bundle, then run `python -m pip check`. Streaming is runtime-neutral and can be added separately. See the runtime variants installation guide for locked recipes and numerical verification.

The candidate pins ONNX Runtime GPU 1.30.0 from PyPI with CUDA 13 and cuDNN 9. Package metadata and provider enumeration do not certify GPU execution.
