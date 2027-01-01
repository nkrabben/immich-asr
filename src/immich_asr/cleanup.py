"""Copies of a video with clearer sound, to listen to while proofreading. Nothing goes back to Immich.

"level" cuts rumble and evens out the volume. "denoise" takes out noise first.
"""

from __future__ import annotations

import hashlib
import os
import sys
import tempfile
import traceback
from collections.abc import Iterator
from pathlib import Path

import av
import httpx
import numpy as np
import onnxruntime as ort

from . import config
from .audio import SAMPLE_RATE, Source, only, open_media, read_audio
from .immich_api import ImmichAPI
from .service import sound_copy
from .store import Store
from .worker import be_nice

LISTEN_RATE = 48_000
CACHE_BYTES = 2_000_000_000

# Cut what is below any voice, then bring up quiet stretches without blasting the loud ones.
LEVEL = [("highpass", "f=90"), ("dynaudnorm", "framelen=300:gausssize=15:maxgain=15:peak=0.9")]

# GTCRN (MIT), a tiny model made for this. Bigger ones removed more noise in tests, but whole voices too.
MODEL_URL = "https://raw.githubusercontent.com/Xiaobin-Rong/gtcrn/502ebfab64da7c4a9af78dcb9c6ceef1ebb01c73/stream/onnx_models/gtcrn_simple.onnx"
MODEL_SHA256 = "b4718df6228e7bdf1a8a435cf98f838636eb2fd331acabf86ba87c5192ebcb87"
FRAME, HOP = 512, 256
KEEP = 0.1  # of the original, so a voice the model takes for noise can still be heard


def level(audio: np.ndarray, rate: int) -> np.ndarray:
    """The result is exactly as long, so times still fit."""
    graph = av.filter.Graph()
    chain = [graph.add_abuffer(sample_rate=rate, format="flt", layout="mono", time_base=f"1/{rate}")]
    chain += [graph.add(name, options) for name, options in LEVEL]
    chain += [graph.add("aformat", "sample_fmts=flt:channel_layouts=mono"), graph.add("abuffersink")]
    graph.link_nodes(*chain).configure()
    graph.push(_frame(audio, rate, "flt"))
    graph.push(None)
    out = []
    while True:
        try:
            out.append(graph.pull().to_ndarray().reshape(-1))
        except (av.EOFError, av.BlockingIOError):
            break
    done = np.concatenate(out)[: len(audio)]
    return np.pad(done, (0, len(audio) - len(done))).astype(np.float32)


