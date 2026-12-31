import io
import json
import os
import zipfile

import av
import numpy as np
import pytest
from fastapi.testclient import TestClient

from immich_asr import cleanup, config, worker
from immich_asr.immich_api import ImmichAPI
from immich_asr.audio import read_audio
from immich_asr.service import Service, sound_copy
from immich_asr.speakers import find_turns, group
from immich_asr.store import Conflict, Store
from immich_asr.transcribe import Cue, Word
from immich_asr.web import create_app
from tests.fake_immich import KEY, FakeImmich
from tests.test_immich_asr import make_video

WORDS = [("Happy", 1, 1.4, 0.9), ("birthday,", 1.4, 2, 0.95), ("Grandma!", 2, 2.6, 0.3)]
CUES = [Cue(tuple(Word(*w) for w in WORDS)), Cue((Word("Thanks.", 3.4, 4.8, 0.99),))]


class Finished:
    """A worker process that has already ended."""

    def __init__(self, code=0):
        self.code = code

    def poll(self):
        return self.code


@pytest.fixture
def fake():
    return FakeImmich()


@pytest.fixture
def svc(fake, tmp_path):
    cfg = config.load({"DATA_DIR": str(tmp_path), "IMMICH_URL": "http://immich", "IMMICH_API_KEY": KEY,
                       "IMMICH_PUBLIC_URL": "https://photos.lan", "AUTH_DISABLED": "true"})
    s = Service(cfg, client=fake.client(), start_worker=lambda: Finished())
    return s


@pytest.fixture
def web(svc, tmp_path):
    return TestClient(create_app(svc=svc, background=False, web_dir=tmp_path / "none"))


@pytest.fixture
def clip(tmp_path):
    make_video(tmp_path / "clip.mp4", seconds=5)
    return (tmp_path / "clip.mp4").read_bytes()


def work(svc, result=CUES):
    api = ImmichAPI(svc.cfg.immich_url, KEY, client=svc.client, backoff=0)
    return worker.run(svc.store, api, lambda audio: result, {"model": "test"})


def ready(svc, fake, clip, name="a.mp4", result=CUES, **kw) -> str:
    v = fake.add(name, clip, **kw)
    svc._scan()
    assert work(svc, result) == 0
    return v


# ---- queue and worker ----------------------------------------------------------


def test_new_videos_are_transcribed_newest_first_and_only_once(svc, fake, clip):
    old = fake.add("old.mp4", clip, taken="2020-01-01T00:00:00Z")
    new = fake.add("new.mp4", clip, taken="2024-01-01T00:00:00Z")
    svc._scan()
    assert svc.store.claim()["id"] == new
    svc.store.recover()
    work(svc)
    svc._scan()
    assert svc.store.counts()["to_review"] == 2 and svc.store.counts()["waiting"] == 0
    assert svc.store.original(old)["provenance"] == {"model": "test"}


def test_a_broken_video_fails_alone_and_can_be_retried(svc, fake, clip, web):
    bad = fake.add("bad.mp4", b"not a video")
    ready(svc, fake, clip)
    assert svc.store.counts()["failed"] == 1 and svc.store.counts()["to_review"] == 1
    fake.files[bad] = clip
    web.post(f"/api/videos/{bad}/retry")
    work(svc)
    assert svc.store.counts()["failed"] == 0


def test_immich_going_down_is_not_the_videos_fault(svc, fake, clip):
    v = fake.add("a.mp4", clip)
    svc._scan()
    fake.down = True
    assert work(svc) == worker.IMMICH_DOWN
    assert (svc.store.video(v)["state"], svc.store.video(v)["attempts"]) == ("waiting", 0)


def test_interrupted_three_times_gives_up(svc, fake):
    v = fake.add("a.mp4")
    svc._scan()
    for expected in ("waiting", "waiting", "failed"):
        svc.store.claim()
        svc.store.recover()
        assert svc.store.video(v)["state"] == expected


