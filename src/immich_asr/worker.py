"""Transcribes everything that is waiting, then exits.

It's a separate process so the model's memory is given back between batches,
and so running out of memory takes down this process and not the web app.
"""

from __future__ import annotations

import logging
import os
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

import numpy as np

from . import config
from .immich_api import ImmichAPI, ImmichDown
from .store import Store

log = logging.getLogger(__name__)

IMMICH_DOWN = 3
MODEL_ERROR = 4


def be_nice() -> None:
    os.nice(10)
    try:
        # If memory runs out, the kernel should pick this process, not the web app.
        Path("/proc/self/oom_score_adj").write_text("1000")
    except OSError:
        pass


def main() -> int:
    be_nice()
    store = Store(config.load().data_dir / "asr.db")
    cfg = config.load().with_overrides(store.settings())
    from .transcribe import Transcriber  # slow import

    try:
        transcriber = Transcriber(cfg.model, cfg.threads)
    except Exception as e:
        log.exception("could not load the model")
        store.set(worker_error=f"Could not load the speech model: {str(e)[:300]}")
        return MODEL_ERROR
    store.set(worker_error=None)
    return run(store, ImmichAPI(cfg.immich_url, cfg.immich_api_key), transcriber, transcriber.provenance)


def run(store: Store, api: ImmichAPI, transcribe: Callable[[np.ndarray], list], provenance: dict) -> int:
    from .audio import SAMPLE_RATE, read_audio

    while video := store.claim():
        log.info("transcribing %s", video["id"])
        try:
            with tempfile.TemporaryDirectory(prefix="immich-asr-") as tmp:
                path = Path(tmp) / "video"
                api.download(video["id"], path)
                started = time.perf_counter()
                audio = read_audio(path)
            cues = [] if audio is None else [c.compact() for c in transcribe(audio)]
        except ImmichDown as e:
            log.warning("Immich is unreachable, stopping for now: %s", e)
            store.put_back(video["id"])
            return IMMICH_DOWN
        except Exception as e:  # any other problem is this video's own; go on with the rest
            log.exception("failed: %s", video["id"])
            store.fail(video["id"], str(e) or type(e).__name__)
            continue
        store.finish(
            video,
            cues,
            provenance,
            audio_seconds=0 if audio is None else len(audio) / SAMPLE_RATE,
            seconds=time.perf_counter() - started,
            note="No audio track" if audio is None else None,
        )
    return 0

