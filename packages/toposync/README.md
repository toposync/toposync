# Toposync

Default Toposync application bundle.

This distribution installs:

- `toposync-core`
- `toposync-ext-structural`
- `toposync-ext-models`
- `toposync-ext-home-assistant`
- `toposync-ext-images`
- `toposync-ext-cameras`
- `toposync-ext-vision`
- `toposync-ext-ptz-attention`
- `toposync-ext-spatial-video`
- `toposync-ext-streaming`
- `onnxruntime`

The official first-party vision runtime in this bundle is ONNX Runtime on CPU by default.

Development bundles pin the matching local core and Vision versions. Build and install
their wheels together; mixing these bundles with wheels from an older release is unsupported.

Alternative first-party bundles:

- `toposync-vision-cuda` for NVIDIA CUDA environments
- `toposync-vision-directml` for Windows DirectML environments

New profiles start the local streaming service when MediaMTX and FFmpeg are available.
Streaming can be disabled in Settings. Existing profiles keep their settings.
The `toposync-streaming` bundle also includes the cinematic extension.
