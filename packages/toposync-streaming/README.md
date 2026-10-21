# Toposync Streaming bundle

Runtime-neutral Toposync application bundle with the first-party `streaming` and `cinematic` extensions. Install alongside exactly one of `toposync` (CPU), `toposync-vision-cuda`, or `toposync-vision-directml`. Adding streaming preserves that ONNX Runtime choice.

Notes:

- MediaMTX is downloaded on demand by the extension when the engine starts.
- go2rtc is downloaded automatically on first MSE sidecar start, unless the runtime sets `TOPOSYNC_STREAMING_GO2RTC_PATH` to a bundled binary.
- FFmpeg is expected from `PATH` or `TOPOSYNC_STREAMING_FFMPEG_PATH`.
- A packaged FFmpeg binary is only used when a custom distribution explicitly ships one.
