# Toposync PTZ Attention Extension

First-party event-directed PTZ attention. `ptz_attention.request` sends an explicit
semantic lifecycle to a configured profile; policy priorities arbitrate one
physical head (`ptz_device_id == camera_id`). Wide and zoom lenses remain sources
of that head. The operator does not detect objects or infer event relevance.

## Optical point on the source panorama

In **Live panorama**, open **Test a panorama point** on the active wide
source. Select the zoom lens and, for automatic visits, a compatible parking
pipeline with authorized areas. Linking lenses does not move the camera.
Without a pipeline, the binding serves only supervised landmark tests.
The first test uses its starting view as home. Mark a fixed landmark on
the panorama, watch the zoom view and confirm one round trip at a time.
Qualification requires three complete cycles at each of three landmarks.
Only directions inside the tested range are eligible. Reopen the pair
and choose a saved landmark to reuse its exact coordinates. Each landmark
shows its own progress. Selecting it only centers the local panorama.

After changing the physical view, refresh references for the pair linked
to the parking pipeline. Once the new view is stable, confirm **Save new
home without moving** to create a separate binding. The previous home and
its trials remain available. Qualify the new home independently, then
select its binding in the attention profile.

In PTZ Attention, choose **Point on the source panorama**, confirm the
wide source and the matching home and zoom revision, then check the
authorized areas. Start in shadow mode. An optical profile stores
`optical_point` with `binding_id`, `revision` and `zoom_source_id`.
It uses one observed subject without floor coordinates, fixed routes,
legacy views or continuous following. A changed revision requires
explicit selection. Existing profiles retain their navigation method.

Read the decision history to compare predicted coverage at home and at
the selected point. Command reservations, acknowledgements, observed
motion, the verified zoom photo and the return are separate evidence.
After a lost response or uncertain return, check the camera first.
In Live panorama, choose the affected pair and verify home without
issuing movement. Keep automation paused until recovery is confirmed.

## Event routes

For a fixed sector, start with a calibrated composition and paint ordered areas
on the same source panorama. The camera extension's `build_parking_activity_graph`
can record occurrences without a PTZ profile. Its `camera.parking_activity`
operator exposes the winner and rejection reasons on the `observations` port.
Primary areas rank people near a stationary car first, then observed arrivals.
An optional final fallback area follows both groups. Revealing a parked car
after a camera move does not establish a new arrival.

Use `ParkingActivityConfig.event_policies()` for the priority order. In a route
profile, bind every enabled policy to its approved map job, route and revision.
Start in `shadow`. Qualify each return path from the chosen home position in
the camera mapping screen. A new home position requires a matching route.
Review both lenses and the region of interest before enabling `live_panorama`.

The route executor checks the stored original, the current frame, estimated
gain over the home view and time to reach the sector. It handles both legs.
Each occurrence gets one attempt. A replacement vehicle track cannot renew a
visit for the same arrival. Manual takeover clears pending work. If the final
position is uncertain, verify it before clearing recovery. Route receipts
describe the camera position. Confirmation of the subject in the telephoto
image and delivery to a notification remain separate steps.

## Panorama navigation

Panorama profiles select `source_id`, `composition_id`, `panorama_element_id`, an
explicit `home_target` and a simple `attention_region` polygon in composition
coordinates. The complete event envelope must stay inside the region. Image-only
boxes and legacy preferred destinations are rejected. Resolving through
`cameras.panorama.resolve_target` is read-only and returns a normalized ray bound
to source, composition, element, job and revision.

With following disabled, a panorama command retains the spatial region admitted
for the occurrence. Its provider checks continuing interest and command identity;
new observations do not move that destination. Native prepared references can
shorten the approach, while the shared navigator refines only the final target.
The admitted image describes a region, not current subject visibility. A closed
interest may continue only through its configured hold; expiration stops the
operation and requires a verified stopped control state before ordinary return.
New confirmed occurrences at equal priority can preempt under `newest_confirmed`
without waiting for minimum focus. A new frame never renews occurrence recency.

