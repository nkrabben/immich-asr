"""A stand-in Immich with just the routes this app uses. As a server: python -m tests.fake_immich PORT FILE..."""

from __future__ import annotations

import json
import re
import sys
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx

KEY = "test-key"


class FakeImmich:
    def __init__(self):
        self.videos: dict[str, dict] = {}
        self.files: dict[str, bytes] = {}
        self.tag_ids: dict[str, str] = {}
        self.on: set[tuple[str, str]] = set()  # (tag id, video id)
        self.down = False
        self.writes: list[str] = []

    def add(self, name: str, content: bytes = b"0123456789", duration: float = 20, taken: str = "2024-01-01T00:00:00Z") -> str:
        i = str(uuid.uuid4())
        self.videos[i] = {"id": i, "originalFileName": name, "checksum": "c2hh", "localDateTime": taken,
                          "duration": int(duration * 1000), "visibility": "timeline", "isTrashed": False}
        self.files[i] = content
        return i

    def make_tag(self, path: str) -> str:
        parts = path.split("/")
        for n in range(1, len(parts) + 1):
            self.tag_ids.setdefault("/".join(parts[:n]), str(uuid.uuid4()))
        return self.tag_ids[path]

    def tags_on(self, video: str) -> set[str]:
        return {name for name, i in self.tag_ids.items() if (i, video) in self.on}

    def _tag(self, name: str) -> dict:
        return {"id": self.tag_ids[name], "name": name.split("/")[-1], "value": name}

    def __call__(self, r: httpx.Request) -> httpx.Response:
        path, method = r.url.path, r.method
        body = json.loads(r.content) if r.content else {}
        if self.down:
            return httpx.Response(503)
        if path == "/api/server/version":
            return httpx.Response(200, json={"major": 4, "minor": 0, "patch": 1})
        if r.headers.get("x-api-key") != KEY:
            return httpx.Response(401, json={"message": "Invalid API key"})
        if path == "/api/search/metadata":
            return httpx.Response(200, json={"assets": {"items": list(self.videos.values()), "nextCursor": None}})
        if path == "/api/tags" and method == "GET":
            return httpx.Response(200, json=[self._tag(n) for n in self.tag_ids])
        if path == "/api/tags" and method == "PUT":
            for t in body["tags"]:
                self.make_tag(t)
            return httpx.Response(200, json=[self._tag(t) for t in body["tags"]])
        if m := re.fullmatch(r"/api/tags/([^/]+)/assets", path):
            tag = m[1]
            if tag not in self.tag_ids.values():
                return httpx.Response(400, json={"message": "Not found or no tag.asset access"})
            out = []
            for v in body["ids"]:
                has, add = (tag, v) in self.on, method == "PUT"
                self.writes.append(f"{method} {next(n for n, i in self.tag_ids.items() if i == tag)}")
                (self.on.add if add else self.on.discard)((tag, v))
                out.append({"id": v, "success": True} if has != add
                           else {"id": v, "success": False, "error": "duplicate" if add else "not_found"})
            return httpx.Response(200, json=out)
        if m := re.fullmatch(r"/api/assets/([^/]+)(/.*)?", path):
            v, rest = m[1], m[2]
            if v not in self.videos:
                return httpx.Response(404, json={"message": "Not found"})
            if rest is None:
                return httpx.Response(200, json={"people": [], **self.videos[v], "tags": [self._tag(n) for n in self.tags_on(v)]})
            if rest == "/thumbnail":
                svg = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 9"><rect width="16" height="9" fill="#678"/></svg>'
                return httpx.Response(200, content=svg, headers={"content-type": "image/svg+xml"})
            if rest == "/video/playback":
                data, headers = self.files[v], {"content-type": "video/mp4", "accept-ranges": "bytes"}
                if m := re.fullmatch(r"bytes=(\d+)-(\d*)", r.headers.get("range", "")):
                    a, b = int(m[1]), int(m[2] or len(data) - 1)
                    headers["content-range"] = f"bytes {a}-{b}/{len(data)}"
                    status, data = 206, data[a : b + 1]
                else:
                    status = 200
                headers["content-length"] = str(len(data))
                # A stream, like the real thing: content= would count as read already.
                return httpx.Response(status, stream=httpx.ByteStream(data), headers=headers)
        return httpx.Response(404, json={"message": f"fake has no {method} {path}"})

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self))


def serve(fake: FakeImmich, port: int) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def handle_any(self) -> None:
            content = self.rfile.read(int(self.headers.get("content-length") or 0))
            r = fake(httpx.Request(self.command, f"http://fake{self.path}", headers=dict(self.headers), content=content))
            self.send_response(r.status_code)
            for k, v in r.headers.items():
                self.send_header(k, v)
            self.end_headers()
            try:
                self.wfile.write(r.read())
            except (BrokenPipeError, ConnectionResetError):
                pass  # browsers drop video requests all the time

        do_GET = do_POST = do_PUT = do_DELETE = handle_any

        def log_message(self, *_: object) -> None:
            pass

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


if __name__ == "__main__":
    fake = FakeImmich()
    for n, f in enumerate(sys.argv[2:]):
        fake.add(Path(f).name + ".mp4", Path(f).read_bytes(), taken=f"2024-01-{n + 1:02d}T00:00:00Z")
    serve(fake, int(sys.argv[1])).serve_forever()
