"""Offline evaluation of real identity models against a frozen, authorized manifest.

One row is one independently collected visit, never one frame. This runner does
not select thresholds, infer consent, certify independent collection or measure
pipeline latency. Keep manifests, images and reports outside the repository.
"""

from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import importlib.metadata
from io import BytesIO
import json
import math
import os
from pathlib import Path
import platform
import time
from typing import Literal

import numpy as np
from PIL import Image, ImageOps
from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator, model_validator

from toposync_ext_vision.identity.contracts import RecognitionPolicy, Species
from toposync_ext_vision.identity.extraction import IdentityExtractor
from toposync_ext_vision.identity.store import IdentityStore
from toposync_ext_vision.registry import build_default_model_registry


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Photo(StrictModel):
    path: str = Field(min_length=1, max_length=1024)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    region: tuple[float, float, float, float] = (0, 0, 1, 1)
    elapsed_seconds: float | None = Field(default=None, ge=0, strict=True, allow_inf_nan=False)


class Visit(StrictModel):
    id: str = Field(min_length=1, max_length=120)
    session: str = Field(min_length=1, max_length=120)
    split: Literal["enrollment", "development", "holdout"]
    profile: str = Field(min_length=1, max_length=120)
    identity_label: str = Field(min_length=1, max_length=120)
    nominal: StrictBool
    photos: list[Photo] = Field(min_length=1, max_length=16)

    @field_validator("session", "identity_label")
    @classmethod
    def reject_padded_label(cls, value: str) -> str:
        if value != value.strip():
            raise ValueError("session and identity labels must have no surrounding whitespace")
        return value

    @model_validator(mode="after")
    def ordered_capture_times(self):
        offsets = [photo.elapsed_seconds for photo in self.photos if photo.elapsed_seconds is not None]
        if offsets and len(offsets) != len(self.photos):
            raise ValueError("provide capture times for every photo in the visit")
        if any(later <= earlier for earlier, later in zip(offsets, offsets[1:])):
            raise ValueError("capture times must increase within a visit")
        return self


class Profile(StrictModel):
    id: str = Field(min_length=1, max_length=120)
    species: Species
    model_id: str
    face_detector_model_id: str = "opencv_yunet_2023mar"
    policy: RecognitionPolicy
    nominal_coverage_target: float = Field(gt=0, le=1, allow_inf_nan=False)
    nominal_eligibility_rule: str = Field(min_length=20, max_length=4000)
    coverage_justification: str = Field(min_length=20, max_length=4000)

    @model_validator(mode="after")
    def species_matches(self):
        if self.policy.species != self.species:
            raise ValueError("policy species differs from profile")
        return self


