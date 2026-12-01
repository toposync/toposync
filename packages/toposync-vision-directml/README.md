# Toposync Vision DirectML bundle

Alternative Toposync application bundle with ONNX Runtime DirectML (`onnxruntime-directml`) for Windows GPU acceleration.

This bundle is intended for Windows environments with DirectX 12 capable GPUs where you want the first-party `vision` stack to use `DmlExecutionProvider` when present.

Keep exactly one ONNX Runtime distribution in the environment. Stop the service and remove the previous selector bundle and all `onnxruntime`, `onnxruntime-gpu`, and `onnxruntime-directml` distributions before switching; reinstall this bundle, then run `python -m pip check`. Streaming is runtime-neutral and can be added separately. See the runtime variants installation guide for locked recipes and numerical verification.
