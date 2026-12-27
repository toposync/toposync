from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

from scripts import promote_docker_images as promotion
from scripts import qualify_docker_cuda as qualification

ROOT = Path(__file__).resolve().parents[1]

CPU, CUDA, OLD = ["sha256:" + c * 64 for c in "abc"]
REVISION = "d" * 40
VERSION = "1.2.3"
TARGETS = {
    "1.2.3": CPU,
    "1.2.3-cuda": CUDA,
    "1.2": CPU,
    "1.2-cuda": CUDA,
    "latest": CPU,
    "cuda": CUDA,
}


def workflow():
    return yaml.load(
        (ROOT / ".github/workflows/docker-publish.yml").read_text(), Loader=yaml.BaseLoader
    )


def step(job, name):
    return next(s for s in workflow()["jobs"][job]["steps"] if s.get("name") == name)


def test_update_examples_updates_only_pins_and_preserves_aliases(tmp_path):
    for file in promotion.EXAMPLE_FILES:
        source = ROOT / file
        target = tmp_path / file
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(source.read_bytes())
    promotion.update_examples(tmp_path, "1.2.3")
    for file in promotion.EXAMPLE_FILES:
        original = (ROOT / file).read_text()
        updated = (tmp_path / file).read_text()
        assert "1.2.3" in updated
        for alias in ("toposync:latest", "toposync:cuda"):
            assert original.count(alias) == updated.count(alias)
    snapshot = [(tmp_path / file).read_bytes() for file in promotion.EXAMPLE_FILES]
    with pytest.raises(RuntimeError, match="newer image pin"):
        promotion.update_examples(tmp_path, "1.2.2")
    assert [(tmp_path / file).read_bytes() for file in promotion.EXAMPLE_FILES] == snapshot


def test_candidate_digests_flow_through_required_smokes_gpu_and_promotion():
    config = workflow()
    assert set(config["on"]) == {"push", "workflow_dispatch"}
    assert set(config["on"]["workflow_dispatch"]["inputs"]) == {
        "version",
        "candidate_run",
        "cuda_signature",
    }
    jobs = config["jobs"]
    assert set(jobs) == {"candidate", "validate-cuda", "promote"}
    assert (
        "git merge-base --is-ancestor"
        in step("candidate", "Require a release commit on main")["run"]
    )
    candidate = jobs["candidate"]
    assert "if" not in candidate
    for job in jobs.values():
        assert "continue-on-error" not in job
        assert not any("continue-on-error" in item for item in job["steps"])
    for variant in ("cpu", "cuda"):
        build = step("candidate", f"Build {variant.upper()} candidate")
        assert build["if"] == "inputs.candidate_run == ''"
        assert build["with"]["push"] == "true"
        assert build["with"]["tags"].splitlines() == [
            "${{ env.REGISTRY }}/${{ env.IMAGE_NAME }}:candidate-${{ github.run_id }}-${{ github.run_attempt }}-"
            + variant
        ]
        output = (
            "${{ steps.receipt.outputs."
            + variant
            + " || steps.build-"
            + variant
            + ".outputs.digest }}"
        )
        assert candidate["outputs"][variant + "_digest"] == output
        for platform in ["amd64", "arm64"] if variant == "cpu" else ["amd64"]:
            smoke = step("candidate", f"Smoke {variant.upper()} {platform} image")
            assert "if" not in smoke
            assert "@" + output in smoke["run"]
            assert "--platform linux/" + platform in smoke["run"]
            assert "--verify-cuda" not in smoke["run"]
    receipt = step("candidate", "Authenticate signed candidates before running any image")
    assert receipt["if"] == "inputs.candidate_run != ''"
    assert "--verify" in receipt["run"]
    assert "if" not in step("candidate", "Verify anonymous GHCR pull")
    gpu = jobs["validate-cuda"]
    assert gpu["needs"] == "candidate"
    assert gpu["if"] == "vars.TOPOSYNC_CUDA_RUNNER != '' || inputs.candidate_run != ''"
    assert all(v == "read" for v in gpu["permissions"].values())
    assert gpu["steps"][0]["with"]["persist-credentials"] == "false"
    hardware = step("validate-cuda", "Validate exact CUDA candidate digest")
    assert hardware["if"] == "inputs.candidate_run == ''"
    assert "@${{ needs.candidate.outputs.cuda_digest }}" in hardware["run"]
    assert "--variant cuda --verify-cuda" in hardware["run"]
    signed = step("validate-cuda", "Validate external CUDA evidence against both tested digests")
    assert signed["if"] == "inputs.candidate_run != ''"
    assert "--verify" in signed["run"]
    promote = jobs["promote"]
    assert "if" not in promote
    assert set(promote["needs"]) == {"candidate", "validate-cuda"}
    assert promote["concurrency"]["cancel-in-progress"] == "false"
    assert not any("build-push-action" in item.get("uses", "") for item in promote["steps"])
    publish = step("promote", "Promote validated digests without rebuilding")
    assert "--promote" in publish["run"]
    for variant in ("cpu", "cuda"):
        expected = "${{ needs.candidate.outputs." + variant + "_digest }}"
        for item in (publish, signed):
            assert item["env"][variant.upper() + "_DIGEST"] == expected


