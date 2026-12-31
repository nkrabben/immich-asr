"""Everything this app changes in Immich, which is only tags.

Status tags follow each video by themselves, so they are off until enabled in
Settings, and "dry_run" shows what they would change. Your own tags are added
when you pick them. With a parent tag set, only tags under it can be seen or
changed. Undo only takes off what this app added.
"""

from __future__ import annotations

import threading
from typing import Literal

from .immich_api import ImmichAPI, ImmichError
from .store import Store, now

Mode = Literal["off", "dry_run", "on"]
Status = Literal["to_review", "done", "no_speech"]

DEFAULT_NAMES: dict[Status, str] = {
    "to_review": "transcript/to review",
    "done": "transcript/done",
    "no_speech": "transcript/no speech",
}


def clean(name: str) -> str:
    """Tags are lower case here. "/" separates levels."""
    return "/".join(part for p in name.split("/") if (part := " ".join(p.split()))).lower()


class Tagger:
    def __init__(self, store: Store):
        self.store = store
        self.lock = threading.Lock()  # the scheduler and the web page both apply tags

    # ---- settings ---------------------------------------------------------------

    @property
    def mode(self) -> Mode:
        return self.store.settings().get("tag_mode", "off")

    def names(self) -> dict[Status, str]:
        """An empty name means: don't use that status tag."""
        saved = self.store.settings()
        return {k: saved.get(f"tag_{k}", default) for k, default in DEFAULT_NAMES.items()}

    @property
    def parent(self) -> str:
        """Your own tags are limited to the ones under this tag. Empty: all of them."""
        return self.store.settings().get("tag_parent", "")

    def configure(self, mode: Mode, names: dict[Status, str], parent: str) -> None:
        cleaned = {k: clean(names[k]) for k in DEFAULT_NAMES}
        used = [n for n in cleaned.values() if n]
        if len(used) != len(set(used)):
            raise ValueError("Two status tags can't have the same name")
        self.store.set(tag_mode=mode, tag_parent=clean(parent), **{f"tag_{k}": n for k, n in cleaned.items()})

    # ---- status tags --------------------------------------------------------------

    def pending(self) -> list[dict]:
        """Videos whose status tag isn't what it should be: {video_id, file_name, add, remove}."""
        names = self.names()
        with self.store.tx() as c:
            rows = c.execute(
                """SELECT v.id, v.file_name, v.state, v.review, t.name, t.tag_id, t.ours FROM videos v
                   LEFT JOIN applied_tags t ON t.video_id = v.id AND t.kind = 'status'
                   WHERE v.missing_since IS NULL AND (v.state IN ('ready', 'no_speech') OR t.name IS NOT NULL)
                   ORDER BY v.taken_at DESC, v.id"""
            ).fetchall()
        videos: dict[str, dict] = {}
        for r in rows:
            status = None
            if r["state"] == "no_speech":
                status = "no_speech"
            elif r["state"] == "ready":
                status = "done" if r["review"] == "done" else "to_review"
            wanted = names[status] if status else ""
            v = videos.setdefault(r["id"], {"video_id": r["id"], "file_name": r["file_name"], "add": wanted, "remove": []})
            if r["name"] and r["name"] == wanted:
                v["add"] = ""
            elif r["name"]:
                v["remove"].append({"id": r["tag_id"], "name": r["name"], "ours": bool(r["ours"])})
        return [v for v in videos.values() if v["add"] or v["remove"]]

    def sync(self, api: ImmichAPI) -> int:
        """Bring status tags up to date. Safe to repeat; returns how many videos changed."""
        if self.mode != "on":
            return 0
        with self.lock:
            changes = self.pending()
            if not changes:
                return 0
            existing = api.tags()
            for change in changes:
                if name := change["add"]:
                    tag_id = self._resolve(api, name, existing)
                    self._add(api, change["video_id"], tag_id, name, "status")
                for old in change["remove"]:
                    self._remove(api, change["video_id"], old["id"], old["name"], old["ours"])
            return len(changes)

    # ---- the user's own tags --------------------------------------------------------

    def _mine(self, name: str) -> bool:
        """Is this a tag to show and edit here? Under the parent if there is one, and never a status tag."""
        parent = self.parent
        return name.lower() not in self.names().values() and (not parent or name.lower().startswith(f"{parent}/"))

    def of_video(self, api: ImmichAPI, video_id: str) -> list[dict]:
        with self.store.tx() as c:
            ours = {r["tag_id"] for r in c.execute("SELECT tag_id FROM applied_tags WHERE video_id = ? AND ours = 1", (video_id,))}
        # Choosing a parent hands those tags to this app. Without one, it only takes off what it put on.
        return [
            {"id": i, "name": name, "short": self._short(name), "removable": bool(self.parent) or i in ours}
            for name, i in sorted(api.asset_tags(video_id).items())
            if self._mine(name)
        ]

    def _short(self, name: str) -> str:
        """Without the parent, which would only repeat itself on every tag."""
        prefix = f"{self.parent}/"
        return name[len(prefix) :] if self.parent and name.lower().startswith(prefix) else name

    def choices(self, api: ImmichAPI) -> dict:
        """Tags to pick from, without the automatic ones. `recent` is what was last added here."""
        names = sorted(filter(self._mine, api.tags()), key=str.lower)
        with self.store.tx() as c:
            rows = c.execute("SELECT name FROM tag_log WHERE action = 'add' GROUP BY name ORDER BY max(id) DESC").fetchall()
        recent = [r["name"] for r in rows if r["name"] in names][:8]
        return {"parent": self.parent, "all": [self._short(n) for n in names], "recent": [self._short(n) for n in recent]}

    def add_own(self, api: ImmichAPI, video_id: str, name: str) -> str:
        """`name` is relative to the parent, if there is one."""
        name = clean(name)
        if not name:
            raise ValueError("Type a tag name")
        if (parent := self.parent) and not name.startswith(f"{parent}/"):
            name = f"{parent}/{name}"
        if not self._mine(name):
            raise ValueError("That's a status tag, which the app sets by itself")
        with self.lock:
            existing = api.tags()
            tag_id = self._resolve(api, name, existing)
            name = next((n for n, i in existing.items() if i == tag_id), name)
            self._add(api, video_id, tag_id, name, "own")
        return name

    def remove_own(self, api: ImmichAPI, video_id: str, tag_id: str) -> None:
        with self.lock:
            tag = next((t for t in self.of_video(api, video_id) if t["id"] == tag_id), None)
            if not tag or not tag["removable"]:
                raise ValueError("This tag can't be removed here, only in Immich")
            self._remove(api, video_id, tag_id, tag["name"], True)

    def undo_all(self, api: ImmichAPI) -> int:
        """Take off every tag this app added, and switch status tags off so they don't come back."""
        self.store.set(tag_mode="off")
        with self.lock:
            with self.store.tx() as c:
                rows = c.execute(
                    """SELECT t.* FROM applied_tags t JOIN videos v ON v.id = t.video_id
                       WHERE v.missing_since IS NULL"""
                ).fetchall()
            for r in rows:
                self._remove(api, r["video_id"], r["tag_id"], r["name"], bool(r["ours"]))
            return sum(r["ours"] for r in rows)

    def log(self, limit: int = 200) -> list[dict]:
        with self.store.tx() as c:
            return [
                dict(r)
                for r in c.execute(
                    """SELECT l.at, l.action, l.name, l.video_id, v.file_name FROM tag_log l
                       LEFT JOIN videos v ON v.id = l.video_id ORDER BY l.id DESC LIMIT ?""",
                    (limit,),
                )
            ]

    # ---- plumbing -------------------------------------------------------------------

    @staticmethod
    def _resolve(api: ImmichAPI, name: str, existing: dict[str, str]) -> str:
        """Use a tag that's already there, however it's capitalised, before making a new one."""
        if name in existing:
            return existing[name]
        for other, tag_id in existing.items():
            if other.lower() == name:
                return tag_id
        # New, but maybe under a tag that exists with capitals: don't start a second "people" beside "People".
        above = max((n for n in existing if name.startswith(f"{n.lower()}/")), key=len, default="")
        path = above + name[len(above) :]
        existing[path] = api.upsert_tag(path)
        return existing[path]

    def _add(self, api: ImmichAPI, video_id: str, tag_id: str, name: str, kind: str) -> None:
        added = api.tag(tag_id, video_id)
        with self.store.tx(write=True) as c:
            # If it was there already, keep what we knew about who added it.
            c.execute(
                """INSERT INTO applied_tags VALUES (?, ?, ?, ?, ?) ON CONFLICT(video_id, tag_id)
                   DO UPDATE SET name = excluded.name, kind = excluded.kind, ours = max(ours, excluded.ours)""",
                (video_id, tag_id, name, kind, added),
            )
            if added:
                c.execute("INSERT INTO tag_log (at, video_id, action, name) VALUES (?, ?, 'add', ?)", (now(), video_id, name))

    def _remove(self, api: ImmichAPI, video_id: str, tag_id: str, name: str, ours: bool) -> None:
        removed = False
        if ours:
            try:
                removed = api.untag(tag_id, video_id)
            except ImmichError:
                # Fine if the whole tag was deleted in Immich; otherwise it's a real error.
                if tag_id in api.tags().values():
                    raise
        with self.store.tx(write=True) as c:
            c.execute("DELETE FROM applied_tags WHERE video_id = ? AND tag_id = ?", (video_id, tag_id))
            if removed:
                c.execute("INSERT INTO tag_log (at, video_id, action, name) VALUES (?, ?, 'remove', ?)", (now(), video_id, name))
