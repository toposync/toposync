"""Bind an isolated CUDA probe to attested, immutable Docker candidates."""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

if __package__:
    from .promote_docker_images import IMAGE, Registry, check_digest, version_tuple
else:
    from promote_docker_images import IMAGE, Registry, check_digest, version_tuple

REPOSITORY = "toposync/toposync"
WORKFLOW = ".github/workflows/docker-publish.yml"


def check_probe(result: dict) -> None:
    kernel = result.get("kernel") or {}
    if not (
        result.get("state") == "passed"
        and result.get("reason") == "numerical_result_and_kernel_verified"
        and result.get("provider") == "CUDAExecutionProvider"
        and kernel.get("provider") == "CUDAExecutionProvider"
        and kernel.get("operator") == "MatMul"
        and kernel.get("events", 0) > 0
    ):
        raise ValueError("The CUDA MatMul probe did not pass")


def candidates(run: str, version: str, revision: str) -> dict:
    version_tuple(version)
    if not re.fullmatch(r"[0-9a-f]{40}", revision) or not re.fullmatch(
        r"[1-9][0-9]*-[1-9][0-9]*", run
    ):
        raise ValueError("Provide a full Git revision and RUN_ID-ATTEMPT")
    run_id, attempt = run.split("-")
    endpoint = f"repos/{REPOSITORY}/actions/runs/{run_id}/attempts/{attempt}"
    info = json.loads(subprocess.check_output(["gh", "api", endpoint]))
    tag = "toposync-v" + version
    if (info["event"], info["path"], info["head_branch"], info["head_sha"]) != (
        "push",
        WORKFLOW,
        tag,
        revision,
    ):
        raise ValueError("Expected the original Docker release tag push")
    jobs = json.loads(subprocess.check_output(["gh", "api", endpoint + "/jobs"]))["jobs"]
    if not any(j["name"] == "candidate" and j["conclusion"] == "success" for j in jobs):
        raise ValueError("The original candidate job must have passed")
    registry = Registry()
    values = dict(run=run, version=version, revision=revision)
    for variant in ("cpu", "cuda"):
        digest = check_digest(registry.resolve(f"candidate-{run}-{variant}") or "")
        subprocess.run(
            [
                "gh",
                "attestation",
                "verify",
                f"oci://{IMAGE}@{digest}",
                "--repo",
                REPOSITORY,
                "--signer-workflow",
                f"{REPOSITORY}/{WORKFLOW}",
                "--source-ref",
                f"refs/tags/{tag}",
                "--source-digest",
                revision,
            ],
            check=True,
            stdout=subprocess.DEVNULL,
        )
        values[variant] = digest
    return values


def signature(data: dict, *, private_key: Path | None = None, proof: str = "") -> str:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        payload = root / "payload"
        payload.write_text(json.dumps({"scope": IMAGE + "/cuda-matmul/v1", **data}, sort_keys=True))
        command = ["openssl", "pkeyutl", "-rawin", "-in", str(payload)]
        if private_key is not None:
            if private_key.is_symlink() or private_key.stat().st_mode & 0o077:
                raise ValueError("Use an owner-only signing key outside the checkout")
            signed = subprocess.check_output([*command, "-sign", "-inkey", str(private_key)])
            return base64.b64encode(signed).decode("ascii")
        public = root / "public.pem"
        public.write_text(os.environ["TOPOSYNC_CUDA_PUBLIC_KEY"])
        binary = root / "signature"
        binary.write_bytes(base64.b64decode(proof, validate=True))
        subprocess.run(
            [*command, "-verify", "-pubin", "-inkey", str(public), "-sigfile", str(binary)],
            check=True,
        )
        return proof


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--run", required=True, help="Original tag push RUN_ID-ATTEMPT")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--probe",
        type=Path,
        help="Trusted executable taking one immutable image and returning probe JSON",
    )
    mode.add_argument(
        "--verify", action="store_true", help="Validate the signed receipt in Actions"
    )
    parser.add_argument("--key", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if not args.verify:
        checkout = Path(__file__).resolve().parents[1]
        if (
            not args.key
            or not args.output
            or any(path.resolve().is_relative_to(checkout) for path in (args.key, args.output))
        ):
            parser.error("Provide --key and a new --output file outside the checkout")
        if args.output.exists():
            parser.error("Choose a new receipt path")
    data = candidates(args.run, args.version, args.revision)
    if args.verify:
        signature(data, proof=os.environ["CUDA_SIGNATURE"])
        for variant in ("cpu", "cuda"):
            expected = os.getenv(variant.upper() + "_DIGEST")
            if expected is not None and expected != data[variant]:
                raise ValueError("Signed digests changed after the candidate checks")
        with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
            for variant in ("cpu", "cuda"):
                print(f"{variant}={data[variant]}", file=output)
        print("Verified signature and provenance for the original candidate pair")
    else:
        result = json.loads(
            subprocess.check_output(
                [str(args.probe.resolve()), f"{IMAGE}@{data['cuda']}"], timeout=1200
            )
        )
        check_probe(result)
        proof = signature(data, private_key=args.key)
        with os.fdopen(
            os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w"
        ) as output:
            json.dump(
                {"version": args.version, "candidate_run": args.run, "cuda_signature": proof},
                output,
            )
        print(json.dumps({**data, "kernel": result["kernel"]}))


if __name__ == "__main__":
    main()
