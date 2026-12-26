"""One real optical planner, two separate operations and a simulated head."""

from contextlib import nullcontext
from shutil import copyfile
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import test_camera_optical_visit as visit_bench
from test_camera_panorama_optical_navigation import ray
from toposync_ext_cameras.panorama_optical_bindings import SCOPE
from toposync_ext_cameras.panorama_optical_points import OpticalPoints


visit_setup = visit_bench.setup


@pytest.fixture
async def qualified(visit_setup):
    for index, angle in enumerate((.12, .13, .14)):
        for repetition in range(3):
            _, trial = visit_setup(f"trial-{index}-{repetition}", angle=angle)
            assert (await trial.run())["return_verified"]

    async def create(job, angle=.13):
        head, trip = visit_setup(job, automatic=True, angle=angle)
        head.root = head.path / job / "panorama"
        head.busy = {}
        head.reference_coordinator = SimpleNamespace(hold=lambda *_: nullcontext())
        focus = dict(pipeline_id="park", node_id="interest", pipeline_revision="revision", profile_id="profile")
        head.record["reference"].update(revision=3, geometry_digest="digest")
        head.record["policy"]["event_focus"] = focus
        head.observation.target["observation_id"] = job
        points = OpticalPoints(head, head.visual)
        points.current = AsyncMock(return_value=(head.record, {"id": "tele"}, head))
        context = {key: head.record[key] for key in SCOPE}
        directory = points._directory("front", "wide") / context["binding_id"]
        directory.mkdir(parents=True)
        for filename in ("wide.jpg", "zoom.jpg"):
            copyfile(head.path / filename, directory / filename)
        destination = await points.resolve(**context, target=head.observation.target)
        assert destination["source_artifact_revision"] == 3
        assert destination["source_artifact_id"] == "street" and destination["geometry_digest"] == "digest"
        outbound = dict(destination=destination, command_id=job, **head.lease,
                        target_provider=trip.target_provider, original_valid=trip.original_valid,
                        original=trip.original, command_reservation=trip.callbacks[0],
                        return_command_reservation=trip.callbacks[1], event_focus_id=job, event_focus_binding=focus)
        returning = dict(**context, command_id=job + "-return", event_focus_id=job,
                         **head.lease, return_command_reservation=trip.callbacks[1])
        return points, head, context, outbound, returning

    return create


@pytest.mark.anyio
async def test_separate_legs_release_resources_recheck_framing_and_never_replay_a_pulse(qualified):
    points, head, context, outbound, returning = await qualified("out")
    scope = dict(camera_id="front", source_id="wide")
    invalid = await points.execute(**(outbound | {"event_focus_binding": {}}))
    assert invalid["reason"] == "optical_area_changed" and not head.commands
    movement = []
    head.before_pulse = lambda: movement.append(points.running["front"].focus_state()["phase"])
    first = await points.execute(**outbound)
    assert first["status"] == "completed" and first["return_pending"], str(first)
    assert first["arrival_verified"] and first["movement_observed"] and first["subject_verified"]
    assert first["photo_verified"] and not first["return_verified"] and not first["recovery_required"]
    assert not first["return_commands"] and first["outbound_commands"] == len(head.commands)
    assert not points.running and head.events[-1] == "close"
    assert await points.execute(**outbound) == first
    assert (await points.focus_state(**scope)) == dict(
        phase="holding", event_focus_id="out", occupancy_id="vehicle", subject_id="episode", event_id="episode")
    assert not await points.active(**scope, occupancy_id="vehicle", subject_id="episode")
    marker = head._read(points._recovery("front"))
    adopt = dict(**context, event_focus_id="out", **head.lease, event_id="next",
                 event_focus_binding=outbound["event_focus_binding"])
    for offset, reason in [(0., "optical_focus_held"), (.18, "optical_focus_outside")]:
        observation = head.target(offset)
        observation.episode_id = "next"
        observation.center = ray(head.angle + offset)
        head.sequence += 1
        observation.capture_evidence["sequence"] = head.sequence
        observation.target.update(observation_id="change", sequence=head.sequence, occupancy_id="second")
        destination = await points.resolve(**context, target=observation.target)
        assert destination["decision"] == "observe" and destination["reason"] == reason, destination
        assert destination["panorama_point"] and not destination["attention_qualified"]
        assert destination["plan_id"] not in points.plans
        adopt.update(target=observation.target)
        if not offset:
            assert (await points.focus_state(**scope))["event_id"] == "episode"
            for change in ({"fence": 10}, {"event_id": "other"}, {"event_focus_binding": {}}):
                assert not await points.adopt_focus(**(adopt | change))
            assert await points.adopt_focus(**adopt)
            assert not await points.adopt_focus(**adopt)  # Replayed frame.
        else:
            assert not await points.adopt_focus(**adopt)
    assert await points.focus_state(**scope) == dict(
        phase="holding", event_focus_id="out", occupancy_id="second", subject_id="next", event_id="next")
    assert head._read(points._recovery("front")) == marker
    assert first["commands"] == len(head.commands)
    assert points._recovery("front").exists()
    for change in ({"event_focus_id": "other"}, {"fence": 10}, {"lease_id": "other"}):
        refused = await points.return_focus(**(returning | change))
        assert refused["recovery_required"] and not refused["commands"]
    returned = await points.return_focus(**returning)
    assert returned["status"] == "completed" and returned["return_verified"], str(returned)
    assert returned["commands"] == returned["return_commands"] > 0 and not returned["outbound_commands"]
    assert returned["movement_observed"] and not returned["recovery_required"]
    assert movement == ["moving"] * first["commands"] + ["returning"] * returned["commands"]
    assert not points._recovery("front").exists() and await points.focus_state(**scope) is None
    assert await points.return_focus(**returning) == returned
    assert first["commands"] + returned["commands"] == len(head.commands)