def test_out_of_memory_fails_that_video_and_goes_on(svc, fake):
    fake.add("a.mp4")
    fake.add("b.mp4")
    svc._scan()
    started = []

    def start():
        started.append(svc.store.claim())
        return Finished(-9)

    svc._start_worker = start
    for _ in range(4):
        svc._run_worker()
    assert len(started) == 2 and svc.store.counts()["failed"] == 2
    assert "memory" in svc.store.view("failed")[0]["error"]


def test_a_worker_that_dies_at_startup_is_not_restarted_in_a_loop(svc, fake):
    fake.add("a.mp4")
    svc._scan()
    started = []
    svc._start_worker = lambda: started.append(1) or Finished(1)
    for _ in range(5):
        svc._run_worker()
    assert len(started) == 1 and svc.store.counts()["waiting"] == 1


def test_removed_videos_keep_their_transcript(svc, fake, clip):
    v = ready(svc, fake, clip)
    fake.add("other.mp4", clip)
    gone = fake.videos.pop(v)
    svc._scan()
    assert svc.store.counts()["removed"] == 1 and len(svc.store.cues(v)) == 2
    fake.videos[v] = gone
    svc._scan()
    assert svc.store.counts()["removed"] == 0


def test_an_empty_listing_does_not_mark_everything_removed(svc, fake, clip):
    ready(svc, fake, clip)
    fake.videos.clear()
    svc._scan()
    assert "right API key" in svc.scan_error and svc.store.counts()["to_review"] == 1


# ---- proofreading --------------------------------------------------------------


def test_edits_never_touch_the_original(svc, fake, clip, web):
    v = ready(svc, fake, clip)
    got = web.get(f"/api/videos/{v}").json()
    assert got["cues"][0]["words"][2] == [2, 2.6, 0.3] and got["immich_url"] == f"https://photos.lan/photos/{v}"
    cues = got["cues"]
    cues[0]["text"] = "Happy  birthday, Grandpa!"
    cues[1]["text"] = "Oh, thank you."
    r = web.put(f"/api/videos/{v}/transcript", json={"version": got["version"], "cues": cues})
    again = web.get(f"/api/videos/{v}").json()
    assert again["version"] == r.json()["version"] and again["review"] == "in_progress" and again["corrected"]
    assert again["cues"][0]["text"] == "Happy birthday, Grandpa!" and len(again["cues"][0]["words"]) == 3
    assert again["cues"][1]["words"] == []  # the word count changed
    assert svc.store.original(v)["cues"][0]["text"] == "Happy birthday, Grandma!"

    web.post(f"/api/videos/{v}/revert", json={"version": again["version"]})
    assert web.get(f"/api/videos/{v}").json()["cues"][0]["text"] == "Happy birthday, Grandma!"
    with svc.store.tx() as c:
        assert [r["kind"] for r in c.execute("SELECT kind FROM revisions")] == ["edit", "revert"]


def test_a_stale_save_is_refused(svc, fake, clip, web):
    v = ready(svc, fake, clip)
    version = web.get(f"/api/videos/{v}").json()["version"]
    svc.store.save(v, [], version)
    assert web.put(f"/api/videos/{v}/transcript", json={"version": version, "cues": []}).status_code == 409
    with pytest.raises(Conflict):
        svc.store.revert(v, version)


def test_lines_can_be_written_where_no_speech_was_found(svc, fake, clip, web):
    v = ready(svc, fake, clip, result=[])
    assert svc.store.counts()["no_speech"] == 1
    version = web.get(f"/api/videos/{v}").json()["version"]
    web.put(f"/api/videos/{v}/transcript", json={"version": version, "cues": [{"start": 1, "end": 2, "text": "(whisper) hi"}]})
    assert svc.store.counts()["in_progress"] == 1