class Protocol(StrictModel):
    schema_version: Literal[1] = 1
    dataset_authorization: str = Field(min_length=20, max_length=8000)
    source_and_license: str = Field(min_length=20, max_length=8000)
    independence_method: str = Field(min_length=20, max_length=8000)
    profiles: list[Profile] = Field(min_length=1, max_length=16)
    visits: list[Visit] = Field(min_length=1, max_length=10000)

    @model_validator(mode="after")
    def disjoint_visits(self):
        profiles = {profile.id for profile in self.profiles}
        if len(profiles) != len(self.profiles):
            raise ValueError("duplicate profile")
        ids, sessions, hashes, split_by_session = set(), {}, {}, {}
        for visit in self.visits:
            if visit.id in ids or visit.profile not in profiles:
                raise ValueError("duplicate visit or unknown profile")
            ids.add(visit.id)
            # Repeated visits from one session cannot inflate independent denominators.
            key = (visit.profile, visit.session)
            if key in sessions:
                raise ValueError("one visit per independent session and profile is required")
            sessions[key] = visit.split
            if visit.session in split_by_session and split_by_session[visit.session] != visit.split:
                raise ValueError("a collection session cannot cross evaluation splits")
            split_by_session[visit.session] = visit.split
            for photo in visit.photos:
                path = Path(photo.path)
                if path.is_absolute() or ".." in path.parts or "://" in photo.path:
                    raise ValueError("photos must stay inside the authorized local data root")
                previous = hashes.get(photo.sha256)
                if previous is not None and previous != visit.id:
                    raise ValueError("identical photos cannot be separate visits")
                hashes[photo.sha256] = visit.id
                x1, y1, x2, y2 = photo.region
                if (
                    not all(math.isfinite(x) and 0 <= x <= 1 for x in photo.region)
                    or x2 <= x1
                    or y2 <= y1
                ):
                    raise ValueError("invalid photo region")
        for profile in self.profiles:
            visits = [visit for visit in self.visits if visit.profile == profile.id]
            enrollment = {visit.identity_label for visit in visits if visit.split == "enrollment"}
            for split in ("development", "holdout"):
                if (
                    sum(
                        len(visit.photos)
                        for visit in visits
                        if visit.split in {"enrollment", split}
                    )
                    > 10000
                ):
                    raise ValueError("evaluation exceeds the actual per-gallery observation budget")
            if not enrollment:
                raise ValueError("each profile requires enrollment")
            for split in ("development", "holdout"):
                selected = [visit for visit in visits if visit.split == split]
                if not any(
                    visit.identity_label in enrollment and visit.nominal for visit in selected
                ):
                    raise ValueError("each evaluation split requires nominal known visits")
                if not any(visit.identity_label not in enrollment for visit in selected):
                    raise ValueError("each evaluation split requires unknown visits")
        return self


def visit_inventory(protocol: Protocol, splits: list[str]) -> list[dict]:
    """Count declared individuals separately from visits, without opening additional splits."""
    inventory = []
    for profile in protocol.profiles:
        visits = [visit for visit in protocol.visits if visit.profile == profile.id]
        enrolled = {visit.identity_label for visit in visits if visit.split == "enrollment"}
        for split in splits:
            groups = {"known": Counter(), "unknown": Counter()}
            nominal = {"known": Counter(), "unknown": Counter()}
            for visit in visits:
                if visit.split != split:
                    continue
                group = "known" if visit.identity_label in enrolled else "unknown"
                groups[group][visit.identity_label] += 1
                if visit.nominal:
                    nominal[group][visit.identity_label] += 1

            def counts(labels: Counter) -> dict:
                return {
                    "visits": labels.total(),
                    "individuals": len(labels),
                    "max_visits_per_individual": max(labels.values(), default=0),
                }

            row = {
                "profile": profile.id, "species": profile.species, "split": split,
                "all": {group: counts(labels) for group, labels in groups.items()},
                "nominal": {group: counts(labels) for group, labels in nominal.items()},
            }
            if split == "holdout" and "development" in splits:
                development_labels = {visit.identity_label for visit in visits if visit.split == "development"}
                shared = groups["unknown"].keys() & development_labels
                row["unknowns_also_in_development"] = {
                    "individuals": len(shared),
                    "holdout_visits": sum(groups["unknown"][label] for label in shared),
                }
            inventory.append(row)
    return inventory


def exact_upper(failures: int, trials: int, *, alpha: float = 0.05) -> float | None:
    """One-sided exact binomial upper bound by inversion, conditional on IID trials.

    Source: https://itl.nist.gov/div898/handbook/prc/section2/prc241.htm
    Zero observations are unavailable, not zero risk. No optional stopping claim.
    """
    if trials < 0 or not 0 <= failures <= trials or not 0 < alpha < 1:
        raise ValueError("invalid binomial counts or confidence")
    if trials == 0:
        return None
    if failures == trials:
        return 1.0
    if failures == 0:
        return -math.expm1(math.log(alpha) / trials)
    coefficients = [
        math.lgamma(trials + 1) - math.lgamma(index + 1) - math.lgamma(trials - index + 1)
        for index in range(failures + 1)
    ]
    low, high = failures / trials, 1.0
    for _ in range(60):
        probability = (low + high) / 2
        values = [
            coefficient
            + index * math.log(probability)
            + (trials - index) * math.log1p(-probability)
            for index, coefficient in enumerate(coefficients)
        ]
        maximum = max(values)
        log_cumulative = maximum + math.log(sum(math.exp(value - maximum) for value in values))
        if log_cumulative > math.log(alpha):
            low = probability
        else:
            high = probability
    return high


