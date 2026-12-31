"""FastAPI app: JSON under /api, the built page everywhere else."""

from __future__ import annotations

import io
import logging
import sqlite3
import zipfile
from collections.abc import Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, model_validator

from . import auth, config
from .export import export, file_name
from .immich_api import ImmichAPI, ImmichError
from .service import Service, sound_copy
from .store import VIEWS, Conflict
from .tags import Mode

WEB_BUILD = Path(__file__).resolve().parents[2] / "web" / "build"
PAGE = 50

router = APIRouter(prefix="/api")


def service(request: Request) -> Service:
    return request.app.state.service


Svc = Annotated[Service, Depends(service)]


def find(video_id: str, svc: Svc) -> sqlite3.Row:
    video = svc.store.video(video_id)
    if not video:
        raise HTTPException(404, "No such video")
    return video


Video = Annotated[sqlite3.Row, Depends(find)]


def summary(v: sqlite3.Row) -> dict:
    keys = ("id", "file_name", "taken_at", "duration", "state", "error", "review")
    return {**{k: v[k] for k in keys}, "removed": v["missing_since"] is not None}


@router.get("/status")
def status(svc: Svc) -> dict:
    working, voices = svc.store.working(), svc.store.finding_voices()
    problems = [svc.scan_error, svc.store.settings().get("worker_error"), svc.tag_error]
    return {
        "counts": svc.store.counts(),
        "working": working and working["file_name"],
        "finding_voices": voices and voices["file_name"],
        "voices_left": svc.store.voices_left(),
        "loading": svc.transcribing and not working and not voices,
        "seconds_left": svc.store.seconds_left(),
        "last_scan": svc.last_scan,
        "next_scan": svc.next_scan,
        "tag_mode": svc.tagger.mode,
        "problems": [p for p in problems if p],
    }


@router.post("/scan")
def scan(svc: Svc) -> dict:
    svc.scan_soon()
    return {"ok": True}


@router.get("/videos")
def videos(svc: Svc, view: str = "to_review", offset: int = 0, limit: int = PAGE, oldest_first: bool = False) -> dict:
    if view not in VIEWS:
        raise HTTPException(400, "Unknown view")
    limit = min(max(limit, 1), 5000)
    rows = svc.store.view(view, limit + 1, offset, oldest_first)
    return {"videos": [summary(v) for v in rows[:limit]], "more": len(rows) > limit}


@router.get("/search")
def search(svc: Svc, q: str = "", speaker: str = "") -> list[dict]:
    found: dict[str, dict] = {}
    for r in svc.store.search(q, speaker):
        found.setdefault(r["id"], {**summary(r), "lines": []})["lines"].append(
            {"start": r["start"], "text": r["marked"], "speaker": r["speaker"]}
        )
    return list(found.values())


@router.get("/speakers")
def speakers(svc: Svc) -> list[str]:
    return svc.store.speakers()


@router.post("/retry")
def retry_all(svc: Svc) -> dict:
    n = svc.store.retry()
    svc.scan_soon()
    return {"retrying": n}


# ---- one video ---------------------------------------------------------------------


class CueIn(BaseModel):
    start: float = Field(ge=0, allow_inf_nan=False)
    end: float = Field(ge=0, allow_inf_nan=False)
    text: str = Field(max_length=2000)
    words: list[tuple[float, float, float]] = []
    speaker: str | None = Field(None, max_length=100)  # None: not decided, so worked out from the voices

    @model_validator(mode="after")
    def tidy(self) -> CueIn:
        self.text = " ".join(self.text.split())
        if len(self.words) != len(self.text.split()):
            self.words = []
        self.end = max(self.end, self.start)
        if self.speaker is not None:
            self.speaker = " ".join(self.speaker.split())
        return self


class Save(BaseModel):
    version: int
    cues: list[CueIn] = Field(max_length=20_000)


class Version(BaseModel):
    version: int


class Review(BaseModel):
    review: Literal["unreviewed", "in_progress", "done"]
    oldest_first: bool = False  # the order of the list they came from


class FindVoices(Version):
    count: int | None = Field(None, ge=1, le=20)


@router.get("/videos/{video_id}")
def video(v: Video, svc: Svc) -> dict:
    return {
        **summary(v),
        "version": v["version"],
        "cues": svc.store.cues(v["id"]),
        "corrected": svc.store.revision(v["id"]) is not None,
        "voices": v["voices"],
        "voices_error": v["voices_error"],
        "immich_url": f"{svc.cfg.public_url}/photos/{v['id']}",
    }


