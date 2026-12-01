"""Short-lived direction derivative for one already-associated attention target."""

from collections import deque
import math

import numpy as np

_TARGET_FLOW_ERROR_PIXELS = .75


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


class TargetImageSeed:
    """One exact detector image; short-lived flow evidence, never target identity."""

    def __init__(self, image, geometry, framing, *, frame_geometry=None):
        import cv2
        from copy import deepcopy
        from toposync.runtime.pipelines.image_geometry import geometry_matrix

        self.framing = deepcopy(framing)
        self.frame_geometry = deepcopy(frame_geometry)
        width, height = geometry["source_size"]
        scale = min(1., 960 / width, 960 / height)
        self.size = (round(width * scale), round(height * scale))
        self.scale = np.array([(self.size[0]-1)/(width-1), (self.size[1]-1)/(height-1)])
        matrix = np.diag([*self.scale, 1.]) @ geometry_matrix(geometry, image.shape[1], image.shape[0])
        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY) if image.ndim == 3 else image
        self.gray = cv2.warpPerspective(gray, matrix, self.size)
        support = cv2.warpPerspective(np.full(gray.shape, 255, np.uint8), matrix, self.size,
                                      flags=cv2.INTER_NEAREST)
        # Missing crop pixels are not black scene pixels: compare the same real support rectangle.
        self.region = cv2.boundingRect(support)
        support = cv2.erode(support, np.ones((21, 21), np.uint8), borderType=cv2.BORDER_CONSTANT, borderValue=0)
        box = np.asarray(framing["bbox01"]).reshape(2, 2) * (np.asarray(self.size)-1)
        mask = np.zeros_like(self.gray)
        lower, upper = np.ceil(box[0]+4).astype(int), np.floor(box[1]-4).astype(int)
        if np.all(upper > lower):
            mask[lower[1]:upper[1]+1, lower[0]:upper[0]+1] = 255
        x, y, width, height = self.region
        self.gray = self.gray[y:y+height, x:x+width].copy()
        mask = cv2.bitwise_and(mask, support)[y:y+height, x:x+width]
        points = cv2.goodFeaturesToTrack(self.gray, 80, .01, 4, mask=mask)
        self.points = np.empty((0, 2), np.float32) if points is None else points.reshape(-1, 2)
        from .processing.panorama_stability import VisualStabilityDetector
        background = VisualStabilityDetector()._corners(self.gray) if min(self.gray.shape) >= 21 else None
        background = np.empty((0, 2), np.float32) if background is None else background.reshape(-1, 2)
        if len(background):
            pixels = background.astype(int)
            supported = support[y:y+height, x:x+width][pixels[:, 1], pixels[:, 0]] > 0
            # Exclude the target and a full half-window of optical-flow support.
            outside = np.any((background + [x, y] < box[0]-11) | (background + [x, y] > box[1]+11), axis=1)
            background = background[supported & outside]
        self.background_points = background
        self.gray.flags.writeable = False
        self.points.flags.writeable = False
        self.background_points.flags.writeable = False

    def measure(self, frame, *, now, retain_inputs=None, frame_geometry=None):
        """Measure flow without renewing target identity or observed world trails."""
        import cv2
        from copy import deepcopy
        from .processing.panorama_correspondences import track_image_points

        seed = self.framing
        maximum_flow_error = _TARGET_FLOW_ERROR_PIXELS
        panorama = seed.get("panorama") or {}
        capture = frame.get("capture_evidence") or {}
        result = {"kind": "visual_target_flow", "identity_verified": False,
            "subject_visibility_verified": False, "arrival_verified": False,
            "seed_sequence": seed["sequence"], "sequence": capture.get("sequence"),
            "capture_evidence": deepcopy(capture),
            "seed_scope": [seed["camera_id"], seed["source_id"], *[panorama.get(key) for key in
                ("job_id", "revision", "source_artifact_id", "geometry_digest")]],
            "seed_ray": deepcopy(panorama.get("center_ray")),
            "flow_bidirectional_error_limit_source_pixels": maximum_flow_error / float(min(self.scale)),
            "seed_capture_evidence": {key: seed[key] for key in ("capture_instance", "generation", "sequence", "published_at")},
            "camera_id": seed["camera_id"], "source_id": seed["source_id"], "seed_bbox01": seed["bbox01"],
            "seeded_points": len(self.points), "status": "unavailable"}
        if (any(capture.get(key) != seed[key] for key in ("capture_instance", "generation"))
                or type(capture.get("sequence")) is not int or capture["sequence"] <= seed["sequence"]):
            return result | {"reason": "target_frame_identity_mismatch"}
        published = capture.get("published_at")
        if (type(published) not in (int, float) or not math.isfinite(published)
                or not seed["published_at"] < published <= now
                or not 0 <= now-seed["published_at"] <= 1):
            return result | {"reason": "target_image_expired"}
        image = frame.get("image")
        if (not isinstance(image, np.ndarray) or image.dtype != np.uint8 or image.ndim not in (2, 3)
                or image.shape[:2] != (seed["source_height"], seed["source_width"])):
            return result | {"reason": "target_source_geometry_changed"}
        geometry = frame.get("image_geometry")
        if geometry is not None:
            from toposync.runtime.pipelines.image_geometry import geometry_matrix
            try:
                matrix = geometry_matrix(geometry, image.shape[1], image.shape[0])
                if (geometry.get("capture_evidence") != capture
                        or geometry["source_size"] != [seed["source_width"], seed["source_height"]]
                        or not np.array_equal(matrix, np.eye(3)) or geometry.get("valid_domains")):
                    raise ValueError("Navigation frame is not a native full-source image")
            except (ValueError, TypeError, KeyError):
                return result | {"reason": "target_source_geometry_changed"}
        if len(self.points) < 8:
            return result | {"reason": "target_texture_insufficient"}
        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY) if image.ndim == 3 else image
        current = cv2.warpPerspective(gray, np.diag([*self.scale, 1.]), self.size)
        x, y, width, height = self.region
        current = current[y:y+height, x:x+width]
        if retain_inputs is not None:
            import hashlib
            to_source = [[1/self.scale[0], 0, x/self.scale[0]],
                         [0, 1/self.scale[1], y/self.scale[1]], [0, 0, 1]]
            records = []
            for role, pixels, evidence in (("target_seed", self.gray, result["seed_capture_evidence"]),
                    ("target_current", current, {key: capture[key] for key in result["seed_capture_evidence"]})):
                records.append((pixels, {"role": role, "capture_evidence": deepcopy(evidence),
                    "image_geometry": {"source_size": [seed["source_width"], seed["source_height"]],
                        "image_size": list(pixels.shape[::-1]), "to_source": to_source,
                        "capture_evidence": deepcopy(evidence)},
                    "pixels_sha256": hashlib.sha256(pixels.tobytes()).hexdigest(),
                    "physical_capture_verified": False}))
            records[0][1].update(framing=deepcopy(seed), points=self.points.tolist(),
                                 background_points=self.background_points.tolist(),
                                 frame_geometry=deepcopy(self.frame_geometry))
            retain_inputs(records)
        following, valid = track_image_points(self.gray, current, self.points, maximum_flow_error)
        count = int(valid.sum())
        result.update(retained_points=count, retained_ratio=count/len(self.points))
        if count < 8 or count/len(self.points) < .6:
            return result | {"reason": "target_flow_inconsistent"}
        displacement = np.median(following[valid]-self.points[valid], axis=0) / self.scale
        return result | {"status": "measured", "reason": "identity_requires_detector",
            "source_displacement_pixels": displacement.tolist(),
            "camera_compensation": self._compensated_flow(following, valid, capture, frame_geometry, current_pixels=current),
            "publication_interval_seconds": published-seed["published_at"],
            "seed_age_seconds": now-seed["published_at"], "physical_capture_verified": False}

    def _relative_camera_motion(self, current_pixels, following, valid):
        """Fit distributed background from the exact fixed seed, never advance its pose."""
        from .processing.panorama_correspondences import track_image_points, stationary_overlay_points
        from .processing.panorama_localization import fit_frame_rotation, MINIMUM_MATCHES

        unavailable = {"status": "unavailable", "reason": "target_background_support_insufficient"}
        if current_pixels is None or len(self.background_points) < MINIMUM_MATCHES:
            return unavailable
        # The shared rotation fitter models only the first two radial coefficients.
        if any(value != 0 for value in (self.frame_geometry["lens"].get("distortion") or [])[2:]):
            return unavailable | {"reason": "target_relative_lens_unsupported"}
        after, retained = track_image_points(self.gray, current_pixels, self.background_points, _TARGET_FLOW_ERROR_PIXELS)
        box = (np.asarray(self.framing["bbox01"]).reshape(2, 2) * (np.asarray(self.size)-1)
               - self.region[:2])
        displacement = following[valid]-self.points[valid]
        lower, upper = box[0]+displacement.min(axis=0)-11, box[1]+displacement.max(axis=0)+11
        retained &= np.any((after < lower) | (after > upper), axis=1)
        before, after = self.background_points[retained], after[retained]
        overlay = stationary_overlay_points(before, after)
        details = {}
        fitted = fit_frame_rotation((after[~overlay]+self.region[:2])/self.scale,
            (before[~overlay]+self.region[:2])/self.scale, self.frame_geometry["lens"],
            self.frame_geometry["rotation_matrix"], details)
        diagnostics = {key: value for key, value in details.items()
            if key not in ("current", "reference", "holdout", "residual_pixels")}
        diagnostics.update(tracked_points=int(retained.sum()), overlay_points=int(overlay.sum()))
        if fitted is None:
            return unavailable | {"fit": diagnostics}
        return {"status": "estimated", "reason": "fixed_seed_background_rotation", "fit": diagnostics,
            **{key: fitted[key] for key in ("rotation_matrix", "validation_p95_pixels", "analysis_width",
                                           "validation_matches", "inlier_fraction")}}

    def _compensated_flow(self, following, valid, capture, current, *, current_pixels=None):
        """Estimate per-point world direction changes; no identity or actuation authority."""
        import cv2
        from .panorama_navigation import localized_axis_measurement
        from .processing.panorama_mapping import image_pixel_to_ray, ray_to_image_pixel

        unavailable = {"status": "unavailable", "reason": "target_pose_unqualified"}
        origin = self.frame_geometry
        if not isinstance(origin, dict) or not isinstance(current, dict):
            return unavailable
        try:
            seed = self.framing
            binding = {key: seed[key] for key in ("camera_id", "source_id")} | {
                key: seed["panorama"][key] for key in ("source_artifact_id", "geometry_digest")}
            if (any(not isinstance(value, str) or not value for value in binding.values())
                    or origin.get("source_binding") != binding or current.get("source_binding") != binding):
                return unavailable | {"reason": "target_pose_reference_mismatch"}
            for geometry, evidence in ((origin, seed), (current, capture)):
                provenance = geometry.get("capture_evidence")
                if not isinstance(provenance, dict) or any(provenance.get(key) != evidence[key]
                       for key in ("capture_instance", "generation", "sequence", "published_at")):
                    return unavailable | {"reason": "target_pose_capture_mismatch"}
                lens = geometry["lens"]
                if ([lens["width"], lens["height"]] != [seed["source_width"], seed["source_height"]]
                        or lens != origin["lens"]):
                    return unavailable | {"reason": "target_pose_lens_changed"}
                center = image_pixel_to_ray(lens["cx"], lens["cy"], lens,
                                            rotation_matrix=geometry["rotation_matrix"])
                if localized_axis_measurement(center, lens, geometry) is None:
                    return unavailable
            source_points = (self.points[valid] + self.region[:2]) / self.scale
            current_points = (following[valid] + self.region[:2]) / self.scale
            origin_rays = np.asarray([image_pixel_to_ray(*point, origin["lens"],
                rotation_matrix=origin["rotation_matrix"]) for point in source_points])
            static_pixels = [ray_to_image_pixel(ray, current["lens"],
                rotation_matrix=current["rotation_matrix"]) for ray in origin_rays]
            if any(point is None for point in static_pixels):
                return unavailable | {"reason": "target_static_projection_outside"}
            global_error = sum(geometry["validation_p95_pixels"] * geometry["lens"]["width"]
                / geometry["analysis_width"] for geometry in (origin, current))
            method, camera_error, rotation = "global_frame_poses", global_error, current["rotation_matrix"]
            relative = self._relative_camera_motion(current_pixels, following, valid)
            if relative["status"] == "estimated":
                proposed = [ray_to_image_pixel(ray, current["lens"], rotation_matrix=relative["rotation_matrix"])
                            for ray in origin_rays]
                relative_error = relative["validation_p95_pixels"] * current["lens"]["width"] / relative["analysis_width"]
                disagreement = (float(np.max(np.linalg.norm(np.asarray(proposed)-static_pixels, axis=1)))
                                if all(point is not None for point in proposed) else None)
                relative.update(global_disagreement_source_pixels=disagreement, admitted=False)
                # This is a consistency budget, not an independent bound on physical error.
                if disagreement is not None and relative_error < global_error and disagreement <= global_error+relative_error:
                    method, camera_error, rotation = "relative_background_rotation", relative_error, relative["rotation_matrix"]
                    static_pixels = proposed
                    relative["admitted"] = True
            current_rays = np.asarray([image_pixel_to_ray(*point, current["lens"], rotation_matrix=rotation)
                                      for point in current_points])
            residuals = current_points - np.asarray(static_pixels)
            residual = np.median(residuals, axis=0)
            delta = np.median(current_rays-origin_rays, axis=0)
            interval = capture["published_at"] - seed["published_at"]
            return {"status": "estimated", "reason": "identity_requires_detector",
                "source_residual_pixels": residual.tolist(),
                "residual_spread_p95_pixels": float(np.percentile(np.linalg.norm(residuals-residual, axis=1), 95)),
                "world_direction_delta": delta.tolist(),
                "world_direction_rate_per_second": (delta/interval).tolist(),
                "method": method, "camera_motion_error_pixels": camera_error,
                "relative_camera_motion": relative, "pose_validation_error_sum_pixels": global_error,
                "timing_basis": "source_publication", "identity_verified": False,
                "physical_capture_verified": False, "control_eligible": False}
        except (KeyError, TypeError, ValueError, OverflowError, ZeroDivisionError, np.linalg.LinAlgError, cv2.error):
            return unavailable
