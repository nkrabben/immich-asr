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
    api = ImmichAPI(cfg.immich_url, cfg.immich_api_key)
    try:
        # Slow imports, and one model at a time to save memory.
        if store.counts()["waiting"]:
            from .transcribe import Transcriber

            transcriber = Transcriber(cfg.model, cfg.threads)
            if code := run(store, api, transcriber, transcriber.provenance):
                return code
            del transcriber
        if store.voices_left():
            from .speakers import VoicePrinter

            printer = VoicePrinter(cfg.threads)
            if code := run_voices(store, api, printer, printer.provenance):
                return code
    except Exception as e:  # a video's own problems are handled below, so this is a model
        log.exception("could not load a model")
        store.set(worker_error=f"Could not load the speech model: {str(e)[:300]}")
        return MODEL_ERROR
    store.set(worker_error=None)
    return 0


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



def run_voices(store: Store, api: ImmichAPI, voice_print: Callable[[np.ndarray], np.ndarray], provenance: dict) -> int:
    from .audio import read_audio
    from .speakers import find_turns

    # New videos go first: stop when there are any, and the app starts a new worker.
    while not store.counts()["waiting"] and (video := store.claim_voices()):
        log.info("finding speakers in %s", video["id"])
        try:
            with tempfile.TemporaryDirectory(prefix="immich-asr-") as tmp:
                path = Path(tmp) / "video"
                api.download(video["id"], path)
                audio = read_audio(path)
            turns = [] if audio is None else find_turns(audio, store.cues(video["id"]), voice_print, video["voices_count"])
        except ImmichDown as e:
            log.warning("Immich is unreachable, stopping for now: %s", e)
            store.put_back_voices(video["id"])
            return IMMICH_DOWN
        except Exception as e:
            log.exception("finding speakers failed: %s", video["id"])
            store.fail_voices(video["id"], str(e) or type(e).__name__)
            continue
        store.finish_voices(video["id"], turns, {**provenance, "asked_for": video["voices_count"]})
    return 0