def test_deleting_every_line_means_no_speech(svc, fake, clip, web):
    v = ready(svc, fake, clip)
    tag_settings(web)
    svc._sync_tags()

    def save(cues):
        version = web.get(f"/api/videos/{v}").json()["version"]
        assert web.put(f"/api/videos/{v}/transcript", json={"version": version, "cues": cues}).status_code == 200
        svc._sync_tags()

    save([])
    assert svc.store.counts()["no_speech"] == 1 and fake.tags_on(v) == {"transcript/no speech"}
    web.put(f"/api/videos/{v}/review", json={"review": "done"})
    svc._sync_tags()
    assert fake.tags_on(v) == {"transcript/no speech"}
    web.put(f"/api/videos/{v}/review", json={"review": "in_progress"})
    save([{"start": 1, "end": 2, "text": "Back again"}])  # what Undo does
    assert svc.store.counts()["in_progress"] == 1 and fake.tags_on(v) == {"transcript/to review"}


def test_videos_emptied_by_an_older_version_are_fixed_at_startup(svc, fake, clip):
    v, other = ready(svc, fake, clip), ready(svc, fake, clip, "b.mp4")
    svc.store.save(v, [], svc.store.video(v)["version"])
    with svc.store.tx(write=True) as c:
        c.execute("UPDATE videos SET state = 'ready'")
    svc.store.recover()
    assert (svc.store.video(v)["state"], svc.store.video(other)["state"]) == ("no_speech", "ready")


def test_done_leads_to_the_next_video(svc, fake, clip, web):
    a, b = ready(svc, fake, clip, "a.mp4"), ready(svc, fake, clip, "b.mp4")
    assert web.put(f"/api/videos/{a}/review", json={"review": "done"}).json()["next"] == b
    assert web.put(f"/api/videos/{b}/review", json={"review": "done"}).json()["next"] is None


def test_search_finds_word_forms_and_corrections(svc, fake, clip, web):
    v = ready(svc, fake, clip)
    assert web.get("/api/search?q=birthdays").json()[0]["lines"] == [{"start": 1, "text": "Happy \x02birthday\x03, Grandma!", "speaker": ""}]
    assert web.get("/api/search?q=gran").json()  # half typed
    svc.store.save(v, [{"start": 0, "end": 1, "text": "Tractor", "words": []}], svc.store.video(v)["version"])
    assert not web.get("/api/search?q=birthday").json() and web.get("/api/search?q=tractor").json()
    for odd in ('"', "* AND (", "NEAR(", "-", "", "don't"):
        assert web.get("/api/search", params={"q": odd}).status_code == 200


def test_video_ranges_pass_through(svc, fake, clip, web):
    v = ready(svc, fake, clip)
    r = web.get(f"/api/videos/{v}/stream", headers={"range": "bytes=2-5"})
    assert (r.status_code, r.content) == (206, clip[2:6]) and r.headers["content-range"].startswith("bytes 2-5/")
    assert web.get("/api/videos/nope/stream").status_code == 404


def test_export(svc, fake, clip, web):
    v = ready(svc, fake, clip, "IMG/../1 <x>.mp4")
    ready(svc, fake, clip, "b.mp4")
    svc.store.save(v, [{"start": 61.5, "end": 62, "text": "a < b", "words": []}], svc.store.video(v)["version"])
    assert "00:01:01.500 --> 00:01:02.000\na &lt; b\n" in web.get(f"/api/videos/{v}/export.vtt").text
    record = json.loads(web.get(f"/api/videos/{v}/export.json").text)
    assert record["original"][0]["text"].startswith("Happy") and record["corrected"][0]["text"] == "a < b"
    names = zipfile.ZipFile(io.BytesIO(web.get("/api/export.zip").content)).namelist()
    assert len(names) == 6 and not any(".." in n or "<" in n for n in names)


# ---- tags ----------------------------------------------------------------------

NAMES = {"to_review": "transcript/to review", "done": "transcript/done", "no_speech": "transcript/no speech"}


def tag_settings(web, mode="on", parent="", **names):
    r = web.put("/api/settings/tags", json={"mode": mode, "names": {**NAMES, **names}, "parent": parent})
    assert r.status_code == 200, r.text
    return r.json()


