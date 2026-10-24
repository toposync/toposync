"""Short-lived direction derivative for one already-associated attention target."""

from collections import deque
import math

import numpy as np


class TargetMotion:
    def __init__(self):
        # Keep the one-second horizon across sparse publications, with bounded memory.
        self.samples = deque(maxlen=64)
        self.identity = None
        self.updates = []

    def _record_update(self, reason, now, sequence, timestamp, previous):
        # Record transitions, not polls; missing evidence never becomes a valid sample.
        timestamp = timestamp if type(timestamp) in (int, float) and math.isfinite(timestamp) else None
        now = now if type(now) in (int, float) and math.isfinite(now) else None
        self.updates.append({"reason": reason, "observed_monotonic": now,
            "sequence": sequence if type(sequence) is int else None,
            "published_monotonic": timestamp,
            "observation_age_seconds": now - timestamp if now is not None and timestamp is not None else None,
            "previous_count": previous[0], "previous_sequence": previous[1],
            "publication_interval_seconds": timestamp - previous[2]
                if timestamp is not None and previous[2] is not None else None,
            "sample_count": len(self.samples),
            "capture_instance": self.identity[1] if self.identity else None,
            "generation": self.identity[2] if self.identity else None})
        del self.updates[:-64]

    def observe(self, observation, ray, now):
        previous_state = (len(self.samples), self.samples[-1][0] if self.samples else None,
                          self.samples[-1][1] if self.samples else None)
        sequence = timestamp = None
        reason = "invalid_observation"
        try:
            identity = (tuple(observation["scope"]), observation["capture_instance"], observation["generation"])
            sequence, timestamp = observation["sequence"], observation["observed_monotonic"]
            direction = np.asarray(ray, dtype=float)
            if (len(identity[0]) != 6 or any(not isinstance(identity[0][index], str) or not identity[0][index]
                    for index in (0, 1, 2, 4, 5)) or type(identity[0][3]) is not int or identity[0][3] < 1
                    or not isinstance(identity[1], str) or not identity[1]
                    or type(identity[2]) is not int or identity[2] < 0
                    or type(sequence) is not int or sequence < 1
                    or type(timestamp) not in (int, float) or not math.isfinite(timestamp)
                    or not math.isfinite(now) or now < timestamp
                    or direction.shape != (3,) or not np.isfinite(direction).all()
                    or abs(np.linalg.norm(direction) - 1) > 1e-6):
                raise ValueError("unqualified target sample")
            if self.samples and identity == self.identity:
                previous = self.samples[-1]
                if sequence == previous[0] and timestamp == previous[1] and np.array_equal(direction, previous[2]):
                    # Polling cannot erase history; predict still refuses expired observations.
                    return
            if now - timestamp > 1:
                reason = "observation_expired"
                raise ValueError("expired target sample")
        except (KeyError, TypeError, ValueError):
            self.samples.clear()
            self.identity = None
            self._record_update(reason, now, sequence, timestamp, previous_state)
            return
        reason = "accepted"
        if identity != self.identity:
            reason = "identity_changed" if self.identity is not None else "started"
            self.samples.clear()
            self.identity = identity
        if self.samples:
            previous = self.samples[-1]
            if sequence <= previous[0] or timestamp <= previous[1]:
                self.samples.clear()
                self._record_update("out_of_order", now, sequence, timestamp, previous_state)
                return
            if timestamp - previous[1] > 1:
                reason = "observation_gap"
                self.samples.clear()
        self.samples.append((sequence, timestamp, direction.copy()))
        while len(self.samples) > 3 and self.samples[1][1] <= timestamp - 1:
            self.samples.popleft()
        self._record_update(reason, now, sequence, timestamp, previous_state)

    def predict_rate(self, now):
        """Project over observed target cadence solely to estimate its rate.

        This is not a prediction for a requested motor/pose cycle. Keep that
        arrival contract in predict(), including refusal beyond the history.
        """
        if len(self.samples) < 3:
            return None
        first, middle, last = list(self.samples)[-3:]
        available = min(1., last[1] - self.samples[0][1]) - (now - last[1])
        return self.predict(now, min(.1, last[1] - middle[1], available))

    def predict(self, now, cycle_seconds):
        if len(self.samples) < 3 or not math.isfinite(cycle_seconds) or cycle_seconds <= 0:
            return None
        first, middle, last = list(self.samples)[-3:]
        age = now - last[1]
        # shortcut: last-cycle timing omits latency variance; qualify a timing envelope before physical acceptance.
        horizon = age + cycle_seconds
        if not 0 <= age <= 1 or not 0 < horizon <= min(1., last[1] - self.samples[0][1]):
            return None
        previous = (middle[2] - first[2]) / (middle[1] - first[1])
        current = (last[2] - middle[2]) / (last[1] - middle[1])
        if current @ previous <= 0 or np.linalg.norm(current) < 1e-8:
            return None
        oldest = self.samples[0]
        recent_span = last[1] - first[1]
        extends_history = horizon > recent_span and not math.isclose(horizon, recent_span, rel_tol=0., abs_tol=1e-9)
        historical = (last[2] - oldest[2]) / (last[1] - oldest[1]) if extends_history else previous
        if current @ historical <= 0:
            return None
        projected = [last[2] + horizon * velocity for velocity in (current, previous, historical)]
        if any(not np.isfinite(value).all() or np.linalg.norm(value) < 1e-8 for value in projected):
            return None
        return {"ray": (projected[0] / np.linalg.norm(projected[0])).tolist(),
            "comparison_ray": (projected[1] / np.linalg.norm(projected[1])).tolist(),
            "history_ray": (projected[2] / np.linalg.norm(projected[2])).tolist(),
            "observed_start_ray": first[2].tolist(), "observed_end_ray": last[2].tolist(),
            "horizon_seconds": horizon, "observation_age_seconds": age,
            "cycle_seconds": cycle_seconds, "sequence": last[0],
            "timing_basis": "source_publication", "physical_capture_verified": False}