def denoise(audio: np.ndarray, model: Path) -> np.ndarray:
    """16 kHz in and out. The model goes through the spectrum one short frame at a time."""
    options = ort.SessionOptions()
    options.intra_op_num_threads = 1  # frames this small gain nothing from more
    session = ort.InferenceSession(model, options)
    names = [i.name for i in session.get_inputs()]
    memory = [np.zeros(i.shape, np.float32) for i in session.get_inputs()[1:]]
    window = np.sqrt(np.hanning(FRAME + 1)[:-1]).astype(np.float32)
    padded = np.pad(audio, (FRAME // 2, FRAME))
    out = np.zeros_like(padded)
    for at in range(0, len(padded) - FRAME + 1, HOP):
        spectrum = np.fft.rfft(padded[at : at + FRAME] * window)
        x = np.stack([spectrum.real, spectrum.imag], -1)[None, :, None].astype(np.float32)
        y, *memory = session.run(None, dict(zip(names, [x, *memory], strict=True)))
        # These windows add up to one where they overlap.
        out[at : at + FRAME] += np.fft.irfft(y[0, :, 0, 0] + 1j * y[0, :, 0, 1], FRAME) * window
    return (1 - KEEP) * out[FRAME // 2 :][: len(audio)] + KEEP * audio


def noise_model() -> Path:
    folder = Path(os.environ.get("HF_HOME") or Path.home() / ".cache" / "huggingface")
    path = folder / f"gtcrn-{MODEL_SHA256[:12]}.onnx"
    if not path.exists():
        content = httpx.get(MODEL_URL, timeout=60).raise_for_status().content
        if hashlib.sha256(content).hexdigest() != MODEL_SHA256:
            raise RuntimeError("The noise removal model isn't the expected file")
        folder.mkdir(parents=True, exist_ok=True)
        part = path.with_suffix(f".{os.getpid()}")
        part.write_bytes(content)
        part.replace(path)
    return path


def _frame(audio: np.ndarray, rate: int, kind: str) -> av.AudioFrame:
    frame = av.AudioFrame.from_ndarray(audio[None], format=kind, layout="mono")
    frame.sample_rate, frame.pts = rate, 0
    return frame


def with_sound(source: Source, audio: np.ndarray, rate: int, dest: Path) -> None:
    """The same picture, not re-encoded, with this sound."""
    with open_media(source) as old, av.open(str(dest), "w", format="mp4", options={"movflags": "+faststart"}) as new:
        sound = new.add_stream("aac", rate=rate, layout="mono", bit_rate=128_000)
        picture = old.streams.video[0] if old.streams.video else None
        packets = _sound_packets(sound, audio, rate)
        if picture:
            only(old, picture)
            copy = new.add_stream_from_template(picture)
            if picture.codec_context.name == "hevc":
                copy.codec_context.codec_tag = "hvc1"  # the only kind Safari plays
            start = round((old.start_time or 0) / av.time_base / picture.time_base)
            waiting = next(packets, None)
            for packet in old.demux(picture):
                if packet.dts is None:
                    continue
                packet.dts -= start
                if packet.pts is not None:
                    packet.pts -= start
                # Side by side in the file, so it can play before it's all there.
                while waiting and waiting.pts * waiting.time_base <= packet.dts * packet.time_base:
                    new.mux(waiting)
                    waiting = next(packets, None)
                packet.stream = copy
                new.mux(packet)
            if waiting:
                new.mux(waiting)
        for packet in packets:
            new.mux(packet)


def _sound_packets(stream: av.AudioStream, audio: np.ndarray, rate: int) -> Iterator[av.Packet]:
    yield from stream.encode(_frame(audio, rate, "fltp"))
    yield from stream.encode(None)


def clean(source: Source, sound: str, dest: Path) -> None:
    rate = SAMPLE_RATE if sound == "denoise" else LISTEN_RATE
    audio = read_audio(source, rate)
    if audio is None:
        raise RuntimeError("This video has no sound")
    if sound == "denoise":
        audio = denoise(audio, noise_model())
    with_sound(source, level(audio, rate), rate, dest)


def make_room(folder: Path) -> None:
    """Drop the copies used longest ago. They can always be made again."""
    total = 0
    for f in sorted(folder.glob("*.mp4"), key=lambda f: f.stat().st_mtime, reverse=True):
        total += f.stat().st_size
        if total > CACHE_BYTES:
            f.unlink()


def main(video_id: str, sound: str) -> int:
    be_nice()
    cfg = config.load()
    store = Store(cfg.data_dir / "asr.db")
    cfg = cfg.with_overrides(store.settings())
    dest = sound_copy(cfg.data_dir, store.video(video_id), sound)
    dest.parent.mkdir(exist_ok=True)
    make_room(dest.parent)  # before, so the new one is never the one to go
    with tempfile.TemporaryDirectory(prefix="making-", dir=dest.parent) as tmp:
        made = Path(tmp) / "made"
        try:
            with ImmichAPI(cfg.immich_url, cfg.immich_api_key).open_video(video_id) as source:
                clean(source, sound, made)
        except Exception as e:
            traceback.print_exc()
            print(getattr(e, "strerror", None) or e, file=sys.stderr)  # the last line is shown in the app
            return 1
        made.replace(dest)  # only ever a whole file under this name
    return 0