def test_no_status_tags_until_they_are_on(svc, fake, clip, web):
    v = ready(svc, fake, clip)
    svc._sync_tags()
    assert tag_settings(web, "dry_run")["preview"][0]["add"] == "transcript/to review"
    svc._sync_tags()
    assert fake.writes == [] and fake.tag_ids == {}


def test_own_tags_work_without_status_tags(svc, fake, clip, web):
    v = ready(svc, fake, clip)
    for name in ("dog", "lake", "transcript/done"):
        fake.make_tag(name)
    assert svc.tagger.mode == "off"
    web.post(f"/api/videos/{v}/tags", json={"name": "lake"})
    svc._sync_tags()
    assert fake.tags_on(v) == {"lake"}
    # The automatic ones aren't offered; "transcript" is only their parent, but it is a real tag.
    assert web.get("/api/tags").json() == {"parent": "", "all": ["dog", "lake", "transcript"], "recent": ["lake"]}


def test_own_tags_can_be_limited_to_a_parent(svc, fake, clip, web):
    v = ready(svc, fake, clip)
    for name in ("dog", "Video/Trip", "videogames", "transcript"):
        fake.make_tag(name)
    fake.on.add((fake.tag_ids["dog"], v))
    web.post(f"/api/videos/{v}/tags", json={"name": "videogames"})
    assert tag_settings(web, "off", parent=" Video/ ")["parent"] == "video"
    assert web.get("/api/tags").json() == {"parent": "video", "all": ["Trip"], "recent": []}
    for name in ("trip", "dog", "video/lake"):  # under the parent, even if the same name exists elsewhere
        web.post(f"/api/videos/{v}/tags", json={"name": name})
    assert fake.tags_on(v) == {"dog", "videogames", "Video/Trip", "Video/dog", "Video/lake"}
    assert "video" not in fake.tag_ids  # no second parent in lower case
    assert web.get("/api/tags").json()["recent"] == ["lake", "dog", "Trip"]
    assert [t["short"] for t in web.get(f"/api/videos/{v}/tags").json()] == ["Trip", "dog", "lake"]


def test_only_tags_under_the_parent_can_be_edited(svc, fake, clip, web):
    v = ready(svc, fake, clip)
    outside, inside, status = (fake.make_tag(n) for n in ("dog", "video/trip", "video/done"))
    fake.on |= {(outside, v), (inside, v), (status, v)}  # all added in Immich
    tag_settings(web, "off", parent="video", done="video/done")
    assert [t["short"] for t in web.get(f"/api/videos/{v}/tags").json()] == ["trip"]
    for tag in (outside, status):
        assert web.delete(f"/api/videos/{v}/tags/{tag}").status_code == 400
    assert web.post(f"/api/videos/{v}/tags", json={"name": "done"}).status_code == 400
    assert web.delete(f"/api/videos/{v}/tags/{inside}").status_code == 200
    assert fake.tags_on(v) == {"dog", "video/done"}


def test_status_tags_follow_the_review(svc, fake, clip, web):
    v, quiet = ready(svc, fake, clip), ready(svc, fake, clip, "q.mp4", result=[])
    tag_settings(web)
    svc._sync_tags()
    assert fake.tags_on(v) == {"transcript/to review"} and fake.tags_on(quiet) == {"transcript/no speech"}
    web.put(f"/api/videos/{v}/review", json={"review": "done"})
    svc._sync_tags()
    assert fake.tags_on(v) == {"transcript/done"}
    count = len(fake.writes)
    svc._sync_tags()
    assert len(fake.writes) == count