@router.put("/videos/{video_id}/transcript")
def save(v: Video, body: Save, svc: Svc) -> dict:
    if v["state"] not in ("ready", "no_speech"):
        raise HTTPException(409, "This video hasn't been transcribed yet")
    cues = sorted((c.model_dump(exclude_none=True) for c in body.cues if c.text), key=lambda c: c["start"])
    return {"version": svc.store.save(v["id"], cues, body.version)}


@router.post("/videos/{video_id}/revert")
def revert(v: Video, body: Version, svc: Svc) -> dict:
    return {"version": svc.store.revert(v["id"], body.version)}


@router.put("/videos/{video_id}/review")
def review(v: Video, body: Review, svc: Svc) -> dict:
    """Also says which video to go to next."""
    svc.store.set_review(v["id"], body.review)
    svc.tags_soon()
    return {"next": svc.store.next_to_review(v, body.oldest_first)}


@router.post("/videos/{video_id}/voices")
def find_voices(v: Video, body: FindVoices, svc: Svc) -> dict:
    return {"version": svc.store.find_voices_again(v["id"], body.count, body.version)}


@router.get("/videos/{video_id}/people")
def people(v: Video, svc: Svc) -> dict:
    """Names to offer: who Immich sees in this video, then others named before."""
    here = list(dict.fromkeys(svc.api.people(v["id"]))) if not v["missing_since"] else []
    return {"here": here, "others": [n for n in svc.store.speakers() if n not in here]}


@router.post("/videos/{video_id}/retry")
def retry(v: Video, svc: Svc) -> dict:
    svc.store.retry(v["id"])
    svc.scan_soon()
    return {"ok": True}


Sound = Literal["level", "denoise"]


@router.post("/videos/{video_id}/sound/{sound}")
def make_sound(v: Video, sound: Sound, svc: Svc) -> dict:
    """Ask again until it's ready."""
    return svc.sound(v, sound)


@router.get("/videos/{video_id}/stream")
def stream(v: Video, svc: Svc, range: Annotated[str | None, Header()] = None, sound: Sound | None = None) -> Response:
    """The video, by way of this app, so the API key never reaches the browser."""
    if sound:
        path = sound_copy(svc.env.data_dir, v, sound)
        if not path.exists():
            raise HTTPException(404, "That sound has to be made first")
        path.touch()  # the ones used last are kept longest
        return FileResponse(path, media_type="video/mp4")
    upstream = svc.api.stream(v["id"], range)
    if upstream.is_error and upstream.status_code != 416:
        upstream.close()
        raise HTTPException(502, f"Immich can't play this video (HTTP {upstream.status_code})")
    keep = ("content-type", "content-length", "content-range", "accept-ranges", "etag", "last-modified")
    headers = {k: upstream.headers[k] for k in keep if k in upstream.headers}

    def body() -> Iterator[bytes]:
        try:
            yield from upstream.iter_raw(1 << 16)  # raw, so content-length still matches
        finally:
            upstream.close()  # also when the browser goes away halfway

    return StreamingResponse(body(), upstream.status_code, headers)


@router.get("/videos/{video_id}/thumb")
def thumb(v: Video, svc: Svc) -> Response:
    content, kind = svc.api.thumbnail(v["id"])
    return Response(content, media_type=kind, headers={"cache-control": "private, max-age=86400"})


# ---- export ------------------------------------------------------------------------

TYPES = {"vtt": "text/vtt", "txt": "text/plain", "json": "application/json"}


def attachment(name: str) -> dict[str, str]:
    return {"content-disposition": f"attachment; filename*=UTF-8''{quote(name)}"}


@router.get("/videos/{video_id}/export.{kind}")
def export_one(v: Video, kind: Literal["vtt", "txt", "json"], svc: Svc) -> Response:
    return Response(export(svc.store, v, kind), media_type=TYPES[kind], headers=attachment(file_name(v, kind)))


@router.get("/export.zip")
def export_all(svc: Svc) -> Response:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as z:
        for view in ("to_review", "in_progress", "done", "no_speech", "removed"):
            for v in svc.store.view(view, -1):
                for kind in TYPES if view != "no_speech" else ("json",):
                    z.writestr(f"{kind}/{file_name(v, kind, unique=True)}", export(svc.store, v, kind))
    return Response(buffer.getvalue(), media_type="application/zip", headers=attachment("transcripts.zip"))


# ---- tags --------------------------------------------------------------------------


class TagName(BaseModel):
    name: str = Field(max_length=200)


class TagSettings(BaseModel):
    mode: Mode
    names: dict[Literal["to_review", "done", "no_speech"], str]
    parent: str = Field(max_length=200)


