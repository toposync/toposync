"""Observed parking episodes. All candidates in a decision share one physical capture."""

from __future__ import annotations

import hashlib
import math
from collections import Counter, deque
from dataclasses import dataclass, field, replace
from statistics import median

from ..pipelines.operators import _bbox_iou01
from ..visit_lifecycle import Visit
from ..visit_recovery import observed_box, previous_segment
from .mapped_detection import MappedDetection
from .panorama_mapping import panorama_pixel_to_ray
from .parking_continuity import VehicleReference
from .parking_footprint import ParkingFootprint, vehicle_shape


def base(box):
    return (box[0] + box[2]) / 2, box[3]


def _distance(a, b, aspect):
    return math.hypot((a[0] - b[0]) * aspect, a[1] - b[1])


def _vehicle_measurement(packet):
    """A tracker can keep moving its estimate after the camera has stopped."""
    shape, measured = vehicle_shape(packet)
    if not measured:
        return observed_box(packet), False
    if shape is None:
        return None, True
    polygon, _, _ = shape
    left, top = polygon.min(axis=0)
    right, bottom = polygon.max(axis=0)
    if left >= right or top >= bottom:
        return None, True
    return tuple(map(float, (left, top, right, bottom))), True


def _maneuver(boxes):
    """Require two translations of both edges. A door opening changes just one edge."""
    if len(boxes) < 3 or _bbox_iou01(boxes[0], boxes[-1]) >= .70:
        return False
    start, middle, end = boxes[0], boxes[len(boxes) // 2], boxes[-1]
    return any(all(min(sign * (middle[i] - start[i]), sign * (end[i] - middle[i])) > .008
                   for i in (axis, axis + 2)) for axis in (0, 1) for sign in (-1, 1))


def _center(box):
    return base(box)[0], (box[1] + box[3]) / 2


def _stationary(anchor, current, aspect):
    return (_bbox_iou01(anchor, current) >= .70
            and _distance(_center(anchor), _center(current), aspect) <= .016)


def _share_space(first, second):
    """Each measured body must still cover the centre of the other."""
    for box, other in ((first, second), (second, first)):
        x, y = _center(other)
        if not (box[0] <= x <= box[2] and box[1] <= y <= box[3]):
            return False
    return True


def _relation(box, vehicle, aspect):
    x, foot = base(box)
    left, top, right, bottom = vehicle
    height, width = bottom - top, right - left
    visible = foot - box[1]
    if left <= box[0] and box[2] <= right and top <= box[1] and foot <= bottom:
        # The rectangles alone cannot distinguish an occupant from a person
        # standing in front of the vehicle. Keep the ambiguity observable.
        return "contained"
    if box[1] < top and left + .10 * width <= x <= right - .10 * width:
        if (abs(foot - top) <= .10 * height and visible <= .45 * height
                or left + .10 * width <= box[0] and box[2] <= right - .10 * width
                and top < foot <= top + .40 * height and visible <= .65 * height):
            return "roof"
    if (max(left - x, 0, x - right) * aspect <= max(.36 * visible, .18 * width * aspect)
            and abs(foot - bottom) <= max(.48 * height, .30 * visible)):
        return "near"
    return None


@dataclass(frozen=True, slots=True)
class Position:
    area: int
    base: tuple[float, float]
    error_pixels: int
    world: MappedDetection | None
    area_revision: str = ""
    error_radians: float | None = None
    maximum_base_angle_radians: float | None = None
    boundary_revision: str | None = None

    def compatible_area(self, other):
        if self.area == other.area:
            return self.area_revision == other.area_revision
        # A confirmed street footprint may straddle exactly one primary region.
        # geometry_key binds the region to its source and panorama revision.
        return bool(self.area_revision and other.area_revision and (
            self.boundary_revision == other.area_revision or other.boundary_revision == self.area_revision))

    @property
    def recoverable(self):
        return self.world is not None or bool(
            self.area_revision and self.error_radians is not None and self.maximum_base_angle_radians
            and 0 <= self.error_radians < self.maximum_base_angle_radians
        )

    def comparison(self, other):
        """None means an angular uncertainty band touches the admissible boundary."""
        if other is None or not self.compatible_area(other) or not self.recoverable:
            return False
        if self.world is not None or other.world is not None:
            if self.world is None or other.world is None:
                return False
            dx = abs(self.base[0] - other.base[0])
            return (math.hypot(min(dx, 1 - dx) * 2, self.base[1] - other.base[1]) <= .008
                    and math.hypot(self.world.x - other.world.x, self.world.z - other.world.z) <= .60)
        if not other.recoverable:
            return None
        limit = min(self.maximum_base_angle_radians, other.maximum_base_angle_radians)
        distance = math.dist(panorama_pixel_to_ray(*self.base), panorama_pixel_to_ray(*other.base))
        angle = 2 * math.asin(min(1, distance / 2))
        uncertainty = self.error_radians + other.error_radians
        if angle - uncertainty > limit:
            return False
        return True if angle + uncertainty <= limit else None

    def matches(self, other):
        return self.comparison(other) is True


@dataclass(slots=True)
class Occupancy:
    id: str
    position: Position | None
    stopped_at: float
    arrival: bool
    observed: float = 0
    footprint: ParkingFootprint | None = None
    resumptions: int = 0
    position_at: float = -math.inf
    position_seen: float = -math.inf
    confirmed_in_view: bool = False
    arrival_selected: bool = False

    @property
    def calibrated(self):
        return self.position is not None and self.position.recoverable

    def resumed(self, observed):
        # A person can qualify before the longer solo stop. Preview the same
        # clock without committing the car or renewing its arrival deadline.
        return replace(self, observed=self.observed + observed, resumptions=self.resumptions + 1,
                       arrival=self.arrival and self.calibrated)

    def comparison(self, position, footprint):
        # Never replace an explicit calibration or its uncertainty veto with an estimate.
        if self.calibrated:
            return self.position.comparison(position)
        if self.footprint is None or any(point and point.maximum_base_angle_radians is not None
                                         for point in (self.position, position)):
            return False
        if self.position and position and not self.position.compatible_area(position):
            return False
        return self.footprint.comparison(footprint)


@dataclass(slots=True)
class Stop(Visit):
    detached: bool = False
    same_view: bool = True
    retry_pending: bool = False
    boxes: deque = field(default_factory=lambda: deque(maxlen=5))
    motion: deque = field(default_factory=lambda: deque(maxlen=16))
    anchor: tuple | None = None
    occupation: Occupancy | None = None
    prior: Occupancy | None = None
    maneuver: bool = False
    measured_motion: bool = False
    reference: VehicleReference | None = None
    parked_origin: tuple[tuple, Position] | None = None
    confirming_area: bool = False
    previous_area: int | None = None

    def confirm_area(self, position, reason):
        """After a disputed edge, require two consecutive measurements of the same area."""
        area = position.area if position is not None else None
        if reason == "area_boundary":
            self.confirming_area = True
        elif area is not None and area == self.previous_area:
            self.confirming_area = False
        self.previous_area = area
        return area is not None and not self.confirming_area

    def same_stationary_vehicle(self, track, footprint, measurement, aspect):
        box, measured = measurement
        original = self.occupation.footprint
        return (self.occupation.confirmed_in_view and not self.occupation.calibrated
                and original is not None and original.direct and footprint is not None and footprint.direct
                and original.reference[:2] == footprint.reference[:2]
                and self.last_packet is not None and self.last_packet.payload["tracklet_id"] == track
                and measured and box is not None and _stationary(self.anchor, box, aspect))

    def can_resume_arrival(self, packet, footprint, measurements, aspect):
        track = packet.payload["tracklet_id"]
        if (not self.confirming_area or not self.occupation.arrival or self.occupation.arrival_selected
                or not self.same_stationary_vehicle(track, footprint, measurements[track], aspect)
                or any(box is None or _share_space(self.anchor, box)
                       for key, (box, _) in measurements.items() if key != track)):
            return False
        previous = self.last_packet.payload
        before = previous.get("pan_tilt_zoom_state") or {}
        after = packet.payload.get("pan_tilt_zoom_state") or {}
        return (bool(previous.get("event_id")) and previous["event_id"] == packet.payload.get("event_id")
                and type(before.get("motion_epoch")) is int and type(after.get("motion_epoch")) is int
                and before["motion_epoch"] == after["motion_epoch"]
                and all(pose.get("geometry_safe") is True and pose.get("motion_state") == "stable"
                        for pose in (before, after)))

    def vacancy_uncertain(self, rejected_footprints, timestamp, now):
        """A weak measurement can contradict vacancy, never confirm occupancy."""
        if (not self.same_view or not self.opened or not self.last_packet
                or max(timestamp - self.last_timestamp, now - self.last_seen) > self.evidence_timeout_seconds):
            return False
        previous = self.occupation.footprint
        current = rejected_footprints.get(self.last_packet.payload["tracklet_id"])
        return bool(previous and current and previous.direct and current.direct
                    and previous.reference[:2] == current.reference[:2]
                    and previous.reference[2] < current.reference[2] and previous.comparison(current) is True)

    def record(self, packet, position, timestamp, seen, aspect, prior, footprint, *,
               measurement, image, resume_maneuver):
        box, measured = measurement
        decision = None
        comparable = box is not None and measured == self.measured_motion
        if not comparable:
            # A gap or a switch of coordinate evidence cannot witness a translation.
            self.motion.clear()
            self.maneuver = False
            self.parked_origin = None
        elif self.occupation and self.opened:
            self.motion.clear()
            self.motion.append(self.anchor)
            self.maneuver = False
        self.measured_motion = measured
        completed_maneuver = False
        if box is not None:
            self.motion.append(box)
            completed_maneuver = not self.maneuver and _maneuver(self.motion)
            self.maneuver |= completed_maneuver
        else:
            box = observed_box(packet)
        # A short final step can prove translation across the whole window
        # without leaving the last anchor. Start the full stop at that step.
        new_arrival = completed_maneuver and self.prior is None and prior is None
        moved = self.occupation and not _stationary(self.anchor, box, aspect)
        if (moved and not new_arrival and self.opened and self.reference and measured
                and measurement[0] is not None and self.reference.stationary(image, self.anchor, box, aspect)):
            moved = False
            decision = "stationary_body"
        if self.occupation and (new_arrival or moved):
            if self.opened and measured and comparable and self.occupation.position is not None:
                self.parked_origin = self.anchor, self.occupation.position
            decision = "maneuver" if new_arrival else "box_displaced"
            self.reference = None
            self.close("stop_ended")
            self.boxes.clear()
            self.occupation = None
        if self.parked_origin and not _share_space(self.parked_origin[0], box):
            self.parked_origin = None
        if self.occupation is None:
            if resume_maneuver and prior is None:
                self.maneuver = True
                decision = resume_maneuver
            self.anchor = box
            self.prior = prior
            evidence = packet.payload["capture_evidence"]
            origin = (packet.payload["camera_id"], packet.payload["source"]["source_id"], packet.payload["tracklet_id"],
                      evidence["capture_instance"], evidence["generation"], evidence["sequence"])
            identifier = hashlib.sha256(repr(origin).encode()).hexdigest()[:32]
            self.occupation = Occupancy(identifier, position, timestamp, self.maneuver and prior is None)
        interval = timestamp - self.last_timestamp if self.inside else 0
        self.boxes.append(box)
        self.observe(packet, inside=True, timestamp=timestamp, seen=seen)
        # A pause while pulling out can satisfy the same timing as a new arrival.
        # Keep the new stop for people, without rearming the vehicle in its own space.
        if self.opened and self.parked_origin:
            previous = self.parked_origin[1]
            self.parked_origin = None
            if (self.occupation.arrival and position and previous.area == position.area
                    and previous.area_revision == position.area_revision):
                self.occupation.arrival = False
                decision = "same_space_reposition"
        # A visually rescued box must never move the reference or the geometric anchor.
        if self.opened and decision != "stationary_body":
            self.reference = (VehicleReference.create(image, box)
                              if image is not None and measured and measurement[0] is not None else None)
        self.occupation.observed += interval
        if self.prior is not None:
            if self.prior is not prior or self.maneuver:
                self.prior = None
            elif self.opened:
                self.occupation, self.prior = self.prior.resumed(self.occupation.observed), None
                decision = "occupation_resumed"
        # Last known position is for reconnection only. A candidate always takes
        # its authority from the current frame, even when the occupation persists.
        if position is not None:
            self.occupation.position = position
        # A relative observation may recover the clock but never displace a
        # directly measured anchor or renew that anchor's retention window.
        refresh = (footprint is not None and not self.occupation.calibrated
                   and (footprint.direct or self.occupation.footprint is None))
        if refresh:
            self.occupation.footprint = footprint
        if self.opened:
            self.occupation.confirmed_in_view = True
        if position is not None or refresh:
            self.occupation.position_at, self.occupation.position_seen = timestamp, seen
        return decision


@dataclass(slots=True)
class Presence:
    started: float
    samples: deque = field(default_factory=lambda: deque(maxlen=256))

    @property
    def interior(self):
        box = self.samples[-1][1]
        return min(box[0], box[1], 1 - box[2], 1 - box[3]) > .03

    def eligible(self, packet, timestamp, aspect, partial, seconds):
        box = observed_box(packet)
        self.samples.append((timestamp, box, packet.payload["subject"]["confidence"]))
        # Keep the shortest suffix satisfying both gates. At one frame per
        # second, a two-second window alone would never retain four observations.
        minimum_samples = 4
        while len(self.samples) > minimum_samples and timestamp - self.samples[1][0] >= seconds:
            self.samples.popleft()
        duration = timestamp - self.samples[0][0]
        if len(self.samples) < minimum_samples or duration < seconds:
            return False
        # A fixed object above a roof can persist through the whole window
        # and cross the confidence threshold in a single frame.
        if partial and sum(score >= .60 for _, _, score in self.samples) < 2:
            return False
        height = median(item[3] - item[1] for _, item, _ in self.samples)
        origin = base(self.samples[0][1])
        return all(_distance(base(item), origin, aspect) <= .28 * height * duration for _, item, _ in self.samples)


@dataclass(frozen=True, slots=True)
class Candidate:
    occupation: Occupancy
    vehicle: str
    person: str | None
    observed_seconds: float
    position: Position | None

    @property
    def kind(self):
        return "person_near_car" if self.person else "car_arrival"

    @property
    def key(self):
        # A changed area changes the consumer's event policy, not the occupation.
        return self.occupation.id, self.person or "", self.position.area if self.position else None


class ParkingScene:
    """A confirmed occupation may survive a view change. Its authorization never does."""

    def __init__(self, config):
        self.config = config
        self.stops = {}
        self.retained = {}
        self.transitions = []
        self.lost_occupations = []
        self.people = {}
        self.confirmations = {}
        self.winner = None
        self.reasons = {}
        self.candidates = []
        self.missing = {}
        self.reappearances = []

    def _detach(self, key, stop, focused_occupation=None):
        # A person can establish the focus before the longer solo-stop interval.
        if ((stop.opened or stop.occupation.id == focused_occupation)
                and (stop.occupation.calibrated or stop.occupation.footprint)):
            stop.reference = None
            stop.detached = True
            # A restarted tracker may recycle the same local number for a different vehicle.
            self.retained[(*key[:2], stop.occupation.id)] = stop
            if len(self.retained) > 128:
                self.retained.pop(next(iter(self.retained)))

    def interrupt(self, *, same_map, view_changed=False, unverified=False, focused_occupation=None):
        if same_map:
            for key, stop in self.stops.items():
                self._detach(key, stop, focused_occupation)
            if view_changed or unverified:
                for stop in self.retained.values():
                    stop.same_view = False
                    if view_changed:
                        stop.occupation.confirmed_in_view = False
        else:
            self.retained.clear()
        self.stops.clear()
        self.people.clear()
        self.confirmations.clear()
        self.candidates.clear()
        self.missing.clear()
        self.reappearances.clear()
        self.lost_occupations.clear()
        self.winner = None

    def hold_arrival(self, occupancy_id):
        """The original event can still update. Do not arm another arrival on return."""
        for stop in (*self.stops.values(), *self.retained.values()):
            if stop.occupation.id == occupancy_id:
                stop.occupation.arrival = False

    def _lose_occupation(self, key, reason, matches=()):
        stop = self.retained.pop(key)
        self.lost_occupations.append({
            "occupancy_id": stop.occupation.id,
            "vehicle": stop.last_packet.payload["tracklet_id"] if stop.last_packet else None,
            "reason": reason,
            "matches": list(matches),
        })

    def _recover(self, cars, positions, footprints, timestamp, now, visible, measurements, aspect):
        # Resolve against the complete cohort, before mutating any previous association.
        for key, stop in list(self.retained.items()):
            occupation = stop.occupation
            if max(timestamp - occupation.position_at, now - occupation.position_seen) > self.config.retention_seconds:
                self._lose_occupation(key, "expired")
        matches = {key: {track: match for track in cars
                         if (match := stop.occupation.comparison(positions.get(track), footprints.get(track))) is not False}
                   for key, stop in self.retained.items()}
        count = Counter(track for tracks in matches.values() for track in tracks)
        recovered = {}
        for key, tracks in matches.items():
            previous = self.retained[key]
            if not tracks:
                if previous.retry_pending or previous.occupation.id in visible:
                    self._lose_occupation(key, "visible_without_match")
                continue
            current = next(iter(tracks))
            if len(tracks) > 1 or count[current] > 1:
                self._lose_occupation(key, "ambiguous", tracks)
                continue
            packet = cars[current]
            if previous.retry_pending or tracks[current] is not True:
                track_key = key[:2] + (current,)
                provisional = self.stops.get(track_key)
                compatible = not previous.occupation.arrival and previous.same_stationary_vehicle(
                    current, footprints.get(current), measurements[current], aspect)
                if compatible and not previous.retry_pending and not provisional:
                    previous.retry_pending = True
                    continue
                # Only a unique strong measurement immediately afterwards can
                # start a fresh stop. Discard the provisional frame's time.
                if (not compatible or tracks[current] is not True or not provisional or provisional.maneuver
                        or not _stationary(provisional.anchor, measurements[current][0], aspect)):
                    self._lose_occupation(key, "uncertain", tracks)
                    continue
                previous.retry_pending = False
                self.stops.pop(track_key)
            if previous.same_view and previous.occupation.calibrated:
                # Same-view identity also requires a unique stationary overlap.
                linked = previous_segment({key: previous}, key[:2] + (current,), packet, timestamp, now)
                if not linked:
                    self._lose_occupation(key, "stationary_overlap_unconfirmed", tracks)
                    continue
            recovered[current] = previous.occupation
        return recovered

    def _compare_gaps(self, present, people, timestamp):
        """Report returns on the same track only; this never supplies evidence or identity."""
        windows = (12, 30, 60, 120)
        self.reappearances = []
        for key, history in self.people.items():
            if key[0] in people:
                continue
            if history.interior:
                self.missing[key] = history.samples[-1][0]
        for key, last in list(self.missing.items()):
            elapsed = timestamp - last
            if key[0] not in people and elapsed <= windows[-1]:
                continue
            self.missing.pop(key)
            if key in present and present[key].interior and 0 < elapsed <= windows[-1]:
                self.reappearances.append({"tracklet_id": key[0], "occupancy_id": key[1],
                    "unobserved_seconds": elapsed, "matching_windows": [s for s in windows if elapsed <= s]})
        while len(self.missing) > 128:
            self.missing.pop(next(iter(self.missing)))

    def observe(self, cars, people, positions, *, timestamp, now, aspect, visible, cycles, area_reasons=None,
                footprints=None, focus=None, image=None, pose=None, maneuver_evidence=None):
        self.reasons = {}
        self.transitions = []
        self.lost_occupations = []
        measurements = {key: _vehicle_measurement(packet) for key, packet in cars.items()}
        resumed = {}
        if maneuver_evidence:
            timeout = min(2 * self.config.evidence_timeout_seconds, self.config.stop_seconds)
            resumed = maneuver_evidence.matches(cars, measurements, pose, timestamp, now, timeout)
        for key, stop in list(self.stops.items()):
            if (key[-1] not in cars or max(timestamp - stop.last_timestamp, now - stop.last_seen)
                    > self.config.evidence_timeout_seconds):
                self._detach(key, self.stops.pop(key))
        footprints = footprints or {}
        recovered = self._recover(cars, positions, footprints, timestamp, now, visible, measurements, aspect)
        candidates, vehicles, present = [], {}, {}
        event_positions = {}
        area_reasons = area_reasons if area_reasons is not None else {}
        for track, packet in cars.items():
            key = (packet.payload["camera_id"], packet.payload["source"]["source_id"], track)
            prior = recovered.get(track)
            provisional = self.stops.get(key)
            # A first image without area support cannot consume the later match.
            # Start the confirmation window with the first unambiguous measurement.
            if (not provisional or prior and focus and focus[0] == prior.id and not provisional.prior
                    and provisional.occupation.position is None and not provisional.maneuver
                    and not provisional.occupation.resumptions):
                self.stops[key] = Stop("presence", self.config.stop_seconds,
                                       self.config.evidence_timeout_seconds, self.config.retention_seconds)
            stop = vehicles[track] = self.stops[key]
            position = positions.get(track)
            previous = stop.occupation
            reason = stop.record(packet, position, timestamp, now, aspect, prior, footprints.get(track),
                                 measurement=measurements[track], image=image, resume_maneuver=resumed.get(track))
            if reason:
                self.transitions.append({"vehicle": track, "reason": reason,
                                         "previous_occupancy_id": previous.id if previous else None,
                                         "occupancy_id": stop.occupation.id,
                                         "observed_seconds": stop.occupation.observed})
            if prior and not stop.prior:
                detached = self.retained.pop((*key[:2], prior.id))
                # Only a still-unpublished approach may survive a boundary and a full new stop.
                # The same measured vehicle must also pass fresh area confirmation below.
                if reason == "occupation_resumed" and detached.can_resume_arrival(
                        packet, footprints.get(track), measurements, aspect):
                    stop.occupation.arrival = True
                    stop.confirming_area = True
            # A fresh position can establish continuity before it can authorize a new focus.
            if self.config.optical_point and not stop.confirm_area(position, area_reasons.get(track)):
                if position is not None:
                    area_reasons[track] = "confirming_area"
                position = None
            event_positions[track] = position
            current = stop.occupation
            # A revalidated footprint alone can update an existing focus only.
            if (stop.opened and (current.arrival or focus == (current.id, "car_arrival"))
                    and timestamp < current.stopped_at + self.config.arrival_seconds):
                candidates.append(Candidate(current, track, None, current.observed, position))
            else:
                self.reasons[track] = ("confirming_stop" if not stop.opened else
                                       "expired" if current.arrival else "inventory")

        for track, packet in people.items():
            x, foot = base(observed_box(packet))
            if any(left <= x <= right and top <= foot <= bottom + .25 * (bottom - top)
                   for left, top, right, bottom in cycles):
                self.reasons[track] = "possible_rider"
                continue
            # Use the same current vehicle measurement for proximity, roof and overlap.
            relations = {car: _relation(observed_box(packet), stop.boxes[-1], aspect)
                         for car, stop in vehicles.items()}
            # When a roof hides the feet, the bottom of the box cannot locate
            # the person beside a different car. A second roof or overlap still vetoes.
            if "contained" in relations.values():
                self.reasons[track] = "vehicle_overlap_unconfirmed"
                continue
            relation = "roof" if "roof" in relations.values() else "near"
            related = [car for car, value in relations.items() if value == relation]
            if len(related) != 1:
                self.reasons[track] = "association_unconfirmed"
                continue
            car = related[0]
            stop = vehicles[car]
            # Apply the same fresh person and stationary-car window to a new
            # and a reidentified vehicle. Only the current area can authorize it.
            key = (track, (stop.prior or stop.occupation).id, relations[car])
            history = present[key] = self.people.get(key) or Presence(timestamp)
            if not history.eligible(packet, timestamp, aspect, relations[car] == "roof", self.config.person_seconds):
                self.reasons[track] = "presence_unconfirmed"
                continue
            ready = (not stop.prior or (not focus and stop.prior.confirmed_in_view
                                        and car in footprints and footprints[car].direct))
            if ready and timestamp - stop.started_at >= self.config.person_seconds:
                occupation = stop.prior.resumed(stop.occupation.observed) if stop.prior else stop.occupation
                candidates.append(Candidate(occupation, car, track, timestamp - history.started, event_positions[car]))
            else:
                self.reasons[track] = "stop_unconfirmed"
        self._compare_gaps(present, people, timestamp)
        self.people = present
        self.candidates = candidates
        eligible = [item for item in candidates if item.position is not None]
        self.confirmations = {item.key: self.confirmations.get(item.key, timestamp) for item in eligible}

        def order(item):
            return (-self.config.priority(item.position.area, item.kind), item.key != self.winner,
                    self.confirmations[item.key], item.key)
        winner = min(eligible, key=order, default=None)
        self.winner = winner.key if winner else None
        if winner and winner.kind == "car_arrival":
            winner.occupation.arrival_selected = True
        for item in candidates:
            if item.position is None:
                self.reasons[item.person or item.vehicle] = area_reasons.get(item.vehicle, "area_unconfirmed")
            elif item is not winner:
                self.reasons[item.person or item.vehicle] = "lower_precedence"
        return winner