def test_renaming_a_status_tag_moves_its_videos(svc, fake, clip, web):
    v = ready(svc, fake, clip)
    tag_settings(web)
    svc._sync_tags()
    assert tag_settings(web, to_review=" ASR / Needs  Review ")["names"]["to_review"] == "asr/needs review"
    svc._sync_tags()
    assert fake.tags_on(v) == {"asr/needs review"}
    tag_settings(web, to_review="")  # blank: don't use this one
    svc._sync_tags()
    assert fake.tags_on(v) == set()
    r = web.put("/api/settings/tags", json={"mode": "on", "names": {**NAMES, "done": "Transcript/To Review"}, "parent": ""})
    assert r.status_code == 400


def test_own_tags_are_lower_case_but_reuse_existing_ones(svc, fake, clip, web):
    v = ready(svc, fake, clip)
    tag_settings(web, to_review="")
    fake.make_tag("People/Grandma")
    assert web.post(f"/api/videos/{v}/tags", json={"name": "people/grandma"}).json()["name"] == "People/Grandma"
    web.post(f"/api/videos/{v}/tags", json={"name": "Birthday Party"})
    assert fake.tags_on(v) == {"People/Grandma", "birthday party"}
    tag = next(t for t in web.get(f"/api/videos/{v}/tags").json() if t["name"] == "birthday party")
    web.delete(f"/api/videos/{v}/tags/{tag['id']}")
    assert fake.tags_on(v) == {"People/Grandma"}


def test_tags_that_were_already_there_are_never_removed(svc, fake, clip, web):
    v = ready(svc, fake, clip)
    mine, status = fake.make_tag("family"), fake.make_tag("transcript/to review")
    fake.on |= {(mine, v), (status, v)}
    tag_settings(web)
    svc._sync_tags()
    web.post(f"/api/videos/{v}/tags", json={"name": "family"})
    assert not any(t["removable"] for t in web.get(f"/api/videos/{v}/tags").json())
    assert web.delete(f"/api/videos/{v}/tags/{mine}").status_code == 400
    web.post(f"/api/videos/{v}/tags", json={"name": "new"})
    assert web.post("/api/settings/tags/undo").json() == {"removed": 1}
    assert fake.tags_on(v) == {"family", "transcript/to review"}
    assert svc.tagger.mode == "off"


def test_a_status_tag_deleted_in_immich_is_no_problem(svc, fake, clip, web):
    v = ready(svc, fake, clip)
    tag_settings(web)
    svc._sync_tags()
    fake.on.clear()
    del fake.tag_ids["transcript/to review"]
    web.put(f"/api/videos/{v}/review", json={"review": "done"})
    svc._sync_tags()
    assert svc.tag_error is None and fake.tags_on(v) == {"transcript/done"}


# ---- login and connection ------------------------------------------------------


def test_login(fake, tmp_path):
    svc = Service(config.load({"DATA_DIR": str(tmp_path), "IMMICH_API_KEY": KEY}), client=fake.client())
    app = create_app(svc=svc, background=False)
    web = TestClient(app)
    for path in ("/api/status", "/api/export.zip", "/api/videos/x/stream", "/api/settings/connection"):
        assert web.get(path).status_code == 401
    assert web.post("/api/setup", json={"code": "wrong", "password": "long enough"}).status_code == 401
    assert web.post("/api/setup", json={"code": app.state.auth.setup_code, "password": "long enough"}).status_code == 200
    assert web.get("/api/status").status_code == 200
    other = TestClient(app)
    assert other.get("/api/status").status_code == 401
    assert other.post("/api/setup", json={"code": app.state.auth.setup_code, "password": "takeover!"}).status_code == 409
    assert other.post("/api/login", json={"password": "nope"}).status_code == 401
    assert other.post("/api/login", json={"password": "long enough"}).status_code == 200
    assert other.get("/api/status").status_code == 200