@pytest.mark.parametrize(
    "event,ref,runner,run,proof,version,ok",
    [
        ("push", "tag", "", "", "", "", True),
        ("push", "tag", "gpu", "", "", "", True),
        ("workflow_dispatch", "branch", "gpu", "", "", VERSION, False),
        ("workflow_dispatch", "tag", "", "", "", VERSION, False),
        ("workflow_dispatch", "tag", "gpu", "", "", VERSION, True),
        ("workflow_dispatch", "tag", "gpu", "", "", "0.8.0", False),
        ("workflow_dispatch", "tag", "", "42-1", "proof", VERSION, True),
        ("workflow_dispatch", "tag", "gpu", "42-1", "", VERSION, False),
        ("workflow_dispatch", "tag", "gpu", "", "proof", VERSION, False),
    ],
)
def test_release_preflight(tmp_path, event, ref, runner, run, proof, version, ok):
    for package in ("packages/toposync", "extensions/streaming"):
        directory = tmp_path / package
        directory.mkdir(parents=True)
        (directory / "pyproject.toml").write_text(f'[project]\nversion="{VERSION}"\n')
    summary = tmp_path / "summary"
    result = subprocess.run(
        ["bash", "-e", "-c", step("candidate", "Resolve release metadata")["run"]],
        cwd=tmp_path,
        env={
            "PATH": os.environ["PATH"],
            "GITHUB_EVENT_NAME": event,
            "GITHUB_REF_TYPE": ref,
            "GITHUB_REF_NAME": "toposync-v" + VERSION,
            "INPUT_VERSION": version,
            "CUDA_RUNNER": runner,
            "CANDIDATE_RUN": run,
            "CUDA_SIGNATURE": proof,
            "GITHUB_OUTPUT": str(tmp_path / "outputs"),
            "GITHUB_STEP_SUMMARY": str(summary),
        },
        capture_output=True,
        text=True,
    )
    assert (result.returncode == 0) == ok, result.stderr
    if event == "push" and not runner:
        assert "Candidates only" in summary.read_text()


class Registry:
    def __init__(self):
        self.tags = {"latest": OLD, "cuda": OLD}
        self.previous_version = "0.11.0"
        self.copies = []
        self.pulls = []

    def resolve(self, tag):
        return self.tags.get(tag)

    def metadata(self, digest):
        if digest == OLD:
            return self.previous_version, "e" * 40, {"linux/amd64"}
        return (
            VERSION,
            REVISION,
            {"linux/amd64", "linux/arm64"} if digest == CPU else {"linux/amd64"},
        )

    def copy(self, tag, digest):
        self.copies.append(tag)
        self.tags[tag] = digest

    def publish(self):
        promotion.release(self, VERSION, REVISION, CPU, CUDA, promote=True)


@pytest.fixture
def registry(monkeypatch):
    result = Registry()
    monkeypatch.setattr(promotion, "copy_tag", result.copy)
    monkeypatch.setattr(promotion, "pull_exact", result.pulls.append)
    monkeypatch.setattr(promotion.time, "sleep", lambda _: None)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    return result


def test_partial_failure_resumes_only_missing_tags(registry, monkeypatch):
    def fail_second(tag, digest):
        if registry.copies:
            raise RuntimeError("interrupted")
        registry.copy(tag, digest)

    monkeypatch.setattr(promotion, "copy_tag", fail_second)
    with pytest.raises(RuntimeError, match="interrupted"):
        registry.publish()
    assert registry.tags == {"latest": OLD, "cuda": OLD, VERSION: CPU}
    assert not registry.pulls
    monkeypatch.setattr(promotion, "copy_tag", registry.copy)
    registry.publish()
    registry.publish()
    assert registry.tags == TARGETS
    assert registry.copies == list(TARGETS)
    assert registry.pulls == [VERSION, VERSION]


def test_wrong_manifest_does_not_move_aliases(registry, monkeypatch):
    monkeypatch.setattr(promotion, "copy_tag", lambda tag, digest: registry.copy(tag, OLD))
    with pytest.raises(RuntimeError, match="expected"):
        registry.publish()
    assert registry.tags["latest"] == OLD
    assert registry.tags["cuda"] == OLD
    assert not registry.pulls


def test_immutable_tags_and_newer_aliases_stop_before_writes(registry):
    registry.tags[VERSION + "-cuda"] = OLD
    with pytest.raises(RuntimeError, match="immutable"):
        registry.publish()
    del registry.tags[VERSION + "-cuda"]
    registry.previous_version = "1.2.4"
    with pytest.raises(RuntimeError, match="Refusing"):
        registry.publish()
    assert not registry.copies


def test_verify_only_never_writes_or_accepts_wrong_revision(registry):
    with pytest.raises(RuntimeError, match="revision"):
        promotion.release(registry, VERSION, "e" * 40, CPU, CUDA, promote=True)
    with pytest.raises(RuntimeError, match="missing"):
        promotion.release(registry, VERSION, REVISION, CPU, CUDA)
    assert not registry.copies


