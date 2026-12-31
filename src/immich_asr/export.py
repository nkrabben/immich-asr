"""Transcripts as files."""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import PurePath

from .store import Store


def _time(seconds: float) -> str:
    ms = round(seconds * 1000)
    return f"{ms // 3_600_000:02d}:{ms // 60_000 % 60:02d}:{ms // 1000 % 60:02d}.{ms % 1000:03d}"


def _vtt(cues: list[dict]) -> str:
    # WebVTT gives these three characters a meaning.
    def escape(text: str) -> str:
        return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    def line(cue: dict) -> str:
        who = cue.get("speaker")
        return (f"<v {escape(who)}>" if who else "") + escape(cue["text"])

    blocks = [f"{_time(c['start'])} --> {_time(max(c['end'], c['start'] + 0.1))}\n{line(c)}\n" for c in cues]
    return "\n".join(["WEBVTT\n", *blocks])


def _txt(cues: list[dict]) -> str:
    """A name goes before its first line, not before every line."""
    out, last = [], ""
    for cue in cues:
        who = cue.get("speaker", "")
        if who != last:
            out.append(f"\n{who}:" if who else "")
        out.append(cue["text"])
        last = who
    return "\n".join(out).strip() + "\n"


def export(store: Store, video: sqlite3.Row, kind: str) -> str:
    cues = store.cues(video["id"])
    if kind == "vtt":
        return _vtt(cues)
    if kind == "txt":
        return _txt(cues)
    original, revision, voices = store.original(video["id"]), store.revision(video["id"]), store.voices(video["id"])
    record = {
        "immich_asset_id": video["id"],
        "file_name": video["file_name"],
        "original_checksum_sha1_base64": original["checksum"] if original else video["checksum"],
        "taken_at": video["taken_at"],
        "duration_seconds": video["duration"],
        "review": video["review"],
        # Only the English model tells us the language; v3 detects it without saying.
        "language": "en" if original and "-v2" in str(original["provenance"].get("model")) else None,
        "transcribed_at": original and original["created_at"],
        "provenance": original and original["provenance"],
        "word_format": ["start", "end", "confidence"],
        "original": original["cues"] if original else [],
        "corrected_at": revision and revision["updated_at"],
        "corrected": revision and cues,
        "voices": voices and {k: voices[k] for k in ("created_at", "provenance", "turns")},
    }
    return json.dumps(record, indent=1, ensure_ascii=False)


def file_name(video: sqlite3.Row, kind: str, unique: bool = False) -> str:
    """Safe on any file system. Camera names repeat, so bulk exports add part of the id."""
    stem = re.sub(r"[^\w.\- ]", "_", PurePath(video["file_name"]).stem).strip(". ") or "video"
    return f"{stem}{'-' + video['id'][:8] if unique else ''}.{kind}"