def test_the_key_is_never_shown_or_sent_elsewhere(svc, web):
    assert KEY not in web.get("/api/settings/connection").text and KEY not in repr(svc.cfg)
    r = web.put("/api/settings/connection", json={"immich_url": "http://evil"})
    assert r.status_code == 400 and "again" in r.json()["detail"]
    r = web.put("/api/settings/connection", json={"immich_url": "http://immich", "immich_api_key": "bad"})
    assert r.status_code == 502 and svc.cfg.immich_api_key == KEY
    r = web.put("/api/settings/connection", json={"immich_url": "http://other", "immich_api_key": KEY})
    assert r.json() == {"version": "4.0.1"} and svc.cfg.immich_url == "http://other"


# ---- speakers ------------------------------------------------------------------


def voice_of(piece):
    """A fake voice print: the loudness picks the voice."""
    return np.eye(3)[int(np.abs(piece).max() * 10)]


def voices(svc, turn_of=lambda n: n % 2 + 1):
    """Run the speaker step with voices taking turns, line by line."""
    api, n = ImmichAPI(svc.cfg.immich_url, KEY, client=svc.client, backoff=0), iter(range(1000))
    return worker.run_voices(svc.store, api, lambda piece: np.eye(9)[turn_of(next(n))], {"model": "voice"})


def speakers_of(web, v) -> list:
    return [c.get("speaker") for c in web.get(f"/api/videos/{v}").json()["cues"]]


def test_grouping():
    a, b = np.array([1.0, 0, 0]), np.array([0, 1.0, 0])
    near_a = np.array([0.8, 0.6, 0])
    prints, long = np.array([a, b, a, near_a, b]), np.array([2, 2, 2, 0.4, 2])
    assert group(prints, long, None) == [0, 1, 0, 0, 1]
    assert group(prints, long, 1) == [0] * 5
    assert len(set(group(prints, long, 3))) == 3
    assert len(set(group(prints[:2], np.array([0.3, 0.3]), 5))) == 2  # fewer lines than people


def test_turns_are_numbered_by_who_speaks_first():
    audio = np.concatenate([np.full(32000, level, np.float32) for level in (0.2, 0.1, 0.2)])
    cues = [{"start": i * 2, "end": i * 2 + 2} for i in range(4)]  # the last is past the end
    assert find_turns(audio, cues, voice_of) == [[0, 2, 1], [2, 4, 2], [4, 6, 1]]


def test_speakers_show_up_without_touching_the_text(svc, fake, clip, web):
    v = ready(svc, fake, clip)
    before = web.get(f"/api/videos/{v}").json()
    assert before["voices"] == "waiting" and speakers_of(web, v) == [None, None]
    assert voices(svc) == 0
    after = web.get(f"/api/videos/{v}").json()
    assert after["voices"] == "done" and speakers_of(web, v) == ["Speaker 1", "Speaker 2"]
    assert after["version"] == before["version"] and after["review"] == "unreviewed" and not after["corrected"]
    assert "speaker" not in svc.store.original(v)["cues"][0]


def test_names_are_saved_searched_and_exported(svc, fake, clip, web):
    v = ready(svc, fake, clip)
    voices(svc)
    got = web.get(f"/api/videos/{v}").json()
    got["cues"][0]["speaker"] = " Ann <3 "
    got["cues"][1]["speaker"] = ""
    web.put(f"/api/videos/{v}/transcript", json={"version": got["version"], "cues": got["cues"]})
    assert speakers_of(web, v) == ["Ann <3", ""]  # "" is a decision too: nobody
    assert web.get("/api/speakers").json() == ["Ann <3"]
    assert web.get("/api/search", params={"speaker": "Ann <3"}).json()[0]["lines"][0]["text"].startswith("Happy")
    assert web.get("/api/search", params={"speaker": "Ann <3", "q": "thanks"}).json() == []
    assert "<v Ann &lt;3>Happy birthday" in web.get(f"/api/videos/{v}/export.vtt").text
    assert web.get(f"/api/videos/{v}/export.txt").text == "Ann <3:\nHappy birthday, Grandma!\n\nThanks.\n"
    record = json.loads(web.get(f"/api/videos/{v}/export.json").text)
    assert record["voices"]["provenance"]["model"] == "voice" and len(record["voices"]["turns"]) == 2


