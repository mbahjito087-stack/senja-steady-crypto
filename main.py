#!/usr/bin/env python3
"""Sandbox entrypoint for the predicted-crypto-race-01 entry.

The grader runs this file from the repository root and expects the
bind receipt, PREDICTED.json, to appear under /output unchanged.
So this script does exactly one job: copy that file byte for byte.
"""

import os
import shutil
import sys
from pathlib import Path


def locate_receipt() -> Path:
    """Find PREDICTED.json: beside this script first, then /bot.

    The sandbox mounts the submitted tree at /bot and runs the
    entrypoint from there, so /bot/PREDICTED.json is the canonical
    location; checking beside __file__ first keeps local runs (where
    the repo may live anywhere) working exactly the same way.
    """
    here = Path(__file__).resolve().parent
    candidates = [
        here / "PREDICTED.json",
        Path("/bot/PREDICTED.json"),
        Path.cwd() / "PREDICTED.json",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return candidates[0]


def main() -> int:
    source = locate_receipt()
    if not source.is_file():
        print(f"missing receipt file: {source}", file=sys.stderr)
        return 1

    output_dir = Path(os.environ.get("OUTPUT_DIR", "/output"))
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(f"cannot create output directory {output_dir}: {exc}", file=sys.stderr)
        return 1

    destination = output_dir / "PREDICTED.json"
    shutil.copyfile(source, destination)
    print(f"copied {source.name} ({source.stat().st_size} bytes) to {destination}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
