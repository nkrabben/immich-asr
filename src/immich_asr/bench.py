"""Try a model on a sample of real videos: how fast, how much memory, and is the text any good?"""

from __future__ import annotations

import json
import random
import resource
import sys
import tempfile
import time
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

import av

from .audio import SAMPLE_RATE, read_audio
from .immich_api import ImmichAPI, ImmichError, Video
from .transcribe import VAD, VAD_OPTIONS, Cue, Transcriber

UNSURE_BELOW = 0.5


def log(message: str) -> None:
    # stderr, so the report on stdout can be redirected to a file.
    print(message, file=sys.stderr, flush=True)


def cpu_info() -> tuple[str, bool]:
    text = Path("/proc/cpuinfo").read_text()
    name = next((line.split(":", 1)[1].strip() for line in text.splitlines() if line.startswith("model name")), "?")
    return name, " avx2 " in text


def clock(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 60}:{s % 60:02d}"


def cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def cue_markdown(cue: Cue) -> str:
    words = (f"**{w.text}**" if w.confidence < UNSURE_BELOW else w.text for w in cue.words)
    return f"- `{clock(cue.start)}` {' '.join(words)}"


def sample(videos: list[Video], limit: int, min_seconds: float, seed: int) -> list[Video]:
    """The same seed picks the same videos, so two models can be compared."""
    usable = sorted((v for v in videos if v.duration >= min_seconds), key=lambda v: v.id)
    return random.Random(seed).sample(usable, min(limit, len(usable)))


def run_one(api: ImmichAPI, transcriber: Transcriber, video: Video) -> dict:
    result: dict = {"video": asdict(video), "status": "ok", "audio_seconds": 0.0, "seconds": 0.0, "cues": []}
    try:
        with tempfile.TemporaryDirectory(prefix="immich-asr-") as tmp:
            path = Path(tmp) / "video"
            api.download(video.id, path)
            # Decoding counts towards speed; the download doesn't.
            started = time.perf_counter()
            audio = read_audio(path)
        if audio is None:
            return {**result, "status": "no audio track"}
        cues = transcriber(audio)
    except (ImmichError, av.FFmpegError, OSError) as e:
        return {**result, "status": f"failed: {e}"}
    result["seconds"] = time.perf_counter() - started
    result["audio_seconds"] = len(audio) / SAMPLE_RATE
    result["cues"] = cues
    if not cues:
        result["status"] = "no speech found"
    return result


def report(info: dict, results: list[dict], public_url: str) -> str:
    timed = [r for r in results if r["seconds"]]
    audio, spent = sum(r["audio_seconds"] for r in timed), sum(r["seconds"] for r in timed)
    speed = audio / spent if spent else 0
    lines = [
        f"# Benchmark: {info['model']['name']}",
        "",
        f"- CPU: {info['cpu']}, {info['threads']} threads, AVX2: {'yes' if info['avx2'] else 'NO (expect it to be slow)'}",
        f"- Speed: {speed:.1f}x real time ({audio / 60:.1f} min of audio in {spent / 60:.1f} min)",
        f"- Peak memory: {info['peak_memory_mb']} MB",
        f"- Library: {info['library_videos']} videos, {info['library_seconds'] / 3600:.1f} hours",
    ]
    if speed:
        lines.append(f"- Estimate for all of it: {info['library_seconds'] / speed / 3600:.1f} hours, plus downloads")
    lines += ["", "| Video | Length | Speed | Result |", "|---|---|---|---|"]
    for r in results:
        rate = f"{r['audio_seconds'] / r['seconds']:.1f}x" if r["seconds"] else "-"
        lines.append(f"| {cell(r['video']['file_name'])} | {clock(r['video']['duration'])} | {rate} | {cell(r['status'])} |")
    lines += ["", f"Words in **bold** are ones the model was unsure of (under {UNSURE_BELOW:.0%})."]
    for r in results:
        if r["cues"]:
            url = f"{public_url.rstrip('/')}/photos/{r['video']['id']}"
            lines += ["", f"## {r['video']['file_name']}", "", url, "", *map(cue_markdown, r["cues"])]
    return "\n".join(lines) + "\n"


def bench(
    api: ImmichAPI, public_url: str, data_dir: Path, model: str, limit: int, min_seconds: float, seed: int, threads: int
) -> int:
    version = api.version()
    videos = list(api.videos())
    chosen = sample(videos, limit, min_seconds, seed)
    log(f"Immich {version}: {len(videos)} videos, testing {len(chosen)}")
    if not chosen:
        log(f"No videos of {min_seconds:g} seconds or longer are visible to this API key.")
        return 1

    log(f"Loading {model} (the first run downloads about 650 MB)")
    transcriber = Transcriber(model, threads)
    results = []
    for i, video in enumerate(chosen, 1):
        log(f"[{i}/{len(chosen)}] {video.file_name} ({clock(video.duration)})")
        results.append(run_one(api, transcriber, video))
        log(f"    {results[-1]['status']}, {results[-1]['seconds']:.0f}s")

    cpu, avx2 = cpu_info()
    now = datetime.now(UTC)
    info = {
        "created": now.isoformat(timespec="seconds"),
        "immich_version": version,
        "model": asdict(transcriber.ref),
        "vad": {**asdict(VAD), "options": VAD_OPTIONS},
        "cpu": cpu,
        "avx2": avx2,
        "threads": threads,
        "seed": seed,
        "peak_memory_mb": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024,
        "library_videos": len(videos),
        "library_seconds": sum(v.duration for v in videos),
    }
    text = report(info, results, public_url)
    out = data_dir / "bench" / f"{now:%Y%m%dT%H%M%SZ}-{model}"
    out.mkdir(parents=True)
    (out / "report.md").write_text(text)
    plain = [{**r, "cues": [asdict(c) for c in r["cues"]]} for r in results]
    (out / "results.json").write_text(json.dumps({**info, "results": plain}, indent=2, ensure_ascii=False))
    print(text)
    log(f"Saved in {out}")
    # One bad file is a finding; all of them failing is a broken setup.
    return 1 if all(r["status"].startswith("failed") for r in results) else 0