def test_finding_speakers_again_with_a_number(svc, fake, clip, web):
    v = ready(svc, fake, clip)
    voices(svc)
    version = web.get(f"/api/videos/{v}").json()["version"]
    assert web.post(f"/api/videos/{v}/voices", json={"version": version + 5, "count": 1}).status_code == 409
    assert web.post(f"/api/videos/{v}/voices", json={"version": version, "count": 1}).status_code == 200
    assert speakers_of(web, v) == [None, None] and svc.store.voices_left() == 1
    voices(svc)
    assert speakers_of(web, v) == ["Speaker 1", "Speaker 1"]


def test_names_come_from_the_people_immich_sees(svc, fake, clip, web):
    v, other = ready(svc, fake, clip), ready(svc, fake, clip, "b.mp4")
    fake.videos[v]["people"] = [{"name": "Ann"}, {"name": ""}, {"name": "Bob", "isHidden": True}, {"name": "Ann"}]
    for name in ("Zed", "Ann", "Speaker 2"):
        svc.store.save(other, [{"start": 1, "end": 2, "text": "x", "words": [], "speaker": name}], svc.store.video(other)["version"])
        if name == "Zed":
            assert web.get(f"/api/videos/{v}/people").json() == {"here": ["Ann"], "others": ["Zed"]}
    assert web.get("/api/speakers").json() == []  # "Speaker 2" is not a name


def test_new_videos_go_before_finding_speakers(svc, fake, clip):
    ready(svc, fake, clip)
    fake.add("new.mp4", clip)
    svc._scan()
    assert voices(svc) == 0 and svc.store.voices_left() == 1  # stopped for the new one
    work(svc)
    fake.down = True
    assert voices(svc) == worker.IMMICH_DOWN and svc.store.voices_left() == 2


def test_a_database_from_before_speakers_is_upgraded(svc, fake, clip, web):
    v = ready(svc, fake, clip)
    svc.store.save(v, [{"start": 0, "end": 1, "text": "Tractor", "words": []}], svc.store.video(v)["version"])
    with svc.store.tx(write=True) as c:
        for column in ("voices", "voices_error", "voices_attempts", "voices_count"):
            c.execute(f"ALTER TABLE videos DROP COLUMN {column}")
        c.execute("DROP TABLE voices")
        c.execute("DROP TABLE lines")
        c.execute("CREATE VIRTUAL TABLE lines USING fts5(text, video_id UNINDEXED, start UNINDEXED)")
    store = Store(svc.store.path)
    assert store.voices_left() == 1 and store.search("tractors") and store.cues(v)[0]["text"] == "Tractor"
    Store(svc.store.path)  # and again does nothing


# ---- order ---------------------------------------------------------------------


def test_order_and_paging(svc, fake, clip, web):
    ids = [ready(svc, fake, clip, f"{n}.mp4", taken=f"2024-01-0{n}T00:00:00Z") for n in (2, 1, 3)]
    listed = lambda **kw: [x["file_name"][0] for x in web.get("/api/videos", params=kw).json()["videos"]]  # noqa: E731
    assert listed() == ["3", "2", "1"] and listed(oldest_first=True) == ["1", "2", "3"]
    assert listed(limit=2) == ["3", "2"] and listed(limit=2, offset=2) == ["1"]
    two, one, three = ids
    after = lambda v, oldest: svc.store.next_to_review(svc.store.video(v), oldest)  # noqa: E731
    assert (after(two, False), after(one, False)) == (one, three)  # after the last, back to the top
    assert (after(two, True), after(three, True)) == (three, one)


# ---- clearer sound ---------------------------------------------------------------


class Cleaning:
    """Stands in for the cleanup process: working on the first look, finished on the second."""

    returncode = 1

    def __init__(self, finish):
        self.finish, self.looks, self.stderr = finish, 0, io.StringIO("Traceback...\nRuntimeError: no luck")

    def poll(self):
        self.looks += 1
        if self.looks < 2:
            return None
        self.finish()
        return self.returncode