Loss timing distinguishes `border`, `interior` and `unknown`. Tracking closure
carries `event_end` with the same event identity and elapsed absence. Border loss
means the last extent touched the outer three percent of the original source;
it does not certify that the subject exited. Classification requires a newer
capture from the same source/decoder epoch and the same verified stationary
camera motion epoch. Camera motion, missing geometry and a crop-only boundary
remain unknown. Interior loss does not assert occlusion.

The stationary-event operator preserves this closure provenance; its own evidence
timeout reports unknown loss and the elapsed absence. Attention deducts that
elapsed time and delivery delay from the configured hold. Repeated closure cannot
renew it. Heartbeat expiry similarly consumes the elapsed wait, while profile
minimum/maximum focus and control limits still apply. The request panel exposes
all three times. Unset values inherit the selected profile; explicit values apply
to that operator. Direct operators default to 3/12/8 seconds respectively.

The operator also preserves a subject's image box as `framing_observation` when
its source, capture and image transformation are known. Ground coordinates remain
the region/routing anchor. Status and decision details expose `observed_framing` with
the box in the original source, extent, margin, boundary contact, publication age
and whether it belongs to the selected source. An update without this evidence
clears the current observation. Contact with a crop boundary remains visible even
when the recovered box is inside the original image. This observation does not
certify arrival, subject completeness or association with another lens. A single
subject box is not used as evidence for a world-space group envelope.

For spatial relations, `target_member_role` optionally selects one participant by
the role configured in `required_categories` (for example `person`). The relation
producer preserves the matched participants in `subject.members`, including their
own capture, image transformation and visual pose; stored annotations remain
compact. The request retains the relation's identity, policy and lifecycle, but
uses the selected participant's ground anchor for admission and its body extent
for framing. Unknown, ambiguous, inactive or unqualified participants do not fall
back to the pair center. An image-space relation alone is insufficient for this
mapped request. An older member's valid pose can describe that older observation;
it cannot refresh its age or seed image flow with the group's newer pixels.
Identical framed republications are ignored without extending presence or sampled
continuity. A changed target attributed to the same capture is still rejected.
Leaving the role empty preserves existing event targeting. This selection does
not certify physical tracking.

To continue the same participant after the relation ends, feed both the relation
and the original mapped individual events (before `core.stationary_event`) through
`core.merge_streams` into this request, with `target_member_role` selected and the
profile's `follow_view_updates` enabled. Individual observations cannot start an
interest. They update only an admitted participant with the same event identifier,
source, capture epoch, pipeline and request node; visual freshness, region and
framing checks still apply. Lost identities are not joined by proximity.

Closing the relation records `qualification_closed`; it never marks the person
stationary again. The existing close hold/grace becomes a fixed continuation
window, capped by `max_focus_seconds` from admission. Repeated closes, fresh frames
and reacquisition cannot renew it. Participant attention is capped from admission
even if the relation has not closed or acquisition has not completed. A missing observation still stops following
through the existing stopped-grace path. A participant CLOSE ends continuation;
late updates cannot reopen it. Expiry also applies while acquiring and in the
navigator's target provider. Ordinary preemption and protected recovery remain
unchanged. Storage stays connected to the relation, so walking updates do not
manufacture new stationary-event images.

For `group_event`, an observed union is available only when every declared member
is active and represented once, the world envelope count agrees, and all boxes
have the same source, capture, pixel transform and visual localization. The group
operator preserves each member's image provenance without storing extra pixels.
Framing unions actual member boxes, not the padded display box, and carries
`member_event_ids`; membership changes reset the sampled continuity. Missing,
older, private or incompatible member evidence leaves the group observation
unavailable instead of reducing the membership count. Different frames or
transforms do not enter this synchronous path, which does not certify physical
framing or independent identity.

For asynchronous groups, `group_framing` carries each declared active member's
own capture, image extent and panorama directions. Every member must be available,
bound to the same optical reference and capture epoch; differing crops/resizes
are reconstructed through their own pixel transforms. Conflicting poses for one
capture, missing members and unknown geometry are rejected. The angular center
comes from an envelope of all member corners in a common viewing hemisphere,
without averaging ground anchors into a body target. This is a temporal estimate,
not a simultaneous image box; `estimated_group_framing` reports individual ages
separately from `observed_framing`.

