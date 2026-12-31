import json
from pathlib import Path

import av
import httpx
import numpy as np
import pytest

from immich_asr.audio import SAMPLE_RATE, read_audio
from immich_asr.bench import run_one, sample
from immich_asr.config import thread_count
from immich_asr.immich_api import ImmichAPI, ImmichError, Video
from immich_asr.transcribe import Word, cues_from_words, words_from_tokens


def asset(id_: str, **kw) -> dict:
    return {"id": id_, "originalFileName": f"{id_}.mp4", "checksum": "x", "localDateTime": "2024-01-01T00:00:00Z",
            "duration": 12_500, "visibility": "timeline", "isTrashed": False, **kw}


def api(handler) -> ImmichAPI:
    return ImmichAPI("http://immich/", "secret", httpx.Client(transport=httpx.MockTransport(handler)), backoff=0)


def video(id_: str = "a", duration: float = 60) -> Video:
    return Video(id_, f"{id_}.mp4", "x", "2024", duration)


def make_video(path: Path, *, audio_delay: float = 0, audio: bool = True, seconds: float = 2,
               codec: str = "mpeg4") -> None:
    """A black clip whose audio, if any, is a tone that starts after audio_delay."""
    with av.open(str(path), "w", format="mp4") as c:
        v = c.add_stream(codec, rate=10)
        v.codec_context.width = v.codec_context.height = 64
        v.codec_context.pix_fmt = "yuv420p"
        a = c.add_stream("aac", rate=48_000, layout="mono") if audio else None
        for i in range(int((seconds + audio_delay) * 10)):
            frame = av.VideoFrame.from_ndarray(np.zeros((64, 64, 3), np.uint8), format="rgb24")
            frame.pts = i
            c.mux(v.encode(frame))
        c.mux(v.encode(None))
        if a:
            tone = 0.5 * np.sin(2 * np.pi * 440 * np.arange(int(seconds * 48_000)) / 48_000, dtype=np.float32)
            frame = av.AudioFrame.from_ndarray(tone[None, :].astype(np.float32), format="fltp", layout="mono")
            frame.sample_rate = 48_000
            frame.pts = round(audio_delay * 48_000)
            c.mux(a.encode(frame))
            c.mux(a.encode(None))


def test_videos_follows_cursor_and_skips_hidden_and_trashed():
    bodies = []

    def handler(r: httpx.Request) -> httpx.Response:
        assert r.headers["x-api-key"] == "secret"
        bodies.append(json.loads(r.content))
        if len(bodies) == 1:
            items = [asset("a"), asset("live", visibility="hidden"), asset("gone", isTrashed=True)]
            return httpx.Response(200, json={"assets": {"items": items, "nextCursor": "c2", "nextPage": "2"}})
        return httpx.Response(200, json={"assets": {"items": [asset("b", duration=None)], "nextCursor": None}})

    found = list(api(handler).videos())
    assert [(v.id, v.duration) for v in found] == [("a", 12.5), ("b", 0)]
    assert bodies[1]["cursor"] == "c2" and "page" not in bodies[1]


def test_retries_server_errors_but_not_a_bad_key():
    replies = iter([httpx.Response(502), httpx.Response(200, json={"major": 4, "minor": 0, "patch": 1})])
    assert api(lambda r: next(replies)).version() == "4.0.1"

    calls = []
    with pytest.raises(ImmichError, match="401") as e:
        api(lambda r: calls.append(r) or httpx.Response(401, text="Invalid API key")).version()
    assert len(calls) == 1 and "secret" not in str(e.value)


def test_audio_is_16k_mono_and_keeps_its_delay(tmp_path):
    make_video(tmp_path / "v.mp4", audio_delay=1.5)
    audio = read_audio(tmp_path / "v.mp4")
    assert audio.dtype == np.float32 and audio.ndim == 1
    onset = np.argmax(np.abs(audio) > 0.1) / SAMPLE_RATE
    assert onset == pytest.approx(1.5, abs=0.06)


def test_video_without_audio(tmp_path):
    make_video(tmp_path / "v.mp4", audio=False)
    assert read_audio(tmp_path / "v.mp4") is None


def test_words_join_tokens_and_use_the_weakest_confidence():
    words = words_from_tokens([" Hel", "lo", ".", " you"], [0, 0.1, 0.2, 0.5], [0.1, 0.2, 0.3, 0.7],
                              [0.0, -0.7, 0.0, 0.0], offset=10)
    assert [w.text for w in words] == ["Hello.", "you"]
    assert (words[0].start, words[0].end) == (10, 10.3)
    assert words[0].confidence == pytest.approx(0.4966, abs=1e-3)


def test_cues_break_on_sentences_pauses_and_length():
    def w(text, start, end):
        return Word(text, start, end, 1)

    cues = cues_from_words([w("Hi.", 0, 1), w("So", 1, 2), w("then", 5, 6)])
    assert [c.text for c in cues] == ["Hi.", "So", "then"]
    long = cues_from_words([w("word", i, i + 1) for i in range(20)])
    assert all(c.end - c.start <= 7 for c in long) and sum(len(c.words) for c in long) == 20


def test_sample_is_repeatable_and_skips_short_videos():
    videos = [video(str(i), duration=i) for i in range(40)]
    first = sample(videos, 5, 10, seed=1)
    assert first == sample(videos[::-1], 5, 10, seed=1)
    assert len(first) == 5 and all(v.duration >= 10 for v in first)


def test_one_broken_video_is_reported_not_raised():
    r = run_one(api(lambda _: httpx.Response(200, content=b"not a video")), lambda a: [], video())
    assert r["status"].startswith("failed")
    r = run_one(api(lambda _: httpx.Response(404, text="gone")), lambda a: [], video())
    assert "404" in r["status"]


def test_threads_never_exceed_the_cpus(monkeypatch):
    monkeypatch.setattr("os.sched_getaffinity", lambda _: {0, 1})
    assert [thread_count(s) for s in (None, "", "1", "3")] == [2, 2, 1, 2]
