"""Background loop: look for new videos, run the worker when there's work, keep status tags current."""

from __future__ import annotations

import logging
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta

import httpx

from . import worker
from .config import Config
from .immich_api import ImmichAPI, ImmichError
from .store import Store
from .tags import Tagger

log = logging.getLogger(__name__)

TAG_SECONDS = 20
TAG_RETRY_SECONDS = 300


def start_worker() -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-m", "immich_asr.cli", "worker"])


class Service:
    def __init__(self, cfg: Config, client: httpx.Client | None = None, start_worker=start_worker):
        self.env = cfg
        self.store = Store(cfg.data_dir / "asr.db")
        self.tagger = Tagger(self.store)
        # Generous read timeout: Immich can be slow to start sending a big file.
        self.client = client or httpx.Client(timeout=60)
        self.scan_error: str | None = None
        self.tag_error: str | None = None
        self.last_scan: datetime | None = None
        self.next_scan = datetime.now(UTC)
        self._start_worker = start_worker
        self._proc: subprocess.Popen | None = None
        self._hold = False  # after a problem that isn't one video's fault, wait for the next scan
        self._next_tags = 0.0
        self._stop = threading.Event()
        self._scan_now = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="service", daemon=True)

    @property
    def cfg(self) -> Config:
        return self.env.with_overrides(self.store.settings())

    @property
    def api(self) -> ImmichAPI:
        cfg = self.cfg
        return ImmichAPI(cfg.immich_url, cfg.immich_api_key, client=self.client)

    @property
    def transcribing(self) -> bool:
        return self._proc is not None

    def start(self) -> None:
        self.store.recover()
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5)
        if self._proc:
            self._proc.terminate()  # the video it was on is picked up again at the next start
            self._proc.wait(timeout=5)

    def scan_soon(self) -> None:
        self._scan_now.set()

    def tags_soon(self) -> None:
        self._next_tags = 0

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:  # keep going: the next tick may work
                log.exception("background loop")
            self._stop.wait(1)

    def tick(self) -> None:
        if self._scan_now.is_set() or datetime.now(UTC) >= self.next_scan:
            self._scan_now.clear()
            self._scan()
        self._run_worker()
        if time.monotonic() >= self._next_tags:
            self._sync_tags()

    def _scan(self) -> None:
        self.next_scan = datetime.now(UTC) + timedelta(minutes=self.env.scan_minutes)
        if not self.cfg.immich_api_key:
            self.scan_error = "No Immich API key yet. Add one in Settings."
            return
        try:
            new = self.store.sync_videos(self.api.videos())
        except (ImmichError, RuntimeError, KeyError, ValueError) as e:
            self.scan_error = f"Couldn't list videos: {e}"
            log.warning(self.scan_error)
            return
        log.info("scan: %d new videos", new)
        self.scan_error = None
        self.last_scan = datetime.now(UTC)
        self._hold = False

    def _run_worker(self) -> None:
        if self._proc:
            code = self._proc.poll()
            if code is None:
                return
            self._proc = None
            self._next_tags = 0
            if code in (worker.IMMICH_DOWN, worker.MODEL_ERROR):
                self._hold = True
            elif code != 0:
                log.error("worker stopped with code %s", code)
                if not self.store.working() and not self.store.finding_voices():
                    self._hold = True  # died before it took a video, so it would only do so again
                    self.store.set(worker_error=f"Transcription stopped unexpectedly (code {code}); see the log")
                self.store.fail_working(
                    "Ran out of memory (raise ASR_MEMORY)" if code == -9 else f"Transcription crashed (code {code})"
                )
        if not self._hold and self.cfg.immich_api_key and (self.store.counts()["waiting"] or self.store.voices_left()):
            self._proc = self._start_worker()

    def _sync_tags(self) -> None:
        self._next_tags = time.monotonic() + TAG_SECONDS
        try:
            self.tagger.sync(self.api)
            self.tag_error = None
        except (ImmichError, KeyError, StopIteration) as e:
            self._next_tags = time.monotonic() + TAG_RETRY_SECONDS
            self.tag_error = f"Couldn't update tags in Immich: {e}"
            log.warning(self.tag_error)
