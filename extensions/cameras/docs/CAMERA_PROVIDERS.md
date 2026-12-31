# Camera event and object providers

A provider connects to an existing service and owns its credentials, transport
and channel bindings. The pipeline uses only the provider identifier, local
camera and source, and an optional binding identifier. Removing a provider
leaves saved graphs and activity history in place. Activation checks report
unavailable bindings without starting the source.

## Choosing a pipeline

| Input | Recipe | Requirements |
| --- | --- | --- |
| A stream of individual, tracked objects | `external_objects` | A video or data source and the Vision extension. No local model or decoder is opened. |
| Motion or other binary signals | `event_detection` | A video source and a ready local detector covering the requested classes. |
| Both | One branch of each kind | Use disjoint classes per branch to avoid counting an object twice. |

Review the selected channels in the integration settings. A channel can use
an existing camera source or a new data-only source. Choose a video source
for local detection. Confirm the preview to save the selection atomically.
New pipelines are disabled. Open each pipeline, review the bindings and
enable it when ready. Repeat imports preserve manually edited pipelines.
A duplicate is a separate manual draft and cannot claim the imported channel.

For direct ONVIF events, use the existing ONVIF event operators. For a
provider-backed gate, connect `camera.event_gate` to the gate port of
`camera.source` for the same video. Choose which signals to combine, whether
any or all must be active and how long to hold the window after activity.
An invalid binding closes the gate even when fallback during a transient
outage is enabled. Optional `vision.filter_size` thresholds use the longer
and shorter sides of the box in source frame pixels.

## Time, coordinates and history

`camera.tracked_objects` emits one update per object. A message about one
object says nothing about the presence of the others. Use queues with
blocking delivery and no update compaction. Configure
`vision.tracked_object_activity` and `core.record_occurrence` with the same
objective, kind and scope. Events are visible through the pipeline history
even when notifications are turned off.

The image box stores left, top, right and bottom in pixels together with the
original detection width and height. The normalized box divides horizontal
coordinates by width and vertical coordinates by height. An unavailable or
invalid box preserves the event without a position. Never draw an old box
on an unrelated live frame. To project a point, place
`camera.camera_mapping` ahead of the activity operator. Projection requires
a fixed view, a compatible source geometry and a current calibration.
A tracking end alone cannot establish physical departure.

Place `camera.recording_reference` immediately before the recorder to link
the evidence. An external observation uses the provider clock and binding
revision. Local capture uses the source publication clock, which may include
buffering. A missing recording or an unverifiable clock leaves the event
without a playback link.

## Implementing a provider

During extension setup, call
`toposync.runtime.camera_providers.register_camera_provider` using the
manifest identifier as `provider_id`. Supply asynchronous callbacks for
the supported capabilities. Registration participates in the host setup
transaction. The editor discovers permitted providers at
`GET /api/cameras/providers`.

All callbacks receive `camera_id`, `source_id` and `binding_id` as keyword
arguments. Resolve these against the saved binding and the enabled camera
catalog. Keep addresses, server identifiers, credentials and raw payloads
inside the integration.

| Callback | Contract |
| --- | --- |
| `validate_binding` | Accepts `capability` and returns a boolean. Check saved configuration independently of transient network availability. |
| `read_signal` | Returns a generation number and signals with `kind`, nullable boolean `value` and optional Unix `changed_at`. Change generation after interruption. |
| `subscribe_objects` | Returns an asynchronous iterator supporting `aclose()`. Bound the queue per subscriber and emit `interrupted` on loss, overflow or binding change. |
| `recording_reference` | Accepts `timestamp`, `time_basis` and optional `binding_revision`. Return an `ExternalRecordingReference` or no value. Resolve playback only after authorizing access to the occurrence. |

Object messages carry `type` (new, update or end), `id`, `label`, `score`,
`binding_revision`, `start_time` and `frame_time` in Unix seconds. Optional
fields include `end_time`, `false_positive`, `stationary`, `zones`, `width`,
`height` and `box`. Use the current observation for the box. A selected
snapshot may have a different timestamp. An interruption message contains
only the type and a safe reason.