def cleans(svc, fake, tmp_path):
    def start(video_id, sound):
        def finish():
            source, dest = tmp_path / "source.mp4", sound_copy(svc.env.data_dir, svc.store.video(video_id), sound)
            source.write_bytes(fake.files[video_id])
            dest.parent.mkdir(exist_ok=True)
            cleanup.clean(source, "level", dest)  # no model needed

        return Cleaning(finish)

    svc._start_cleanup = start


def test_a_clearer_copy_is_made_once_and_can_be_played(svc, fake, clip, web, tmp_path):
    v = ready(svc, fake, clip)
    cleans(svc, fake, tmp_path)
    url = f"/api/videos/{v}/stream?sound=denoise"
    assert web.get(url).status_code == 404
    states = [web.post(f"/api/videos/{v}/sound/denoise").json()["state"] for _ in range(3)]
    assert states == ["working", "ready", "ready"]
    part = web.get(url, headers={"range": "bytes=0-9"})
    assert part.status_code == 206 and len(part.content) == 10
    assert web.post(f"/api/videos/{v}/sound/nonsense").status_code == 422
    sound_copy(svc.env.data_dir, svc.store.video(v), "denoise").unlink()  # to make room; it's just made again
    assert [web.post(f"/api/videos/{v}/sound/denoise").json()["state"] for _ in range(2)] == ["working", "ready"]
    fake.videos[v]["checksum"] = "bmV3"  # replaced in Immich
    svc._scan()
    assert web.get(url).status_code == 404


def test_a_failed_cleanup_says_why_and_can_be_tried_again(svc, fake, clip, web):
    v = ready(svc, fake, clip)
    svc._start_cleanup = lambda *_: Cleaning(lambda: None)
    url = f"/api/videos/{v}/sound/level"
    assert web.post(url).json()["state"] == "working"
    assert web.post(url).json() == {"state": "failed", "error": "RuntimeError: no luck"}
    assert web.post(url).json()["state"] == "working"


def test_new_sound_keeps_picture_and_timing(tmp_path):
    make_video(tmp_path / "a.mp4", audio_delay=1.5, seconds=3)
    cleanup.clean(tmp_path / "a.mp4", "level", tmp_path / "b.mp4")
    times, begins = [], []
    for name in ("a.mp4", "b.mp4"):
        with av.open(str(tmp_path / name)) as f:
            times.append([frame.time for frame in f.decode(video=0)])
        begins.append(int(np.argmax(np.abs(read_audio(tmp_path / name)) > 0.1)))
    assert times[0] == times[1] and abs(begins[0] - begins[1]) < 160
    make_video(tmp_path / "silent.mp4", audio=False)
    with pytest.raises(RuntimeError, match="no sound"):
        cleanup.clean(tmp_path / "silent.mp4", "level", tmp_path / "c.mp4")


def test_quiet_speech_gets_louder():
    t = np.arange(48_000 * 6) / 48_000
    quiet = (0.02 * np.sin(2 * np.pi * 300 * t)).astype(np.float32)
    rumble = (0.02 * np.sin(2 * np.pi * 20 * t)).astype(np.float32)
    out = cleanup.level(quiet + rumble, 48_000)
    spectrum = np.abs(np.fft.rfft(out))
    assert len(out) == len(quiet) and out.std() > 4 * quiet.std()
    assert spectrum[300 * 6] > 10 * spectrum[20 * 6]


def test_old_copies_make_room(tmp_path, monkeypatch):
    monkeypatch.setattr(cleanup, "CACHE_BYTES", 25)
    for n in range(4):
        (tmp_path / f"{n}.mp4").write_bytes(b"0123456789")
        os.utime(tmp_path / f"{n}.mp4", (n, n))
    cleanup.make_room(tmp_path)
    assert sorted(f.name for f in tmp_path.iterdir()) == ["2.mp4", "3.mp4"]