@router.get("/tags")
def tag_choices(svc: Svc) -> dict:
    return svc.tagger.choices(svc.api)


@router.get("/videos/{video_id}/tags")
def video_tags(v: Video, svc: Svc) -> list[dict]:
    return svc.tagger.of_video(svc.api, v["id"])


@router.post("/videos/{video_id}/tags")
def add_tag(v: Video, body: TagName, svc: Svc) -> dict:
    return {"name": svc.tagger.add_own(svc.api, v["id"], body.name)}


@router.delete("/videos/{video_id}/tags/{tag_id}")
def remove_tag(v: Video, tag_id: str, svc: Svc) -> dict:
    svc.tagger.remove_own(svc.api, v["id"], tag_id)
    return {"ok": True}


@router.get("/settings/tags")
def tag_settings(svc: Svc) -> dict:
    changes = svc.tagger.pending()
    return {"mode": svc.tagger.mode, "names": svc.tagger.names(), "parent": svc.tagger.parent, "pending": len(changes), "preview": changes[:20],
            "log": svc.tagger.log()}


@router.put("/settings/tags")
def save_tag_settings(body: TagSettings, svc: Svc) -> dict:
    if len(body.names) != 3:
        raise HTTPException(422, "All three tag names are needed (they can be empty)")
    svc.tagger.configure(body.mode, body.names, body.parent)
    svc.tags_soon()
    return tag_settings(svc)


@router.post("/settings/tags/undo")
def undo_tags(svc: Svc) -> dict:
    return {"removed": svc.tagger.undo_all(svc.api)}


# ---- connection --------------------------------------------------------------------


class Connection(BaseModel):
    immich_url: str = Field(pattern=r"^https?://\S+$")
    immich_public_url: str = Field("", pattern=r"^(https?://\S+)?$")
    immich_api_key: str = ""  # empty: keep the current one


@router.get("/settings/connection")
def connection(svc: Svc) -> dict:
    cfg = svc.cfg
    return {"immich_url": cfg.immich_url, "immich_public_url": cfg.immich_public_url, "has_key": bool(cfg.immich_api_key)}


@router.put("/settings/connection")
def save_connection(body: Connection, svc: Svc) -> dict:
    """Saved only if it works."""
    cfg = svc.cfg
    if not body.immich_api_key and body.immich_url != cfg.immich_url:
        # Otherwise the saved key could be sent to any address someone types here.
        raise HTTPException(400, "Enter the API key again when changing the address")
    key = body.immich_api_key.strip() or cfg.immich_api_key
    api = ImmichAPI(body.immich_url, key, client=svc.client)
    version = api.version()
    next(api.videos(), None)  # proves the key and asset.read
    svc.store.set(immich_url=body.immich_url, immich_public_url=body.immich_public_url or None,
                  **({"immich_api_key": key} if body.immich_api_key else {}))
    svc.scan_soon()
    return {"version": version}


def create_app(cfg: config.Config | None = None, svc: Service | None = None, background: bool = True,
               web_dir: Path = WEB_BUILD) -> FastAPI:
    svc = svc or Service(cfg or config.load())

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        if background:
            svc.start()
        yield
        if background:
            svc.stop()

    app = FastAPI(title="Immich ASR", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None,
                  dependencies=[Depends(auth.require_login)])
    app.state.service = svc
    app.state.auth = auth.Auth(svc)

    def as_json(code: int):
        return lambda _, e: JSONResponse({"detail": str(e)}, code)

    app.add_exception_handler(ImmichError, as_json(502))
    app.add_exception_handler(ValueError, as_json(400))
    app.add_exception_handler(
        Conflict, lambda _, e: JSONResponse({"detail": "This transcript was changed somewhere else. Reload to see it."}, 409)
    )
    app.include_router(auth.router)
    app.include_router(router)

    if (web_dir / "index.html").exists():
        app.mount("/_app", StaticFiles(directory=web_dir / "_app"), name="assets")

        @app.get("/{path:path}", include_in_schema=False)
        def page(path: str) -> FileResponse:
            if path.startswith("api/"):
                raise HTTPException(404, "Not found")
            f = (web_dir / path).resolve()
            return FileResponse(f if path and f.is_file() and f.is_relative_to(web_dir.resolve()) else web_dir / "index.html")

    return app


def main() -> int:
    import uvicorn

    logging.getLogger("httpx").setLevel(logging.WARNING)
    uvicorn.run(create_app(), host="0.0.0.0", port=8080, timeout_graceful_shutdown=3)
    return 0
