#!/usr/bin/env python3
"""Check every first-party extension independently of the application bundles."""

import tempfile
from pathlib import Path

if __package__:
    from . import toposync_distribution as distribution
else:
    import toposync_distribution as distribution


def main() -> int:
    folders = sorted(
        path.parent for path in (distribution.ROOT / "extensions").glob("*/pyproject.toml")
    )
    with tempfile.TemporaryDirectory(prefix="toposync-ext-wheels-") as tmp:
        output = Path(tmp)
        distribution.build_wheelhouse(output, folders)
        expected = distribution.contract("extensions", folders)
        for file in distribution.verify_wheelhouse(output, expected):
            print(f"[ok] {file.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
