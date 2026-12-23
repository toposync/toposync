# Manual multicamera continuity

Connect mapped `vision.track` outputs through `core.merge_streams` to
`vision.associate_entities`. Its configuration panel declares a unique scope,
source and camera identifiers, identity policies, verified clock domain and
uncertainty, coordinate reference, position error and directed transition windows.
The coordinate reference must match the mapper's composition identifier. Missing
clock or valid capture-bound geometry causes cross-camera abstention. PTZ motion,
calibration changes and capture restarts invalidate previous geometric continuity.

Transition residuals and competitor margins are geometric criteria, not calibrated
probabilities or physical speed limits. Observed velocity can predict a candidate
position; an unobserved interval remains a gap. A unique candidate must win both
within its observation and against competing observations in the bounded batch.
Simultaneous views must agree. Local track identifiers never identify a person
across cameras. Categories do not mix.

Use **Review saved observations** in the operator panel to inspect temporary
entities, uncertainty reasons and group episodes. Groups represent observed
proximity and preserve individual members through splits and reunions; they do
not infer intent. The optional group radius must be chosen for the mapped scene.
Select a local observation and an existing entity, or separate it into a new
entity, then apply a human correction. The entire selected local trajectory is
corrected with a revision check. Corrections override inference, survive restart
within retention and never train the identity gallery. Conflicting simultaneous
tracks in the same source cannot be merged. Previous group decisions and compact
correction lineage are retained within the same window.

`no_identification` prevents cross-camera identity continuity. In
`keep_confirmed_identity`, the associator can carry a validated identity from a
`recognize_here` observation. It never creates enrollment or recognition evidence.
The private review rechecks current gallery decisions and camera permissions;
revoked or expired evidence cannot name an entity on refresh. Conflicting names
are marked ambiguous. Generic pipeline output contains temporary entity IDs,
revision, reason and geometric components; it contains no gallery name, identity
identifier or embedding. Existing upstream packet fields remain subject to their
own output contract and authorization.

Declare a named pipeline output with the `association` payload key and one explicit
state owner, using the shared-result contract. The panel's manual consumer lists
available outputs, opens a 30-second lease, reads the most recent result, renews
only on request, and releases its own lease. Slow consumers may coalesce results;
the review holds retained trajectory observations. Inspection uses the existing
pipeline inspection service and reports association decisions without biometrics.

State has one live owner per scope. Defaults are a 120-second anonymous retention
window, 2,048 observations, 128 observations per batch and a 100 ms batch deadline.
The configuration bounds all of these. Persisted state is written atomically in
`vision-associations` under the configured application data directory. Changing
the scope configuration invalidates its previous projection. Restart records a
gap; replayed observations neither create entities nor reopen group episodes.
The correction log is limited to 256 entries and groups to 128 episodes. Expiry is
checked on reads/writes and by maintenance. This is temporary continuity, not a
permanent visit archive.

Post-tracker fixtures and synthetic gallery vectors validate the software
contract. They do not establish detector/tracker quality, clock synchronization,
calibration accuracy or recognition performance on actual video.

## One visit across a mapped area

A visit belongs to one rule and one anonymous entity in a physical area.
Each observation keeps its original camera and capture. An entity can make
several visits. Leaving the polygon and returning starts another visit even
when the tracker keeps the same identifier.

Within a camera, successive tracker segments joined by the event assembler
share a local event identity. Frame membership still uses the raw segment
identifiers so that two simultaneous subjects remain distinguishable.
The source, capture generation, geometry and identity policy constrain the
local identity.

RF-DETR can report several candidate labels for one proposal. ByteWorld
uses that proposal only once per frame, preferring a compatible track and
otherwise opening a track for the strongest eligible label. Distinct
proposals remain eligible even when their boxes coincide. The proposal
index carries no identity between frames.

For a manual graph, use the following order.

1. Map and track each camera in the same composition. Merge the streams,
   then apply one category gate before association. Keep complete batches
   and disable update compaction between these stateful operators.
2. Enable `visit_continuity` on `vision.associate_entities`. Select
   `anonymous_continuity` on every participating source. Set the verified
   clock domain, time uncertainty, coordinate reference and total error
   bound in metres for each view. Declare `overlap` for simultaneous views
   and directed `transition` windows for blind transfers.
3. Connect `camera.area_occurrence` with `classify_only: true`, the physical
   area, composition and admitted categories. The output retains observations
   inside, outside and near an uncertain boundary. The effective margin is
   the larger of the projection support radius and the declared view error.
   A predicted point, an extrapolation or a moving camera cannot prove a crossing.
4. Connect `vision.entity_activity` in `occurrence` mode using the same scope.
   Select `visit_mode` of `presence` or `entry` and set
   `minimum_duration_seconds`, `evidence_timeout_seconds` and
   `visit_continuity_seconds` here. For example, with a five-second minimum,
   A covering seconds 0 to 3 and B covering 2 to 5 confirm one visit at second
   5 with exact clocks. Gaps before confirmation restart the duration check.
5. For history, pass the result through `vision.activity_evidence` to
   `core.record_occurrence`. For direct notices, enable
   `dedupe_by_occurrence` on `core.notify` and declare `visit_scope` on the
   consumer. Set `camera_ids` to every participating camera, `area_ids` to
   the monitored areas and `association_scope` to the associator scope.
   Authorize the full set when reading either result.

A lost view only removes its contribution while another view confirms
presence. If coverage breaks, an existing visit emits an interrupted update
and can resume with the same identifier. Its continuous duration becomes
unavailable. The transition window and available association evidence bound
each transfer. A new local event returning to A requires A's old event to have
closed and another camera to provide an unambiguous later observation.
A complete loss of evidence past the visit window closes the observation
as inconclusive. Only a verified crossing proves an exit.

During a visit, the entity operator holds a possible exit for up to two
association batch intervals (200 milliseconds by default), capped by the
evidence timeout. A simultaneous positive observation from another view
can cancel that exit even in the next batch. The next unambiguously later
measurement or the first processing cycle after the deadline settles it.
Clock uncertainty determines simultaneity independently of delivery delay.

For a single source, set `visit_continuity_seconds` on the frame, visual
region or area occurrence operator instead. New area presence and entry
recipes use 30 seconds with the default five-second evidence timeout.
In both single and shared mapped visits, a detection whose support touches
the boundary cannot establish a side. It can link opposite sides within
the evidence timeout, but it cannot advance the confirmation timer.
Previously saved graphs without the option retain their terminal timeout.
A process restart starts another history interval. Restored consumers
suppress notices for an initial inventory that has no observed arrival.
The inventory window starts with the first processed frame, including an
empty scene. A quiet period between subjects cannot restart that window.