The oldest member controls freshness. New evidence from another member cannot
extend its lifetime, remove it silently, rewind its capture or mutate an accepted
frame. Navigation rechecks every member's age/reference and angular coverage before
following pulses. Missing or expired members use the same stopped-grace/reacquisition
path as lost single-subject framing. Group velocity prediction is disabled because
one updated member is not a new simultaneous group observation. Arrival projects
every member's historical corners into the stopped image and records failures
without dropping members; it does not certify current visibility or association
in a second lens. A group outside one viewing hemisphere is unavailable, and the
current fixed-lens controller cannot make an oversized group fit by changing zoom.
For panorama attention, the pipeline declares expected member identifiers for
`group_event` even before framing is available. An incomplete group remains
unresolved without acquiring control or faulting; a complete fresh update can
start candidate confirmation. Missing metadata, a smaller list or replacement
identifiers cannot downgrade that event into a point request. Newly requested
members remain expected during grace, separately from the last qualified position.
Malformed or absent member declarations mean an unknown group awaiting evidence,
not an anonymous point. No additional user setting is required. Explicit generic
world-point/envelope requests retain their existing pointing behavior; that is not
group-framing acceptance.

Once following has accepted panorama-bound framing, losing that evidence expires
the current observation even if a ground anchor remains available. Acquisition
uses the existing cancellation and verified-Stop path before grace; incomplete
updates cannot extend that grace or reacquire using only the ground point. A fresh
complete observation must pass candidate confirmation again. This also applies
to individual subjects. Events that only supplied ground targets retain their
existing behavior; historical framing retained during grace is not current proof.

Per-event `observed_framing.continuity` counts distinct accepted observations and
their publication-time span. It requires the selected source, publication age at
most one second, no crop boundary contact and a diagnostic margin of five percent
on each side. Missing/rejected evidence, closure, sample/delivery gaps over one
second, or capture/geometry changes interrupt the span. Polling does not extend it;
expired evidence reports zero. Ordinary camera pose changes do not reset it.
This is a sampled box diagnostic, not continuous visibility, a verified identity,
physical exposure timing or a campaign success percentage. It does not change
movement admission or promote a projected box into a new observation.

When visual mapping supplies the same frame's calibrated lens and rotation,
the observation also carries the center and corner directions in panorama space,
bound to mapping revision, source artifact and geometry digest. It uses the
original image transformation and never substitutes current device pose or
projects the subject's upper body onto the ground. Missing or incompatible
geometry leaves the image observation available without panorama directions.
The navigator can aim at this observed center while retaining the ground anchor
for region validation and the returned destination. It checks the exact optical
reference, center/corner support and observation age before navigation and before
subsequent pulses, using the profile's existing following observation timeout.
Frame updates at an unchanged target refresh evidence without requesting another
approach. For fixed-lens navigation, changing only the observed extent also
refreshes evidence without another approach to the same center. Crop contact
remains reported; coalescing commands does not certify coverage or that the subject
fits. Navigation still validates the current reference and corner coverage. A different center
still requires following. Missing, expired or incompatible evidence during framed following stops
that navigation; it never silently switches to aiming at the feet. Return uses
only its own reference and rejects subject framing. These checks do not certify
full subject visibility, group framing or association with another lens.

When a target changes during image matching, the navigator can project its updated
direction through the same fresh, stopped camera pose if held-out localization
quality and capture identity still qualify it. This avoids waiting for the subject
to stop updating. The measurement is labeled `projected_with_same_stopped_frame`;
it is not a new detection in that frame. Invalid or changed camera observations
require reobservation. Navigation reports `target_rebases` and `target_replans`.
Bounded motion prediction can guide corrections from recent directions and
observed cycle timing; arrival still uses the observed target. Synthetic reversals
show a recovery cost, and physical moving-target acceptance remains pending.

`shadow` records decisions with zero motor commands. Optional following
uses fresh `capture_evidence`, stable capture instance/generation and increasing
sequence/publication time to confirm target changes. Minimum dwell, movement
budget, hard timeout and stale timeout remain active. Manual ownership interrupts
preview and requires explicit resumption.