@pytest.mark.anyio
async def test_guard_photo_and_uncertain_subject_are_independent_of_physical_arrival(qualified):
    points, head, _, outbound, _ = await qualified("guard", 0.)
    guard = await points.execute(**outbound)
    assert guard["photo_verified"] and not guard["return_pending"] and not head.commands, str(guard)
    assert not points.holding and not points._recovery("front").exists()
    points, head, _, outbound, returning = await qualified("ambiguous")
    head.ambiguous = True
    receipt = await points.execute(**outbound)
    assert receipt["return_pending"] and receipt["arrival_verified"] and receipt["photo_reason"], receipt
    assert not receipt["subject_verified"] and not receipt["photo_verified"] and not head.linked
    assert (await points.return_focus(**returning))["return_verified"]
    points, head, _, outbound, _ = await qualified("storage")
    write = head._atomic

    def fail_handoff(path, entry):
        if path == points._recovery("front") and entry.get("phase") == "holding":
            raise OSError("storage unavailable")
        write(path, entry)

    head._atomic = fail_handoff
    refusal = await points.execute(**outbound)
    assert refusal["status"] == "failed" and refusal["return_verified"] and not refusal["return_pending"]
    assert not points.holding and not points._recovery("front").exists()


@pytest.mark.anyio
async def test_manual_intervention_or_lost_evidence_never_moves_back_blindly(qualified):
    for change in ("abandon", "epoch", "image", "generation", "restart", "budget", "telephoto"):
        points, head, context, outbound, returning = await qualified(change)
        first = await points.execute(**outbound)
        assert first["return_pending"], first
        if change == "abandon":
            assert not await points.abandon_focus(**context, event_focus_id="different")
            assert await points.abandon_focus(**context, event_focus_id=change)
        elif change == "epoch":
            head.epoch += 1
        elif change == "image":
            head.angle -= .11
        elif change == "telephoto":
            head.angle -= .006  # Four wide pixels, over twenty pixels in the zoom.
        elif change == "generation":
            head.generation += 1
        elif change == "restart":
            points = OpticalPoints(head, head.visual)
            points.current = AsyncMock(return_value=(head.record, {"id": "tele"}, head))
        else:
            returning["return_command_reservation"] = lambda: None
        refused = await points.return_focus(**returning)
        assert refused["status"] == "failed" and refused["recovery_required"] and not refused["return_verified"]
        if change in {"telephoto", "image", "epoch"}:
            assert refused["reason"] == "visual_origin_changed", str(refused)
        assert first["commands"] == len(head.commands)
        marker = head._read(points._recovery("front"))
        assert marker["event_focus_id"] == change and marker["command_id"] == first["command_id"]