def candidate_outcome(lists, expected: str | None) -> dict:
    return {
        "best_correct_rank": min((items.index(expected) + 1 for items in lists if expected in items), default=None),
        "other_candidate": any(candidate != expected for items in lists for candidate in items),
        "max_candidates": max((len(items) for items in lists), default=0),
    }


def candidate_totals(rows: list[dict]) -> dict:
    totals = {}
    for phase in ("first_nonempty", "during_visit", "at_close"):
        known = [row["candidate_lists"][phase] for row in rows if row["known"]]
        unknown = [row["candidate_lists"][phase] for row in rows if not row["known"]]
        totals[phase] = {
            "known_correct_first": sum(item["best_correct_rank"] == 1 for item in known),
            "known_correct_listed": sum(item["best_correct_rank"] is not None for item in known),
            "known_with_other_candidate": sum(item["other_candidate"] for item in known),
            "unknown_with_candidates": sum(item["max_candidates"] > 0 for item in unknown),
        }
        if phase == "first_nonempty":
            totals[phase]["known_wrong_first"] = sum(
                item["max_candidates"] > 0 and item["best_correct_rank"] != 1 for item in known
            )
    return totals


def false_identification_metrics(unknown_visits: list[dict]) -> dict:
    visits = len(unknown_visits)
    errors = sum(row["accepted"] for row in unknown_visits)
    return {
        "visits": visits,
        "false_identifications": errors,
        "rate": errors / visits if visits else None,
        "upper_95": exact_upper(errors, visits),
    }


def known_visit_outcomes(rows: list[dict]) -> dict:
    return {
        "visits": len(rows),
        "never_named": sum(not row["accepted"] for row in rows),
        "wrong_name_at_any_time": sum(row["accepted"] and not row["correct"] for row in rows),
        "only_correct_name": sum(row["correct"] for row in rows),
        "only_correct_name_and_correct_at_close": sum(
            row["correct"] and row["closed_correct"] for row in rows
        ),
    }


