from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser(prog="immich-asr", description="Local speech-to-text for videos in Immich")
    commands = parser.add_subparsers(dest="command", required=True)
    b = commands.add_parser("bench", help="transcribe a few videos and report speed, memory and text")
    b.add_argument("--limit", type=int, default=10, help="how many videos [%(default)s]")
    b.add_argument("--min-seconds", type=float, default=10, help="skip shorter videos [%(default)s]")
    b.add_argument("--seed", type=int, default=1, help="change to test a different sample [%(default)s]")
    b.add_argument("--model", choices=["parakeet-v2", "parakeet-v3"], default="parakeet-v2")
    args = parser.parse_args()

    missing = [name for name in ("IMMICH_URL", "IMMICH_API_KEY") if not os.environ.get(name)]
    if missing:
        parser.error(f"set {' and '.join(missing)} in .env")
    url = os.environ["IMMICH_URL"]
    os.nice(10)  # leave the CPU to Immich when it wants it

    # Imported here so --help and setup errors don't wait for the ML libraries.
    from .bench import bench
    from .immich_api import ImmichAPI, ImmichError

    try:
        return bench(
            ImmichAPI(url, os.environ["IMMICH_API_KEY"]),
            public_url=os.environ.get("IMMICH_PUBLIC_URL") or url,
            data_dir=Path(os.environ.get("DATA_DIR", "data")),
            model=args.model,
            limit=args.limit,
            min_seconds=args.min_seconds,
            seed=args.seed,
            threads=int(os.environ.get("ASR_CPUS") or 3),
        )
    except ImmichError as e:
        print(f"Immich: {e}", file=sys.stderr)
        return 1
