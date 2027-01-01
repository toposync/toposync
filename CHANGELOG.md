# Changelog

## 0.19.0 - 2027-01-01

- Share the selected flows across captures, metrics and spatial views.
- Report detector wait, input preparation and inference separately; compare durations on one timeline scale.
- Reuse compatible ONNX detector sessions across flows and reduce redundant camera processing and retention work.
- Back up data before upgrading. The 0.18 camera operator migration still applies to flows using legacy `frigate.*` operators.

## 0.18.0 - 2026-12-31

- Use camera events and tracked objects in general-purpose pipeline operators, and select representative frames for a scene or passage.
- Show notifications, captures and metrics in home views, with faster loading, better accessibility and improved mobile navigation.
- Preserve the source and aspect ratio of evidence images and avoid using stale frames.
- Recover PTZ navigation after gaps in the video and distinguish an early veto from an uncertain departure.

### Upgrade Notes

- Back up the data directory before upgrading. Keep the existing port and `/data` mount for Docker Compose.
- If a flow uses legacy `frigate.*` camera operators, migrate a copy of its configuration with the [camera operator migration guide](docs/migracao-operadores-camera.md) before switching versions. The migration is not automatic.
- Update external Toposync instances and dedicated processing servers separately from the Home Assistant add-ons.

## 0.17.0 - 2026-12-27

- Allow PTZ event profiles to aim at a detected subject in selected panorama areas and return to a verified guard preset. Existing profiles keep their current targeting policy.
- Verify large preset moves against the panorama when the two views share no features. Refresh an aging stopped frame before checking zoom alignment.
- Recover a measured parking maneuver after a brief camera status gap. The full stop interval starts again once the view is confirmed.
- Keep a single visit for the same object through tracking changes and handoffs between mapped cameras.
- Distinguish observed arrivals and stops from slow drift or repositioning in the same parking spot.

### Upgrade Notes

- Back up the data directory before upgrading. Existing PTZ profiles retain their targeting policy.
- Updating the Remote Instance add-on does not upgrade its external Toposync server.
- With Docker Compose, retain the existing port and `/data` mount, then pull and recreate the service after the release image is promoted.

## 0.16.1 - 2026-12-15

- Improve floor plan and editor responsiveness and recover interrupted 2D loading.
- Preserve panoramic camera calibration when editing devices and models.

## 0.16.0 - 2026-12-15

### Added

- Guide the first space and camera setup, including streaming from newly saved camera sources.
- Add scoped actions and visual previews to agent access kits.
- Recover camera framing from the panorama and review its map calibration.

### Upgrade Notes

- Automatic activities are paused, including on existing installations. They no longer generate notifications. Flows that use their results also pause. To keep receiving these notifications, create a manual flow in **Flows and detections** and select a camera source.
- Saved activity settings, notification history and camera privacy restrictions are retained. Independent manual flows and streaming remain available.

## 0.15.1 - 2026-12-14

- Qualify attested Docker images on CUDA before promoting the exact tested digests.
- Document dedicated installations and keep Docker examples on the last verified public images.

## 0.15.0 - 2026-12-14

- Add configurable native Desktop notifications that work with browser tabs closed.
- Enable Automatic person detection for newly added cameras and show live positions.
- Preserve capture references and subject framing in notification photos.
- Improve the installation and first-use guides.

## 0.14.0 - 2026-12-12

- Connect the first camera more reliably in guided setup.
- Preserve notification photos after restarting Toposync.
- Improve composition editor control coverage and ship native desktop installer smoke tests.

## 0.13.0 - 2026-12-12

### Added

- Guided camera setup from discovery through the first notification.
- Mapped line-crossing detection and unusual passage alerts.
- Agent access kits and an authenticated API catalog.

### Changed

- Refine gesture transitions, preserve authorized gesture history, and improve panorama capture.
- Update the Toposync visual identity across the web interface and Home Assistant add-ons.
- Align the core, first-party extensions, bundles, and both Home Assistant add-ons at 0.13.0.

### Upgrade Notes

- Back up the data directory before updating. Update external instances and dedicated processing servers separately.
- Continue using the last promoted Docker image until the registry confirms the new tags.

