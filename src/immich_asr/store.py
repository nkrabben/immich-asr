"""SQLite storage.

`transcripts` holds what the model produced and is never updated. Corrections
go to `revisions`, dated; the newest revision is the current text. `voices`
holds who seemed to be speaking when.

A line ("cue") is {"start", "end", "text", "words"}. `words` is a compact
[start, end, confidence] per space-separated word of the text, or empty when an
edit changed the number of words and they no longer line up. "speaker" is there
once someone has saved the line; until then it is worked out from `voices`.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .immich_api import Video

SCHEMA = """
CREATE TABLE IF NOT EXISTS videos (
    id TEXT PRIMARY KEY,
    file_name TEXT NOT NULL,
    checksum TEXT NOT NULL,
    taken_at TEXT NOT NULL,
    duration REAL NOT NULL,
    state TEXT NOT NULL DEFAULT 'waiting',      -- waiting, working, ready, no_speech, failed
    error TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    review TEXT NOT NULL DEFAULT 'unreviewed',  -- unreviewed, in_progress, done
    version INTEGER NOT NULL DEFAULT 0,         -- goes up with every change to the text
    missing_since TEXT                          -- set when Immich stops listing it
);
CREATE TABLE IF NOT EXISTS transcripts (
    id INTEGER PRIMARY KEY,
    video_id TEXT NOT NULL REFERENCES videos(id),
    created_at TEXT NOT NULL,
    checksum TEXT NOT NULL,
    provenance TEXT NOT NULL,
    audio_seconds REAL NOT NULL,
    seconds REAL NOT NULL,
    cues TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS revisions (
    id INTEGER PRIMARY KEY,
    video_id TEXT NOT NULL REFERENCES videos(id),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    kind TEXT NOT NULL,                         -- edit, revert, speakers
    cues TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS voices (
    id INTEGER PRIMARY KEY,
    video_id TEXT NOT NULL REFERENCES videos(id),
    created_at TEXT NOT NULL,
    provenance TEXT NOT NULL,
    turns TEXT NOT NULL                         -- [start, end, speaker number]
);
CREATE TABLE IF NOT EXISTS applied_tags (       -- what is on the video because of this app
    video_id TEXT NOT NULL,
    tag_id TEXT NOT NULL,
    name TEXT NOT NULL,
    kind TEXT NOT NULL,                         -- status, own
    ours INTEGER NOT NULL,                      -- 0: it was there already, so never remove it
    PRIMARY KEY (video_id, tag_id)
);
CREATE TABLE IF NOT EXISTS tag_log (
    id INTEGER PRIMARY KEY,
    at TEXT NOT NULL,
    video_id TEXT NOT NULL,
    action TEXT NOT NULL,                       -- add, remove
    name TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS transcripts_video ON transcripts(video_id);
CREATE INDEX IF NOT EXISTS revisions_video ON revisions(video_id);
CREATE INDEX IF NOT EXISTS voices_video ON voices(video_id);
"""

LINES = """CREATE VIRTUAL TABLE lines USING fts5(
    text, video_id UNINDEXED, start UNINDEXED, speaker UNINDEXED, tokenize = 'porter unicode61 remove_diacritics 2'
)"""

# Added to `videos` after the first release.
NEW_COLUMNS = {
    "voices": "TEXT NOT NULL DEFAULT 'waiting'",  # finding speakers: waiting, working, done, failed
    "voices_error": "TEXT",
    "voices_attempts": "INTEGER NOT NULL DEFAULT 0",
    "voices_count": "INTEGER",  # how many people, if someone said so
}
VOICES_DUE = "missing_since IS NULL AND state = 'ready' AND voices = 'waiting'"

# Videos gone from Immich only show under "removed": they can't be played.
VIEWS = {
    "to_review": "missing_since IS NULL AND state = 'ready' AND review = 'unreviewed'",
    "in_progress": "missing_since IS NULL AND state = 'ready' AND review = 'in_progress'",
    "done": "missing_since IS NULL AND state = 'ready' AND review = 'done'",
    "no_speech": "missing_since IS NULL AND state = 'no_speech'",
    "failed": "missing_since IS NULL AND state = 'failed'",
    "waiting": "missing_since IS NULL AND state IN ('waiting', 'working')",
    "removed": "missing_since IS NOT NULL AND state = 'ready'",
}
MAX_ATTEMPTS = 3
# Autosave writes every few seconds; saves this close together are one revision.
SAME_EDIT = timedelta(minutes=10)


class Conflict(RuntimeError):
    """The text changed since the browser loaded it."""


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        with self.tx() as c:
            c.execute("PRAGMA journal_mode = WAL")
        with self._connection() as c:
            c.executescript(SCHEMA)
        self._upgrade()

    def _upgrade(self) -> None:
        with self.tx(write=True) as c:
            have = {r["name"] for r in c.execute("PRAGMA table_info(videos)")}
            for name, kind in NEW_COLUMNS.items():
                if name not in have:
                    c.execute(f"ALTER TABLE videos ADD COLUMN {name} {kind}")
            if "speaker" not in {r["name"] for r in c.execute("PRAGMA table_info(lines)")}:
                c.execute("DROP TABLE IF EXISTS lines")
                c.execute(LINES)
                for r in c.execute("SELECT id FROM videos").fetchall():
                    _index(c, r["id"], _current(c, r["id"]))

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        c = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        c.row_factory = sqlite3.Row
        try:
            yield c
        finally:
            c.close()

    @contextmanager
    def tx(self, write: bool = False) -> Iterator[sqlite3.Connection]:
        """Reads by default. With write=True, everything inside happens or nothing does."""
        with self._connection() as c:
            if not write:
                yield c
                return
            c.execute("BEGIN IMMEDIATE")
            try:
                yield c
            except BaseException:
                c.execute("ROLLBACK")
                raise
            c.execute("COMMIT")

    # ---- settings ---------------------------------------------------------------

    def settings(self) -> dict[str, str]:
        with self.tx() as c:
            return dict(c.execute("SELECT key, value FROM settings").fetchall())

    def set(self, **values: str | None) -> None:
        with self.tx(write=True) as c:
            for key, value in values.items():
                if value is None:
                    c.execute("DELETE FROM settings WHERE key = ?", (key,))
                else:
                    c.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)", (key, value))

    # ---- the queue --------------------------------------------------------------

    def sync_videos(self, found: Iterable[Video]) -> int:
        """Match our list to Immich's. Returns how many are new. Transcripts are never deleted."""
        found = {v.id: v for v in found}
        with self.tx(write=True) as c:
            known = {r["id"] for r in c.execute("SELECT id FROM videos")}
            if known and not found:
                # More likely a wrong key than an emptied library.
                raise RuntimeError("Immich returned no videos at all. Is this the right API key?")
            c.executemany(
                """INSERT INTO videos (id, file_name, checksum, taken_at, duration) VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET file_name = excluded.file_name, checksum = excluded.checksum,
                       taken_at = excluded.taken_at, duration = excluded.duration, missing_since = NULL""",
                [(v.id, v.file_name, v.checksum, v.taken_at, v.duration) for v in found.values()],
            )
            c.executemany(
                "UPDATE videos SET missing_since = ? WHERE id = ? AND missing_since IS NULL",
                [(now(), i) for i in known - found.keys()],
            )
            return len(found.keys() - known)

    def claim(self) -> sqlite3.Row | None:
        """Take the next video to transcribe, newest first."""
        with self.tx(write=True) as c:
            return c.execute(
                """UPDATE videos SET state = 'working', error = NULL, attempts = attempts + 1 WHERE id = (
                       SELECT id FROM videos WHERE state = 'waiting' AND missing_since IS NULL
                       ORDER BY taken_at DESC, id LIMIT 1)
                   RETURNING *"""
            ).fetchone()

    def put_back(self, video_id: str) -> None:
        """Not the video's fault: try again later without counting it."""
        with self.tx(write=True) as c:
            c.execute("UPDATE videos SET state = 'waiting', attempts = attempts - 1 WHERE id = ?", (video_id,))

    def fail(self, video_id: str, error: str) -> None:
        with self.tx(write=True) as c:
            c.execute("UPDATE videos SET state = 'failed', error = ? WHERE id = ?", (error[:500], video_id))

    def fail_working(self, error: str) -> None:
        """The worker died: blame the video it was on, so the rest can go on."""
        with self.tx(write=True) as c:
            c.execute("UPDATE videos SET state = 'failed', error = ? WHERE state = 'working'", (error,))
            c.execute("UPDATE videos SET voices = 'failed', voices_error = ? WHERE voices = 'working'", (error,))

    def recover(self) -> None:
        """After a restart: resume what was interrupted, unless it keeps happening."""
        with self.tx(write=True) as c:
            c.execute(
                "UPDATE videos SET state = 'failed', error = ? WHERE state = 'working' AND attempts >= ?",
                (f"Interrupted {MAX_ATTEMPTS} times", MAX_ATTEMPTS),
            )
            c.execute("UPDATE videos SET state = 'waiting' WHERE state = 'working'")
            c.execute(
                "UPDATE videos SET voices = 'failed', voices_error = ? WHERE voices = 'working' AND voices_attempts >= ?",
                (f"Interrupted {MAX_ATTEMPTS} times", MAX_ATTEMPTS),
            )
            c.execute("UPDATE videos SET voices = 'waiting' WHERE voices = 'working'")
            # Emptied by an earlier version, which left them in review.
            c.execute(
                """UPDATE videos SET state = 'no_speech' WHERE state = 'ready' AND '[]' =
                       (SELECT cues FROM revisions WHERE video_id = videos.id ORDER BY id DESC LIMIT 1)"""
            )

    def retry(self, video_id: str | None = None) -> int:
        with self.tx(write=True) as c:
            return c.execute(
                "UPDATE videos SET state = 'waiting', attempts = 0, error = NULL"
                " WHERE state = 'failed' AND (? IS NULL OR id = ?)",
                (video_id, video_id),
            ).rowcount

    def finish(self, video: sqlite3.Row, cues: list[dict], provenance: dict, audio_seconds: float, seconds: float,
               note: str | None = None) -> None:
        with self.tx(write=True) as c:
            c.execute(
                "INSERT INTO transcripts (video_id, created_at, checksum, provenance, audio_seconds, seconds, cues)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (video["id"], now(), video["checksum"], json.dumps(provenance), audio_seconds, seconds, _dump(cues)),
            )
            c.execute(
                "UPDATE videos SET state = ?, error = ?, version = version + 1 WHERE id = ?",
                ("ready" if cues else "no_speech", note, video["id"]),
            )
            _index(c, video["id"], cues)

    # ---- speakers ---------------------------------------------------------------

    def claim_voices(self) -> sqlite3.Row | None:
        with self.tx(write=True) as c:
            return c.execute(
                f"""UPDATE videos SET voices = 'working', voices_error = NULL, voices_attempts = voices_attempts + 1
                    WHERE id = (SELECT id FROM videos WHERE {VOICES_DUE} ORDER BY taken_at DESC, id LIMIT 1)
                    RETURNING *"""
            ).fetchone()

    def put_back_voices(self, video_id: str) -> None:
        with self.tx(write=True) as c:
            c.execute(
                "UPDATE videos SET voices = 'waiting', voices_attempts = voices_attempts - 1 WHERE id = ?", (video_id,)
            )

    def finish_voices(self, video_id: str, turns: list, provenance: dict) -> None:
        with self.tx(write=True) as c:
            # If it was asked for again meanwhile, leave that request standing.
            c.execute("UPDATE videos SET voices = 'done' WHERE id = ? AND voices = 'working'", (video_id,))
            c.execute(
                "INSERT INTO voices (video_id, created_at, provenance, turns) VALUES (?, ?, ?, ?)",
                (video_id, now(), json.dumps(provenance), json.dumps(turns)),
            )

    def fail_voices(self, video_id: str, error: str) -> None:
        with self.tx(write=True) as c:
            c.execute("UPDATE videos SET voices = 'failed', voices_error = ? WHERE id = ?", (error[:500], video_id))

    def find_voices_again(self, video_id: str, count: int | None, base_version: int) -> int:
        """Drop the names on this video's lines and work them out anew."""
        cues = [{k: v for k, v in cue.items() if k != "speaker"} for cue in self.cues(video_id)]
        version = self._save(video_id, cues, base_version, "speakers")
        with self.tx(write=True) as c:
            c.execute("DELETE FROM voices WHERE video_id = ?", (video_id,))
            c.execute(
                "UPDATE videos SET voices = 'waiting', voices_attempts = 0, voices_error = NULL, voices_count = ? WHERE id = ?",
                (count, video_id),
            )
        return version

    def voices(self, video_id: str) -> dict | None:
        with self.tx() as c:
            r = _last(c, "voices", video_id)
        return {**dict(r), "turns": json.loads(r["turns"]), "provenance": json.loads(r["provenance"])} if r else None

    def voices_left(self) -> int:
        with self.tx() as c:
            return c.execute(f"SELECT count(*) FROM videos WHERE {VOICES_DUE}").fetchone()[0]

    def speakers(self) -> list[str]:
        """Everyone named so far, most lines first."""
        with self.tx() as c:
            rows = c.execute(
                "SELECT speaker FROM lines WHERE speaker != '' AND speaker NOT GLOB 'Speaker [0-9]*'"
                " GROUP BY speaker ORDER BY count(*) DESC, speaker"
            )
            return [r["speaker"] for r in rows]

    # ---- reading ----------------------------------------------------------------

    def video(self, video_id: str) -> sqlite3.Row | None:
        with self.tx() as c:
            return c.execute("SELECT * FROM videos WHERE id = ?", (video_id,)).fetchone()

    def view(self, name: str, limit: int = 50, offset: int = 0, oldest_first: bool = False) -> list[sqlite3.Row]:
        # By date, after the one being worked on.
        way = "ASC" if oldest_first else "DESC"
        with self.tx() as c:
            return c.execute(
                f"SELECT * FROM videos WHERE {VIEWS[name]}"
                f" ORDER BY state = 'working' DESC, taken_at {way}, id {way} LIMIT ? OFFSET ?",
                (limit, offset),
            ).fetchall()

    def next_to_review(self, video: sqlite3.Row, oldest_first: bool) -> str | None:
        """The one after this in the list, starting over at the top after the last."""
        compare, way = (">", "ASC") if oldest_first else ("<", "DESC")
        with self.tx() as c:
            r = c.execute(
                f"""SELECT id FROM videos WHERE missing_since IS NULL AND state = 'ready' AND review != 'done' AND id != ?
                    ORDER BY (taken_at, id) {compare} (?, ?) DESC, taken_at {way}, id {way} LIMIT 1""",
                (video["id"], video["taken_at"], video["id"]),
            ).fetchone()
        return r and r["id"]

    def counts(self) -> dict[str, int]:
        with self.tx() as c:
            return {k: c.execute(f"SELECT count(*) FROM videos WHERE {where}").fetchone()[0] for k, where in VIEWS.items()}

    def working(self) -> sqlite3.Row | None:
        with self.tx() as c:
            return c.execute("SELECT * FROM videos WHERE state = 'working'").fetchone()

    def finding_voices(self) -> sqlite3.Row | None:
        with self.tx() as c:
            return c.execute("SELECT * FROM videos WHERE voices = 'working'").fetchone()

    def seconds_left(self) -> float | None:
        """Time to finish the queue at the speed so far."""
        with self.tx() as c:
            audio, spent = c.execute("SELECT sum(audio_seconds), sum(seconds) FROM transcripts").fetchone()
            waiting = c.execute(f"SELECT sum(duration) FROM videos WHERE {VIEWS['waiting']}").fetchone()[0]
        return waiting * spent / audio if waiting and audio and spent else None

    def original(self, video_id: str) -> dict | None:
        with self.tx() as c:
            r = _last(c, "transcripts", video_id)
        return {**dict(r), "cues": json.loads(r["cues"]), "provenance": json.loads(r["provenance"])} if r else None

    def revision(self, video_id: str) -> dict | None:
        with self.tx() as c:
            r = _last(c, "revisions", video_id)
        return {**dict(r), "cues": json.loads(r["cues"])} if r else None

    def cues(self, video_id: str) -> list[dict]:
        with self.tx() as c:
            return _current(c, video_id)

    def search(self, query: str, speaker: str = "", limit: int = 100) -> list[sqlite3.Row]:
        """Lines with all the words, or by the speaker, or both."""
        # Quoted, so FTS operators in the query are plain words. The last one may be half typed.
        terms = ['"' + t.replace('"', '""') + '"' for t in query.split() if any(ch.isalnum() for ch in t)]
        if not terms and not speaker:
            return []
        marked, match = ("highlight(lines, 0, char(2), char(3))", "lines MATCH ?") if terms else ("l.text", "? = ''")
        with self.tx() as c:
            return c.execute(
                f"""SELECT v.*, l.start, l.speaker, {marked} AS marked
                    FROM lines l JOIN videos v ON v.id = l.video_id
                    WHERE {match} AND (? = '' OR l.speaker = ?) ORDER BY v.taken_at DESC, v.id, l.start LIMIT ?""",
                (" ".join(terms) + "*" if terms else "", speaker, speaker, limit),
            ).fetchall()

    # ---- proofreading -----------------------------------------------------------

    def save(self, video_id: str, cues: list[dict], base_version: int) -> int:
        return self._save(video_id, cues, base_version, "edit")

    def revert(self, video_id: str, base_version: int) -> int:
        """Back to the model's text. The corrections stay in the history."""
        original = self.original(video_id)
        return self._save(video_id, original["cues"] if original else [], base_version, "revert")

    def _save(self, video_id: str, cues: list[dict], base_version: int, kind: str) -> int:
        stamp = now()
        with self.tx(write=True) as c:
            v = c.execute("SELECT * FROM videos WHERE id = ?", (video_id,)).fetchone()
            if v["version"] != base_version:
                raise Conflict
            last = _last(c, "revisions", video_id)
            recent = last and datetime.fromisoformat(stamp) - datetime.fromisoformat(last["created_at"]) < SAME_EDIT
            if recent and last["kind"] == kind == "edit":
                c.execute("UPDATE revisions SET cues = ?, updated_at = ? WHERE id = ?", (_dump(cues), stamp, last["id"]))
            else:
                c.execute(
                    "INSERT INTO revisions (video_id, created_at, updated_at, kind, cues) VALUES (?, ?, ?, ?, ?)",
                    (video_id, stamp, stamp, kind, _dump(cues)),
                )
            c.execute(
                """UPDATE videos SET version = version + 1,
                       review = CASE review WHEN 'unreviewed' THEN 'in_progress' ELSE review END,
                       state = ?
                   WHERE id = ?""",
                # Deleting every line is how you say there was no speech after all.
                ("ready" if cues else "no_speech", video_id),
            )
            _index(c, video_id, cues)
            return base_version + 1

    def set_review(self, video_id: str, review: str) -> None:
        with self.tx(write=True) as c:
            c.execute("UPDATE videos SET review = ? WHERE id = ?", (review, video_id))


def _dump(cues: list[dict]) -> str:
    return json.dumps(cues, ensure_ascii=False, separators=(",", ":"))


def _last(c: sqlite3.Connection, table: str, video_id: str) -> Any:
    return c.execute(f"SELECT * FROM {table} WHERE video_id = ? ORDER BY id DESC LIMIT 1", (video_id,)).fetchone()


def _current(c: sqlite3.Connection, video_id: str) -> list[dict]:
    row = _last(c, "revisions", video_id) or _last(c, "transcripts", video_id)
    cues = json.loads(row["cues"]) if row else []
    voices = _last(c, "voices", video_id)
    turns = json.loads(voices["turns"]) if voices else []
    for cue in cues:
        if turns and "speaker" not in cue:
            overlap = [min(cue["end"], end) - max(cue["start"], start) for start, end, _ in turns]
            best = max(range(len(turns)), key=overlap.__getitem__)
            cue["speaker"] = f"Speaker {turns[best][2]}" if overlap[best] > 0 else ""
    return cues


def _index(c: sqlite3.Connection, video_id: str, cues: list[dict]) -> None:
    c.execute("DELETE FROM lines WHERE video_id = ?", (video_id,))
    c.executemany(
        "INSERT INTO lines (text, video_id, start, speaker) VALUES (?, ?, ?, ?)",
        [(q["text"], video_id, q["start"], q.get("speaker", "")) for q in cues],
    )
