from __future__ import annotations

import argparse
import logging
import sys

from . import config


def main() -> int:
    parser = argparse.ArgumentParser(prog="immich-asr", description="Local speech-to-text for videos in Immich")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve", help="run the web app and transcribe new videos")
    commands.add_parser("worker", help="transcribe what is waiting, then exit (serve starts this itself)")
    c = commands.add_parser("clean", help="make a copy of a video with clearer sound (serve starts this itself)")
    c.add_argument("video_id")
    c.add_argument("sound", choices=["level", "denoise"])
    b = commands.add_parser("bench", help="transcribe a few videos and report speed, memory and text")
    b.add_argument("--limit", type=int, default=10, help="how many videos [%(default)s]")
    b.add_argument("--min-seconds", type=float, default=10, help="skip shorter videos [%(default)s]")
    b.add_argument("--seed", type=int, default=1, help="change to test a different sample [%(default)s]")
    b.add_argument("--model", choices=["parakeet-v2", "parakeet-v3"], default="parakeet-v2")
    args = parser.parse_args()

    # Each imported only when needed: the web app shouldn't hold the ML libraries in memory.
    if args.command != "bench":
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
        if args.command == "serve":
            from .web import main as serve

            return serve()
        logging.getLogger("httpx").setLevel(logging.WARNING)
        if args.command == "clean":
            from .cleanup import main as clean

            return clean(args.video_id, args.sound)
        from .worker import main as work

        return work()

    cfg = config.load()
    if not cfg.immich_api_key:
        parser.error("set IMMICH_API_KEY in .env")
    from .bench import bench
    from .immich_api import ImmichAPI, ImmichError
    from .worker import be_nice

    be_nice()
    try:
        return bench(
            ImmichAPI(cfg.immich_url, cfg.immich_api_key),
            public_url=cfg.public_url,
            data_dir=cfg.data_dir,
            model=args.model,
            limit=args.limit,
            min_seconds=args.min_seconds,
            seed=args.seed,
            threads=cfg.threads,
        )
    except ImmichError as e:
        print(f"Immich: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
