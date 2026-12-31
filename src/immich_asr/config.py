"""Settings. The environment gives the defaults; Immich's address and key can be changed in the app."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path

# Fields the app can override -> the environment variable behind each.
CONNECTION = {
    "immich_url": "IMMICH_URL",
    "immich_public_url": "IMMICH_PUBLIC_URL",
    "immich_api_key": "IMMICH_API_KEY",
}


@dataclass(frozen=True)
class Config:
    data_dir: Path
    immich_url: str
    immich_public_url: str
    immich_api_key: str = field(repr=False)
    app_password: str = field(repr=False)
    auth_disabled: bool
    model: str
    threads: int
    scan_minutes: float

    @property
    def public_url(self) -> str:
        return (self.immich_public_url or self.immich_url).rstrip("/")

    def with_overrides(self, saved: Mapping[str, str]) -> Config:
        return replace(self, **{k: v for k, v in saved.items() if k in CONNECTION and v})


def thread_count(setting: str | None) -> int:
    """One per CPU unless set lower: more threads than CPUs only slows it down."""
    available = len(os.sched_getaffinity(0))
    return max(1, min(int(setting), available)) if setting else available


def load(env: Mapping[str, str] | None = None) -> Config:
    e = os.environ if env is None else env
    return Config(
        data_dir=Path(e.get("DATA_DIR") or "data"),
        immich_url=e.get("IMMICH_URL") or "http://immich-server:2283",
        immich_public_url=e.get("IMMICH_PUBLIC_URL") or "",
        immich_api_key=e.get("IMMICH_API_KEY") or "",
        app_password=e.get("APP_PASSWORD") or "",
        auth_disabled=(e.get("AUTH_DISABLED") or "").strip().lower() in ("1", "true", "yes", "on"),
        model=e.get("ASR_MODEL") or "parakeet-v2",
        threads=thread_count(e.get("ASR_CPUS")),
        scan_minutes=float(e.get("SCAN_MINUTES") or 60),
    )