`live_panorama` dispatches `cameras.panorama.navigate_attention` under the existing
attention lease, without a second acquisition or new presets. Zoom stays fixed.
Fresh visual arrival must be within 12 pixels, return within 3 pixels, with
confirmed stop, exact destination/command/lease/fence and matching stable motion
epoch. Cancellation drains navigation before fenced cleanup. Manual takeover
never triggers a return. Interrupted sessions remain faulted until explicit,
qualified recovery; process restart never guesses a movement.

With `follow_view_updates`, `live_panorama` supplies the latest qualified ray to
the visual navigator during an approach. `follow_interval_seconds` limits new
approaches; `follow_observation_timeout_seconds` stops corrections when images
expire. A fresh observation can restart confirmation after temporary loss;
explicit CLOSE and changed capture generations cannot reopen that event.
Higher-priority events cancel and drain the previous approach before taking
control. This is bounded visual feedback, with physical latency dependent on
capture, localization and the device's observed response.

Serial panorama attention operations may reuse protocol discovery for up to
30 seconds under the same lease, fence, source, mapping and geometry revision.
Only a successfully stopped and closed operation supplies this metadata. Each
operation still refreshes pose and native automation, checks current configuration
and ownership, and obtains a new stopped image. The original discovery age is
preserved across reuse; failures discard the entry. No control lease, capture
consumer, image or Stop receipt is copied. `discovery_reused` in the navigation
trace identifies the optimization; it does not certify a physical latency gain.
Successful stopped operations can retain their measured local motor response in
memory for up to five minutes, bound to the exact optical identity and panorama
revision. Fresh localization invalidates an axis response beyond 15 degrees of
view change. Reuse never substitutes for fresh arrival evidence, extends its own
expiry, or survives a process restart. Uncertain stop or navigation failures
discard it; observation expiry does not qualify a new response.

If a navigator reports observation expiry after a newer qualified observation
has arrived, confirmed Stop permits that observation to re-enter candidate
confirmation. It is not a verified arrival. Freshness, admission lifetime and
movement limits still apply; expired or invalid observations remain in grace.

Software tests do not qualify hardware. Live attention requires an exact private
qualification record for the mapping revision, source identity, composition,
source artifact and geometry, with independently verified arrival and return.
An explicitly requested
`POST /api/cameras/cameras/{camera_id}/panorama/{job_id}/qualify-attention`,
with `revision`, `home` and a distinct `target` in world coordinates, performs a
supervised home→target→home trip. Only observed movement, arrival within 12
pixels, home/return within 3 pixels and confirmed Stop can produce the record.
Failure or cancellation removes qualification. Reads never qualify a device.
Qualification of one source does not certify a second zoom lens or moving-target
performance; both need observed image evidence.

Settings > PTZ Attention creates panorama profiles by default. Previous view
profiles and direct operator configurations remain available for explicit review.
Migrating a profile clears old destination choices in the editor; source mapping,
region and return must be selected and saved. Existing data is not inferred or
rewritten during reads. SQLite retains profiles, decisions, sessions and recovery
markers; runtime events remain in memory.

Decision timing distinguishes event observation age (`event_to_decision_ms`, a
wall-clock age of the latest intent) from elapsed controller time. It is not
detector processing time or camera exposure latency. `candidate_elapsed_ms`
starts when a valid candidate request enters the controller and survives UPDATE
and reconfirmation; it includes resolution, selection waits and arbitration after
the device lock is acquired. It does not include time waiting for that lock.
`candidate_confirm_seconds` reports the configured confirmation wait, not a
measured duration to subtract from that total. A fresh candidate after observation
expiry starts a new interval. `command_elapsed_ms` starts at navigation dispatch,
after lease acquisition, and includes preparation and verification, not just motor
travel. These elapsed intervals use the controller's monotonic clock.

Only verified arrival produces `candidate_to_arrival_ms` and
`command_to_arrival_ms`; repeated arrivals for an existing candidate retain its
original candidate interval. Fault decisions retain the interrupted command's
identifier and event key and never imply arrival. Shadow decisions have no physical
arrival metrics. Missing or interrupted acquisitions must remain failures or
incomplete samples in an evaluation, never be dropped from the denominator.

