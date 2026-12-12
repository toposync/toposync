from __future__ import annotations

import json
import os
import shlex
import subprocess
from pathlib import Path

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]


def _workflow() -> dict:
    # BaseLoader preserva a chave "on" e expressões sem a coerção booleana YAML 1.1.
    return yaml.load(
        (ROOT / ".github/workflows/docker-publish.yml").read_text(), Loader=yaml.BaseLoader
    )


def _step(job: dict, name: str) -> dict:
    return next(step for step in job["steps"] if step.get("name") == name)


def _command(step: dict) -> list[str]:
    return shlex.split(step["run"].replace("\\\n", ""))


def test_candidate_digests_flow_through_required_smokes_gpu_and_promotion() -> None:
    workflow = _workflow()
    assert set(workflow["on"]) == {"push", "workflow_dispatch"}
    assert set(workflow["on"]["workflow_dispatch"]["inputs"]) == {"version"}
    jobs = workflow["jobs"]
    assert set(jobs) == {"candidate", "validate-cuda", "promote"}
    assert jobs["validate-cuda"]["needs"] == "candidate"
    assert set(jobs["promote"]["needs"]) == {"candidate", "validate-cuda"}
    # O sucesso implícito de needs deve valer para jobs e todas as etapas obrigatórias.
    for job in jobs.values():
        assert "if" not in job
        assert "continue-on-error" not in job
        for step in job["steps"]:
            assert "if" not in step
            assert "continue-on-error" not in step

    candidate = jobs["candidate"]
    for variant in ("cpu", "cuda"):
        build = next(step for step in candidate["steps"] if step.get("id") == f"build-{variant}")
        assert build["with"]["push"] == "true"
        assert build["with"]["tags"].splitlines() == [
            "${{ env.REGISTRY }}/${{ env.IMAGE_NAME }}:candidate-"
            "${{ github.run_id }}-${{ github.run_attempt }}-" + variant
        ]
        assert (
            candidate["outputs"][f"{variant}_digest"]
            == f"${{{{ steps.build-{variant}.outputs.digest }}}}"
        )

    for name, variant, platform in (
        ("Smoke CPU amd64 image", "cpu", "linux/amd64"),
        ("Smoke CPU arm64 image", "cpu", "linux/arm64"),
        ("Smoke CUDA amd64 image", "cuda", "linux/amd64"),
    ):
        args = _command(_step(candidate, name))
        assert args[args.index("--image") + 1] == (
            "${{ env.REGISTRY }}/${{ env.IMAGE_NAME }}@"
            f"${{{{ steps.build-{variant}.outputs.digest }}}}"
        )
        assert args[args.index("--platform") + 1] == platform
        assert "--verify-cuda" not in args

    gpu = jobs["validate-cuda"]
    assert gpu["permissions"] == {"contents": "read"}
    checkout = next(
        step for step in gpu["steps"] if step.get("uses", "").startswith("actions/checkout@")
    )
    assert checkout["with"]["persist-credentials"] == "false"
    args = _command(_step(gpu, "Validate exact CUDA candidate digest"))
    assert (
        args[args.index("--image") + 1]
        == "${{ env.REGISTRY }}/${{ env.IMAGE_NAME }}@${{ needs.candidate.outputs.cuda_digest }}"
    )
    assert args[args.index("--variant") + 1] == "cuda"
    assert "--verify-cuda" in args
    promote = _step(jobs["promote"], "Promote validated digests without rebuilding")
    assert promote["env"]["CPU_DIGEST"] == "${{ needs.candidate.outputs.cpu_digest }}"
    assert promote["env"]["CUDA_DIGEST"] == "${{ needs.candidate.outputs.cuda_digest }}"
    assert not any("build-push-action" in step.get("uses", "") for step in jobs["promote"]["steps"])


@pytest.mark.parametrize("runner,expected", [("", 1), ("authorized-lab-gpu", 0)])
def test_hardware_gate_fails_closed_when_runner_is_unconfigured(runner: str, expected: int) -> None:
    gate = _step(_workflow()["jobs"]["validate-cuda"], "Require an authorized CUDA runner")
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", gate["run"]],
        env={**os.environ, "CUDA_RUNNER": runner},
        capture_output=True,
        text=True,
    )
    assert result.returncode == expected
    if not runner:
        assert "CUDA hardware acceptance not reached" in result.stdout


@pytest.mark.parametrize("fail_first", [False, True])
def test_promotion_shell_copies_exact_digest_without_rebuilding(
    tmp_path: Path, fail_first: bool
) -> None:
    step = _step(_workflow()["jobs"]["promote"], "Promote validated digests without rebuilding")
    log = tmp_path / "calls.jsonl"
    # Substitui Docker por gravador local; não acessa daemon, rede ou registro.
    fake = tmp_path / "docker"
    fake.write_text(
        "#!/usr/bin/env python3\nimport json, os, sys\n"
        "with open(os.environ['CALL_LOG'], 'a') as out: out.write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "sys.exit(31 if os.environ['FAIL_FIRST'] == '1' else 0)\n"
    )
    fake.chmod(0o755)
    image = "registry.invalid/toposync/lab"
    cpu = "sha256:" + "a" * 64
    cuda = "sha256:" + "b" * 64
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", step["run"]],
        env={
            **os.environ,
            "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
            "CALL_LOG": str(log),
            "FAIL_FIRST": "1" if fail_first else "0",
            "IMAGE": image,
            "VERSION": "1.2.3",
            "MAJOR_MINOR": "1.2",
            "CPU_DIGEST": cpu,
            "CUDA_DIGEST": cuda,
        },
        capture_output=True,
        text=True,
    )
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    assert result.returncode == (31 if fail_first else 0)
    assert calls[0] == [
        "buildx",
        "imagetools",
        "create",
        "--prefer-index=false",
        "--tag",
        f"{image}:1.2.3",
        "--tag",
        f"{image}:1.2",
        "--tag",
        f"{image}:latest",
        f"{image}@{cpu}",
    ]
    assert len(calls) == (1 if fail_first else 2)
    if not fail_first:
        assert calls[1] == [
            "buildx",
            "imagetools",
            "create",
            "--prefer-index=false",
            "--tag",
            f"{image}:1.2.3-cuda",
            "--tag",
            f"{image}:1.2-cuda",
            "--tag",
            f"{image}:cuda",
            f"{image}@{cuda}",
        ]
