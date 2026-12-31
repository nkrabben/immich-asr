"""Immich REST client. The only changes it can make are tags; tags.py decides when.

Routes and fields checked against Immich's OpenAPI spec for 3.4.1 and 4.0.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

RETRIES = 3


class ImmichError(RuntimeError):
    pass


class ImmichDown(ImmichError):
    """Unreachable or overloaded: worth trying again later."""


@dataclass(frozen=True)
class Video:
    id: str
    file_name: str
    checksum: str  # Immich's SHA-1 of the original, base64
    taken_at: str
    duration: float  # seconds; 0 if Immich doesn't know


class ImmichAPI:
    def __init__(self, base_url: str, api_key: str, client: httpx.Client | None = None, backoff: float = 0.5):
        self.base = base_url.rstrip("/")
        self.client = client or httpx.Client(timeout=60)
        self.backoff = backoff
        self._headers = {"x-api-key": api_key}  # kept off the repr

    def __repr__(self) -> str:
        return f"ImmichAPI({self.base!r})"

    def _request(self, method: str, path: str, **kw: Any) -> httpx.Response:
        last = ""
        for attempt in range(RETRIES):
            if attempt:
                time.sleep(self.backoff * 2 ** (attempt - 1))
            try:
                r = self.client.request(method, f"{self.base}{path}", headers=self._headers, **kw)
            except httpx.TransportError as e:
                last = str(e) or type(e).__name__
                continue
            if r.status_code == 429 or r.status_code >= 500:
                last = f"HTTP {r.status_code}"
                continue
            if r.is_error:
                raise ImmichError(f"{method} {path}: HTTP {r.status_code} {r.text[:200]}")
            return r
        raise ImmichDown(f"{method} {path} failed after {RETRIES} tries: {last}")

    def _json(self, method: str, path: str, **kw: Any) -> Any:
        return self._request(method, path, **kw).json()

    def version(self) -> str:
        v = self._json("GET", "/api/server/version")
        return f"{v['major']}.{v['minor']}.{v['patch']}"

    def videos(self) -> Iterator[Video]:
        """Every video this key's user can see, without the hidden motion halves of live photos."""
        body: dict[str, Any] = {"type": "VIDEO", "size": 1000}
        while True:
            assets = self._json("POST", "/api/search/metadata", json=body)["assets"]
            for a in assets["items"]:
                if a.get("visibility") == "hidden" or a.get("isTrashed"):
                    continue
                yield Video(
                    id=a["id"],
                    file_name=a["originalFileName"],
                    checksum=a["checksum"],
                    taken_at=a["localDateTime"],
                    duration=(a.get("duration") or 0) / 1000,
                )
            # nextPage is deprecated since 3.2 in favour of nextCursor.
            if cursor := assets.get("nextCursor"):
                body = {**body, "cursor": cursor}
            elif page := assets.get("nextPage"):
                body = {**body, "page": int(page)}
            else:
                return

    def download(self, asset_id: str, dest: Path) -> int:
        """Save the playable version (Immich's transcode, or the original if it has none).

        The transcode is much smaller than a 4K original, and it's what the
        browser plays, so timestamps line up with what you see.
        """
        size = 0
        path = f"/api/assets/{asset_id}/video/playback"
        try:
            with self.client.stream("GET", f"{self.base}{path}", headers=self._headers, follow_redirects=True) as r:
                if r.is_error:
                    r.read()
                    kind = ImmichDown if r.status_code == 429 or r.status_code >= 500 else ImmichError
                    raise kind(f"GET {path}: HTTP {r.status_code} {r.text[:200]}")
                with dest.open("wb") as f:
                    for chunk in r.iter_bytes(1 << 20):
                        size += f.write(chunk)
        except httpx.TransportError as e:
            raise ImmichDown(f"GET {path}: {e or type(e).__name__}") from e
        return size

    def stream(self, asset_id: str, byte_range: str | None) -> httpx.Response:
        """The playable video, still open: the caller reads and closes it. Ranges make seeking work."""
        headers = {**self._headers, **({"Range": byte_range} if byte_range else {})}
        path = f"/api/assets/{asset_id}/video/playback"
        try:
            request = self.client.build_request("GET", f"{self.base}{path}", headers=headers)
            return self.client.send(request, stream=True, follow_redirects=True)
        except httpx.TransportError as e:
            raise ImmichDown(f"GET {path}: {e or type(e).__name__}") from e

    def thumbnail(self, asset_id: str) -> tuple[bytes, str]:
        r = self._request("GET", f"/api/assets/{asset_id}/thumbnail", params={"size": "thumbnail"})
        return r.content, r.headers.get("content-type", "image/webp")

    # ---- tags -----------------------------------------------------------------

    def tags(self) -> dict[str, str]:
        """Full tag path -> id."""
        return {t["value"]: t["id"] for t in self._json("GET", "/api/tags")}

    def asset_tags(self, asset_id: str) -> dict[str, str]:
        return {t["value"]: t["id"] for t in self._json("GET", f"/api/assets/{asset_id}").get("tags") or []}

    def people(self, asset_id: str) -> list[str]:
        """Names of the people Immich recognised in a video."""
        found = self._json("GET", f"/api/assets/{asset_id}").get("people") or []
        return [p["name"] for p in found if p.get("name") and not p.get("isHidden")]

    def upsert_tag(self, path: str) -> str:
        """Find or create a tag by its full path, with its parents. Returns the id."""
        found = self._json("PUT", "/api/tags", json={"tags": [path]})
        return next(t["id"] for t in found if t["value"] == path)

    def tag(self, tag_id: str, asset_id: str) -> bool:
        """True if we added it, False if the video already had it."""
        return self._tag_change("PUT", tag_id, asset_id, already="duplicate")

    def untag(self, tag_id: str, asset_id: str) -> bool:
        return self._tag_change("DELETE", tag_id, asset_id, already="not_found")

    def _tag_change(self, method: str, tag_id: str, asset_id: str, already: str) -> bool:
        reply = self._json(method, f"/api/tags/{tag_id}/assets", json={"ids": [asset_id]})
        result = next((x for x in reply if x.get("id") == asset_id), None)
        if result is None:
            raise ImmichError("Immich's reply didn't mention this video")
        if result["success"]:
            return True
        if result.get("error") == already:
            return False
        raise ImmichError(f"Immich refused the tag change: {result.get('error')}")