## 0.12.0 - 2026-12-06

### Added

- Camera observations for poses, gestures and pointing targets, with navigation and panorama tools.
- Identity albums, visit curation and activity evidence that preserves image crop and camera provenance.
- Installation recovery, authenticated playback and more flexible extension settings for automatic activities.

### Changed

- Align the core, first-party extensions, bundles and both Home Assistant add-ons at 0.12.0.
- Preserve processing-server configuration during reconnects and improve installation checks for pose and hand models.

### Upgrade Notes

- Back up the data directory before updating. Upgrade external Toposync instances and dedicated processing servers separately from the Home Assistant add-ons.
- Container image promotion requires validation on an authorized CUDA runner. Check the registry before switching an existing Docker deployment to a new tag.

## 0.11.0 - 2026-10-24

### Added

- Passive pipeline inspection with paired video frames, overlays and independent consumer demands.
- Reviewed automatic activities, bounded activity image sequences and spatial playback.
- Visual sensors with retained references, local and AI inference, validation records, backup and Home Assistant publication.
- Observed PTZ tracking preparation, bounded moving-target control and reproducible motion diagnostics.

### Changed

- Align all 16 Python packages, the Full Application add-on and Remote Instance add-on at 0.11.0.
- Preserve authenticated remote ingress and improve streaming fallback, privacy revocation and accessible configuration controls.
- Keep Vision activity-evidence registration idempotent when camera and vision setup share one operator registry.
- Initialize Vision on dedicated processing servers without requiring origin-only notifications; activity history remains unauthorized without its origin service.

### Upgrade Notes

- Back up the data directory before upgrading. Existing schema version 2 requirements remain in effect; reverse data migrations are not certified.
- Update separately installed processing servers and remote instances to 0.11.0. Updating the Remote Instance add-on does not update its external server.
- Visual sensor qualification and physical PTZ operation require installation-specific validation; a successful package build does not certify either.

## 0.10.0 - 2026-10-17

- Add authenticated Home Assistant remote-instance access with a dedicated proxy
  credential, explicit trusted sources and preserved Home Assistant user identity.
- Prefer proxied HLS for remote instances opened through Home Assistant ingress.
- Document the separate Full Application and Remote Instance add-ons, including
  setup, recovery access and Portuguese configuration guidance.
- Remote instance access requires Toposync 0.10.0 or newer. Existing 0.9.0 installations must be upgraded before configuring the connection.
- Configure a local recovery account, a dedicated proxy credential and explicit trusted sources before enabling remote ingress. Existing local and full add-on authentication remains unchanged when no proxy credential is configured.
- Back up the remote data directory before upgrading. Rolling back to 0.9.0 disables access through the remote instance add-on; direct local login remains available.

## 0.9.0 - 2026-10-16

### Added

- PTZ Attention, a first-party extension for event-directed attention with explicit
  profiles, arbitration, shadow decisions, and guarded panoramic navigation.
- Referenced panoramic region filters, area previews, geographic maps, and contextual controls.
- Identity galleries, pose and gesture processing, and spatial relation events in Vision.

### Changed

- Improved camera mapping, panoramic interfaces, pipeline editing, and Portuguese operator translations.
- Improved notification search, time periods, pagination, and unavailable-image feedback.
- Updated all Python packages and the Home Assistant add-on together to 0.9.0.

### Upgrade Notes

- Pipeline graphs now require schema version 2. Version 1 graphs are rejected;
  export and back up existing configurations and migrate graphs before upgrading.
  The `build_pipeline_graph_v2` helper supports constructing version 2 graphs.
- PTZ Attention is included in the application bundles. Physical operation still
  requires explicit configuration and qualification; package installation does not
  qualify a camera or authorize movement.
- Existing view-based attention profiles require explicit review before migration
  to panoramic profiles. Reads do not infer or rewrite destinations.
- Vision requires ONNX Runtime 1.30 or newer and Toposync Core 0.9.0 or newer.
- To roll back, select the previous package or container version. Preserve a copy
  of the data directory before upgrading; this release does not certify reverse data migrations.