def summarize(rows: list[dict], coverage_target: float) -> dict:
    unknown = [row for row in rows if not row["known"]]
    known = [row for row in rows if row["known"]]
    nominal = [row for row in known if row["nominal"]]
    nominal_unknown = [row for row in unknown if row["nominal"]]
    operational_errors = false_identification_metrics(unknown)
    nominal_errors = false_identification_metrics(nominal_unknown)
    usable_errors = false_identification_metrics([row for row in unknown if row["usable_evidence"]])
    nominal_usable_errors = false_identification_metrics(
        [row for row in nominal_unknown if row["usable_evidence"]]
    )
    unavailable = sum(row["inference_unavailable"] for row in rows)
    upper = operational_errors["upper_95"]
    nominal_upper = nominal_errors["upper_95"]
    correct = sum(row["correct"] for row in rows)
    accepted = sum(row["accepted"] for row in rows)
    coverage = sum(row["correct"] for row in nominal) / len(nominal) if nominal else None
    return {
        "visits": len(rows),
        "known_visits": len(known),
        "known_visit_outcomes": known_visit_outcomes(known),
        "nominal_known_visit_outcomes": known_visit_outcomes(nominal),
        "unknown_visits": len(unknown),
        "false_identifications_of_unknown": operational_errors["false_identifications"],
        "false_identification_rate": operational_errors["rate"],
        "false_identification_upper_95": upper,
        "known_identification_failure_rate": sum(not row["correct"] for row in known) / len(known)
        if known
        else None,
        "accepted_precision": correct / accepted if accepted else None,
        "accepted_coverage_all_visits": accepted / len(rows) if rows else None,
        "nominal_known_visits": len(nominal),
        "nominal_correct_coverage": coverage,
        "nominal_closed_correct_coverage": (
            sum(row["closed_correct"] for row in nominal) / len(nominal) if nominal else None
        ),
        "nominal_coverage_target": coverage_target,
        "accepted_identity_switches": sum(row["switches"] for row in rows),
        "final_states": dict(Counter(row["final_status"] for row in rows)),
        "nominal_unknown_visits": len(nominal_unknown),
        "nominal_unknown_false_identification_rate": nominal_errors["rate"],
        "nominal_unknown_false_identification_upper_95": nominal_upper,
        "unknown_visits_with_usable_evidence": usable_errors["visits"],
        "nominal_unknown_visits_with_usable_evidence": nominal_usable_errors["visits"],
        "unknown_with_usable_evidence": usable_errors,
        "nominal_unknown_with_usable_evidence": nominal_usable_errors,
        "visits_with_inference_unavailable": unavailable,
        "unknown_visits_with_inference_unavailable": sum(
            row["inference_unavailable"] for row in unknown
        ),
        "arithmetic_checks_only": {
            "total_unknown_upper_within_target": upper is not None and upper <= 0.001,
            "nominal_unknown_upper_within_target": nominal_upper is not None and nominal_upper <= 0.001,
            "nominal_known_coverage_reached": coverage is not None and coverage >= coverage_target,
        },
        "query_evaluation_status": "technical_failures_present"
        if unavailable
        else "metrics_computed",
        "release_gate_evaluated": False,
        "scope": "Operational rates include every visit, including unavailable and unobservable cases. Nominal eligibility was declared before inference. Usable evidence is an observed outcome, never a retrospective exclusion. No aggregate quality approval is issued: collection, independent-data audit, enrollment, known errors, availability, licensing, clustering, contamination and latency still need review.",
    }


def checked_photo(root: Path, photo: Photo) -> bytes:
    path = (root / photo.path).resolve()
    if (
        not path.is_relative_to(root.resolve())
        or not path.is_file()
        or path.stat().st_size > 32 * 1024 * 1024
    ):
        raise ValueError("photo outside authorized root, absent or over budget")
    blob = path.read_bytes()
    if hashlib.sha256(blob).hexdigest() != photo.sha256:
        raise ValueError("photo checksum changed after protocol freeze")
    return blob