The existing session journal retains the mode, source, panorama binding, initial
capture evidence and command identifier. Verified focus stores its decision
identifier and timing before the session ends. `arrival_verified` describes event
acquisition; `return_verified` is separate and requires a confirmed physical
return. Shadow never sets either flag. Ending a session merges evidence instead
of discarding it, so pause, preemption, fault and shutdown remain evaluable.
`session_elapsed_ms` includes holding and cleanup; it is not acquisition latency.
Decisions and sessions identify their controller monotonic `clock_scope`.
On restart, open sessions retain their last evidence and end as
`process_restarted`; no elapsed duration is invented across clock scopes. The
physical recovery requirement is immutable through diagnostic updates. These
records do not establish camera exposure time or independently certify tracking.

### Bounded campaigns

Pausing a live excursion stops and releases control but does not certify a
return home. The existing recovery requirement is persisted before closing the
session and prevents resume until an explicit return is verified. A previous
successful return cannot cover a subsequent excursion. Pausing at an already
verified home position or in shadow mode creates no new recovery requirement.

Profiles may set `campaign_ends_at` to a finite positive Unix timestamp, also
editable as a local date and time in the policy form. Omitting it retains the
existing continuous profile behavior. The end time is persisted; a monotonic
budget within the running controller prevents clock rollback, UPDATE or pause
from extending that campaign. Each physical acquisition passes its remaining
budget as `maximum_duration_s` to the camera control service. The camera lease
watchdog enforces that ceiling independently of attention ticks or browser polls.

On expiry the profile is persisted as paused before cleanup, new attention is
rejected, and Stop/release is attempted. An unconfirmed position or cleanup keeps
the durable recovery requirement. Resume is refused after expiry, including
after restart. A deadline does not prove arrival, Stop or return and does not
retroactively cancel a command already transmitted. Restart has no trustworthy
cross-process elapsed-time measurement; the persisted end uses civil time and
existing physical recovery guards remain mandatory.

The explicit **Return home** action remains available for recovery after expiry.
It receives a separate lease budget of `settle_timeout_seconds`; it does not
resume the campaign or accept targets. Repeated requests while returning reuse
that attempt and cannot extend its budget. **Stop return** interrupts it while
preserving the unconfirmed return. After verified recovery, edit the campaign
end before resuming. This is a user command, not an automatic post-deadline return.
Only the authorized return API opts into `allow_expired_recovery`; internal
pipeline interlocks use the default refusal after expiry.

The controller reserves `settle_timeout_seconds` plus one controller tick before
the end for return. It pauses new attention and resumes observation of an existing
return without restarting it, or begins a qualified return when focus was active.
An idle campaign closes without moving; a delayed acquisition cannot start focus
inside that reserved window. Late events leave the return state intact. This
uses the configured operation budget, not a claim that hardware can meet it;
the hard limit wins if return is still pending. Qualification of device-side motion timeout
and real Stop/return is still required: process loss or an event-loop stall cannot
be covered by an in-process watchdog alone.

## Equal-priority occurrences

New profiles prefer the newest confirmed equal-priority interest (`equal_priority_policy=newest_confirmed`). An existing explicit `keep_current` choice remains unchanged. The `newest_confirmed` policy prefers the most recently admitted distinct occurrence, using the controller's monotonic clock. Updates, view changes and reacquisition of the same retained event key do not make that occurrence newer. Confirmation may restart independently after a view change or reacquisition.

A newer equal-priority occurrence takes over after candidate confirmation without waiting for minimum focus. Confirmation is also required when replacing a closed interest in the same view. Higher numeric priority still wins under the existing preemption rules. Same-view coalescing avoids an unnecessary movement; live handoffs retain Stop, ownership, freshness and movement-budget checks. During panorama movement, cancellation invalidates the old command immediately. New occurrences remain admissible while its mandatory Stop completes; only the current eligible winner is dispatched after verified ownership and stability. An uncertain Stop blocks dispatch, and a late old result cannot restore arrival. The policy also applies during grace; it does not classify a loss as occlusion or extend the validity of a stale target.

Recency is local admission order, not a camera timestamp or proof of physical arrival. New frame updates cannot continually steal focus; already-confirmed candidates are preferred over unconfirmed arrivals within the highest priority. Storage limits and event pruning still apply. Physical tracking and framing require their own acceptance evidence.