def test_copy_uses_single_digest_without_rebuild(monkeypatch):
    commands = []
    monkeypatch.setattr(subprocess, "run", lambda args, check: commands.append(args))
    promotion.copy_tag(VERSION, CPU)
    assert commands == [
        [
            "docker",
            "buildx",
            "imagetools",
            "create",
            "--prefer-index=false",
            "--tag",
            promotion.IMAGE + ":" + VERSION,
            promotion.IMAGE + "@" + CPU,
        ]
    ]


def test_signature_binds_run_version_commit_and_both_digests(tmp_path, monkeypatch):
    key = tmp_path / "key"
    subprocess.run(["openssl", "genpkey", "-algorithm", "Ed25519", "-out", str(key)], check=True)
    public = subprocess.check_output(["openssl", "pkey", "-in", str(key), "-pubout"], text=True)
    monkeypatch.setenv("TOPOSYNC_CUDA_PUBLIC_KEY", public)
    data = dict(run="42-1", version=VERSION, revision=REVISION, cpu=CPU, cuda=CUDA)
    proof = qualification.signature(data, private_key=key)
    qualification.signature(data, proof=proof)
    for field in data:
        with pytest.raises(subprocess.CalledProcessError):
            qualification.signature({**data, field: "changed"}, proof=proof)


def test_probe_requires_numerical_cuda_execution():
    result = dict(
        state="passed",
        reason="numerical_result_and_kernel_verified",
        provider="CUDAExecutionProvider",
        kernel=dict(operator="MatMul", provider="CUDAExecutionProvider", events=3),
    )
    qualification.check_probe(result)
    for change in (
        {"state": "failed"},
        {"provider": "CPUExecutionProvider"},
        {"kernel": {}},
        {"kernel": {**result["kernel"], "events": 0}},
        {"kernel": {**result["kernel"], "provider": "CPUExecutionProvider"}},
    ):
        with pytest.raises(ValueError):
            qualification.check_probe({**result, **change})


@pytest.mark.parametrize(
    "failure", ["wrong-run", "failed-job", "bad-attestation", "missing-digest"]
)
def test_external_evidence_cannot_substitute_untrusted_candidates(monkeypatch, failure):
    info = {
        "event": "push",
        "path": qualification.WORKFLOW,
        "head_branch": "toposync-v" + VERSION,
        "head_sha": REVISION,
    }
    if failure == "wrong-run":
        info["event"] = "pull_request"
    jobs = {
        "jobs": [
            {"name": "candidate", "conclusion": "failure" if failure == "failed-job" else "success"}
        ]
    }
    monkeypatch.setattr(
        subprocess,
        "check_output",
        lambda command: json.dumps(jobs if command[-1].endswith("/jobs") else info),
    )
    registry = Registry()
    if failure != "missing-digest":
        registry.tags.update({"candidate-42-1-cpu": CPU, "candidate-42-1-cuda": CUDA})
    monkeypatch.setattr(qualification, "Registry", lambda: registry)

    def verify(command, **kwargs):
        assert command[:3] == ["gh", "attestation", "verify"]
        assert command[command.index("--source-digest") + 1] == REVISION
        assert command[command.index("--source-ref") + 1] == "refs/tags/toposync-v" + VERSION
        if failure == "bad-attestation":
            raise subprocess.CalledProcessError(1, command)

    monkeypatch.setattr(subprocess, "run", verify)
    with pytest.raises((ValueError, subprocess.CalledProcessError)):
        qualification.candidates("42-1", VERSION, REVISION)


def test_registry_network_errors_are_not_missing_tags(monkeypatch):
    import urllib.error

    registry = object.__new__(promotion.Registry)
    for code in (401, 403, 404, 429, 503):

        def fail(*args):
            raise urllib.error.HTTPError("https://example.invalid", code, "", {}, None)

        monkeypatch.setattr(registry, "request", fail)
        if code == 404:
            assert registry.resolve("latest") is None
        else:
            with pytest.raises(urllib.error.HTTPError):
                registry.resolve("latest")


def test_changed_destination_aborts_before_copy(registry, monkeypatch):
    resolve = registry.resolve
    first = True

    def change_on_second_read(tag):
        nonlocal first
        if tag == VERSION:
            if not first:
                return OLD
            first = False
        return resolve(tag)

    monkeypatch.setattr(registry, "resolve", change_on_second_read)
    with pytest.raises(RuntimeError, match="Concurrent"):
        registry.publish()
    assert not registry.copies


def test_anonymous_pull_failure_blocks_aliases(registry, monkeypatch):
    def blocked(version):
        raise subprocess.CalledProcessError(1, "pull")

    monkeypatch.setattr(promotion, "pull_exact", blocked)
    with pytest.raises(subprocess.CalledProcessError):
        registry.publish()
    assert registry.copies == [VERSION, VERSION + "-cuda"]
    assert registry.tags["latest"] == registry.tags["cuda"] == OLD