def evaluate(protocol: Protocol, root: Path, output: Path, split: str) -> dict:
    registry = build_default_model_registry()
    results = []
    for profile in protocol.profiles:
        manifest = registry.get_manifest(profile.model_id)
        if manifest is None:
            raise ValueError("model is not in catalog")
        extractor = IdentityExtractor(
            manifest,
            face_detector=registry.get_manifest(profile.face_detector_model_id)
            if profile.species == "person"
            else None,
        )
        if extractor.embedding_space != profile.policy.embedding_space:
            raise ValueError("frozen policy does not match the selected model space")
        profile_dir = output / hashlib.sha256(profile.id.encode()).hexdigest()[:16]
        gallery = IdentityStore(profile_dir, scope="offline-evaluation")
        identities, rows = {}, []
        enrollment_rows = []
        try:
            selected = [
                visit
                for visit in protocol.visits
                if visit.profile == profile.id and visit.split in {"enrollment", split}
            ]
            selected.sort(key=lambda visit: visit.split != "enrollment")
            enrolled_labels = {item.identity_label for item in selected if item.split == "enrollment"}
            for visit in selected:
                decisions, useful = [], []
                has_usable_evidence = False
                inference_unavailable = False
                started = time.perf_counter()
                policy = None if visit.split == "enrollment" else profile.policy
                for index, photo in enumerate(visit.photos):
                    observed_at = float(index) if photo.elapsed_seconds is None else photo.elapsed_seconds
                    blob = checked_photo(root, photo)
                    with Image.open(BytesIO(blob)) as image:
                        if image.width * image.height > 12_000_000:
                            raise ValueError("photo exceeds frozen input pixel budget")
                        frame = np.asarray(ImageOps.exif_transpose(image).convert("RGB"))
                    result = extractor.extract(
                        frame,
                        species=profile.species,
                        occurrence_id=visit.id,
                        source_id="offline-evaluation",
                        camera_id="offline-evaluation",
                        capture_id=(
                            photo.sha256 if photo.elapsed_seconds is None
                            else f"{photo.sha256}:{photo.elapsed_seconds}"
                        ),
                        observed_at=observed_at,
                        region=photo.region,
                        color_order="rgb",
                    )
                    inference_unavailable |= result.status == "unavailable"
                    has_usable_evidence |= (
                        result.evidence is not None and result.evidence.status == "ready"
                    )
                    if result.evidence is None:
                        decision = gallery.no_evidence(
                            visit.id,
                            observed_at=observed_at,
                            status=result.status,
                            reason=result.reason,
                            species=profile.species,
                            camera_id="offline-evaluation",
                            continuity_seconds=policy.continuity_seconds if policy else 0,
                            expected_policy_fingerprint=policy.fingerprint() if policy else "",
                        )
                    else:
                        decision = gallery.observe(
                            result.evidence, policy, crop=result.crop if visit.split == "enrollment" else None
                        )
                        if result.evidence.reference_eligible:
                            useful.append(decision.observation_id)
                    decisions.append(
                        decision.model_dump() if decision else {"status": result.status, "identity_id": None}
                    )
                if visit.split == "enrollment":
                    enrollment_rows.append(
                        {
                            "usable_evidence": has_usable_evidence,
                            "inference_unavailable": inference_unavailable,
                        }
                    )
                    if useful:
                        values = {"observation_ids": useful, "use_as_reference": True}
                        if visit.identity_label in identities:
                            values["identity_id"] = identities[visit.identity_label]
                        else:
                            values.update(name=visit.identity_label, species=profile.species)
                        identified = gallery.curate(
                            action="identify",
                            values=values,
                            actor="authorized-offline-evaluation",
                            request_key=visit.id,
                            expected_revision=gallery.revision,
                        )
                        identities[visit.identity_label] = identified["identity_id"]
                gallery.close_occurrence(visit.id)
                if visit.split != "enrollment":
                    closed = gallery.decision(visit.id)
                    # Known means planned enrollment, even if every enrollment photo failed.
                    known = visit.identity_label in enrolled_labels
                    accepted = [
                        item["identity_id"] for item in decisions if item["status"] == "recognized"
                    ]
                    expected = identities.get(visit.identity_label)
                    candidate_lists = [item.get("candidate_ids", ()) for item in decisions]
                    # The first list offered by the model can differ from its best later ranking.
                    first_nonempty = next((items for items in candidate_lists if items), ())
                    rows.append(
                        {
                            "visit": visit.id,
                            "capture_timing": (
                                "one_second_per_photo" if visit.photos[0].elapsed_seconds is None else "recorded_offsets"
                            ),
                            "known": known,
                            "nominal": visit.nominal,
                            "accepted": bool(accepted),
                            "correct": bool(accepted)
                            and known
                            and all(value == expected for value in accepted),
                            "switches": sum(
                                left != right for left, right in zip(accepted, accepted[1:])
                            ),
                            "last_extraction_status": result.status,
                            "final_status": decisions[-1]["status"],
                            "closed_status": closed.status if closed else None,
                            "candidate_lists": {
                                "first_nonempty": candidate_outcome([first_nonempty], expected),
                                "during_visit": candidate_outcome(candidate_lists, expected),
                                "at_close": candidate_outcome([closed.candidate_ids] if closed else [], expected),
                            },
                            "closed_correct": bool(
                                expected and closed and closed.status == "recognized" and closed.identity_id == expected
                            ),
                            "usable_evidence": has_usable_evidence,
                            "inference_unavailable": inference_unavailable,
                            "processing_ms": (time.perf_counter() - started) * 1000,
                        }
                    )
            results.append(
                {
                    "profile": profile.id,
                    "species": profile.species,
                    "embedding_space": extractor.embedding_space,
                    "model_sha256": manifest.sha256,
                    "failed_enrollment_identities": len(enrolled_labels - identities.keys()),
                    "enrollment_visits": len(enrollment_rows),
                    "enrollment_visits_with_usable_evidence": sum(
                        item["usable_evidence"] for item in enrollment_rows
                    ),
                    "enrollment_visits_with_inference_unavailable": sum(
                        item["inference_unavailable"] for item in enrollment_rows
                    ),
                    "metrics": {
                        **summarize(rows, profile.nominal_coverage_target),
                        "candidate_lists": candidate_totals(rows),
                    },
                    "visits": rows,
                }
            )
        finally:
            gallery.close()
    return {"split": split, "profiles": results, "pipeline_performance_evaluated": False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--protocol", required=True, type=Path)
    parser.add_argument("--data-root", required=True, type=Path)
    parser.add_argument("--model-data-dir", type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--expected-protocol-sha256", required=True)
    parser.add_argument("--split", choices=["development", "holdout"])
    parser.add_argument("--validate-only", action="store_true")
    args = parser.parse_args()
    raw = args.protocol.read_bytes()
    if (
        len(raw) > 8 * 1024 * 1024
        or hashlib.sha256(raw).hexdigest() != args.expected_protocol_sha256
    ):
        parser.error("Protocol differs from the externally frozen SHA-256 or exceeds budget")
    protocol = Protocol.model_validate_json(raw)
    if not args.validate_only and (args.split is None or args.model_data_dir is None):
        parser.error("An evaluation split and installed model data directory are required")
    verified_splits = ["enrollment", args.split] if args.split else ["enrollment", "development", "holdout"]
    for visit in protocol.visits:
        if visit.split in verified_splits:
            for photo in visit.photos:
                checked_photo(args.data_root, photo)
    args.output.mkdir(mode=0o700, parents=False)
    os.umask(0o077)
    if args.model_data_dir:
        os.environ["TOPOSYNC_DATA_DIR"] = str(args.model_data_dir.resolve())
    report = {
        "protocol_sha256": args.expected_protocol_sha256,
        "validated_only": args.validate_only,
        "verified_photo_splits": verified_splits,
        "declared_visit_inventory": visit_inventory(protocol, verified_splits),
        "python": platform.python_version(),
        "platform": platform.platform(),
        "started_at": time.time(),
        "input_preparation": "EXIF transpose, RGB, original resolution bounded by 12 million pixels",
        "statistical_assumption": "One independent visit per declared session/profile; declarations require external audit. Exact binomial bounds assume independent identically distributed visits within each profile; pooled frames are forbidden.",
    }
    report["dependencies"] = {
        name: importlib.metadata.version(name)
        for name in ("numpy", "Pillow", "onnxruntime", "cryptography")
    }
    source_root = Path(__file__).resolve().parents[2]
    report["implementation_sha256"] = {
        str(path.relative_to(source_root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in [
            Path(__file__).resolve(),
            *sorted(
                (source_root / "extensions/vision/src/toposync_ext_vision/identity").glob("*.py")
            ),
        ]
    }
    (args.output / "protocol.json").write_bytes(raw)
    if not args.validate_only:
        report.update(evaluate(protocol, args.data_root, args.output, args.split))
    (args.output / "result.json").write_text(json.dumps(report, indent=2) + "\n")
    print(
        json.dumps(
            {
                "report": str(args.output / "result.json"),
                "validated_only": args.validate_only,
                "profile_count": len(protocol.profiles),
            }
        )
    )


if __name__ == "__main__":
    main()
