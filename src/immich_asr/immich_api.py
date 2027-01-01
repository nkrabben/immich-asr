"""Immich REST client. The only changes it can make are tags; tags.py decides when.

Routes and fields checked against Immich's OpenAPI spec for 3.4.1 and 4.0.
"""

from __future__ import annotations

import io
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

import httpx

RETRIES = 3
SKIP_BYTES = 4 << 20  # jumps up to this far are read through: cheaper than a new request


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

    @contextmanager
    def open_video(self, asset_id: str) -> Iterator[RemoteVideo]:
        """Read the playable version (Immich's transcode, or the original if it has none) without saving it.

        The transcode is much smaller than a 4K original, and it's what the
        browser plays, so timestamps line up with what you see.
        """
        video = RemoteVideo(self, asset_id)
        try:
            yield video
        finally:
            video.close()
            # FFmpeg can take a lost connection for the end of the file, or for a broken one.
            if video.error:
                raise video.error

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


class RemoteVideo(io.RawIOBase):
    """A video in Immich as a read-only file. Only the part being read is in memory."""

    def __init__(self, api: ImmichAPI, asset_id: str):
        self.error: ImmichError | None = None
        self._api, self._id = api, asset_id
        self._response: httpx.Response | None = None
        self._chunks: Iterator[bytes] = iter(())
        self._buffer = b""
        self._buffer_at = 0  # where in the video the buffer starts
        self._at = 0
        self._size: int | None = None

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._at

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        if whence == io.SEEK_END and self._size is None:
            self._guard(self._fill)
        base = {io.SEEK_SET: 0, io.SEEK_CUR: self._at, io.SEEK_END: self._size or 0}[whence]
        self._at = max(0, base + offset)
        return self._at

    def read(self, size: int = -1) -> bytes:
        if size < 0:
            return self.readall()
        if size == 0:
            return b""
        self._guard(self._fill)
        start = self._at - self._buffer_at
        data = self._buffer[start : start + size]
        self._at += len(data)
        return data

    def readinto(self, target: memoryview) -> int:
        data = self.read(len(target))
        target[: len(data)] = data
        return len(data)

    def close(self) -> None:
        self._drop()
        super().close()

    def _guard(self, step) -> None:
        try:
            step()
        except ImmichError as e:
            self.error = e
            raise

    def _drop(self) -> None:
        if self._response:
            self._response.close()
        self._response = None

    def _fill(self) -> None:
        """Get the buffer to where we are, unless that's past the end."""
        last = ""
        failures = 0
        while self._size is None or self._at < self._size:
            end = self._buffer_at + len(self._buffer)
            if self._buffer_at <= self._at < end:
                return
            try:
                if self._response is None or not end <= self._at <= end + SKIP_BYTES:
                    self._connect()
                else:
                    self._buffer, self._buffer_at = next(self._chunks), end
                    failures = 0
                    continue
            except StopIteration:
                last = "the video ended early"
            except (httpx.TransportError, ImmichDown) as e:
                last = str(e) or type(e).__name__
            else:
                continue
            self._drop()
            failures += 1
            if failures >= RETRIES:
                raise ImmichDown(f"reading video {self._id} failed after {RETRIES} tries: {last}")
            time.sleep(self._api.backoff * 2 ** (failures - 1))
        self._buffer, self._buffer_at = b"", self._at

    def _connect(self) -> None:
        self._drop()
        r = self._api.stream(self._id, f"bytes={self._at}-")
        self._response = r
        if r.is_error:
            r.read()
            kind = ImmichDown if r.status_code == 429 or r.status_code >= 500 else ImmichError
            raise kind(f"reading video {self._id}: HTTP {r.status_code} {r.text[:200]}")
        if r.status_code == 206:
            size = int(r.headers["content-range"].rpartition("/")[2])
        elif self._at == 0:
            size = int(r.headers["content-length"])
        else:
            raise ImmichError("Immich (or a proxy before it) doesn't support reading parts of a video")
        if self._size not in (None, size):
            raise ImmichError("The video changed in Immich while it was being read")
        self._size = size
        self._chunks = r.iter_bytes()  # as they come, so a lost connection loses nothing
        self._buffer, self._buffer_at = b"", self._at
