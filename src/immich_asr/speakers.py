"""Who says which line: compare the voice of each transcript line, and group the ones that sound alike.

Working from the lines, instead of cutting up the audio again, is faster and kept
voices apart better in tests. The voice prints are only used while grouping and
are never stored.
"""

from __future__ import annotations

from importlib.metadata import version

import kaldi_native_fbank as knf
import numpy as np
import onnxruntime as ort
from huggingface_hub import hf_hub_download

from .audio import SAMPLE_RATE

REPO = "csukuangfj/speaker-embedding-models"
REVISION = "7829dca2f727a909e19d85983779c16db91a8f98"
FILE = "3dspeaker_speech_campplus_sv_en_voxceleb_16k.onnx"

# Cosine similarity. In tests, lines by one voice scored 0.55 or more and different voices 0.37 or
# less. Real recordings are less tidy, so this sits nearer the lower end.
SAME_VOICE = 0.43
# Shorter lines say too little about a voice to start a group with; they join the closest one.
LONG_ENOUGH = 1.2
SHORTEST = 0.5


class VoicePrinter:
    def __init__(self, threads: int):
        options = ort.SessionOptions()
        options.intra_op_num_threads = threads
        self._session = ort.InferenceSession(hf_hub_download(REPO, FILE, revision=REVISION), options)
        self._input = self._session.get_inputs()[0].name
        self.provenance = {
            "model": {"repo": REPO, "revision": REVISION, "file": FILE},
            "same_voice": SAME_VOICE,
            "software": {p: version(p) for p in ("immich-asr", "onnxruntime", "kaldi-native-fbank")},
        }

    def __call__(self, audio: np.ndarray) -> np.ndarray:
        options = knf.FbankOptions()
        options.frame_opts.samp_freq = SAMPLE_RATE
        options.frame_opts.dither = 0
        options.frame_opts.snip_edges = False
        options.mel_opts.num_bins = 80
        bank = knf.OnlineFbank(options)
        bank.accept_waveform(SAMPLE_RATE, audio.tolist())
        bank.input_finished()
        features = np.stack([bank.get_frame(i) for i in range(bank.num_frames_ready)])
        features -= features.mean(axis=0)
        print_ = self._session.run(None, {self._input: features[None].astype(np.float32)})[0][0]
        return print_ / np.linalg.norm(print_)


def find_turns(audio: np.ndarray, cues: list[dict], voice_print, count: int | None = None) -> list[list[float]]:
    """[start, end, speaker] for each line. Speakers are numbered from 1 as they first speak."""
    spans, prints = [], []
    for cue in cues:
        middle, half = (cue["start"] + cue["end"]) / 2, max(cue["end"] - cue["start"], SHORTEST) / 2
        piece = audio[max(0, round((middle - half) * SAMPLE_RATE)) : round((middle + half) * SAMPLE_RATE)]
        if len(piece) >= SHORTEST * SAMPLE_RATE / 2 and np.any(piece):  # not past the end, not pure silence
            spans.append((cue["start"], cue["end"]))
            prints.append(voice_print(piece))
    if not spans:
        return []
    groups = group(np.array(prints), np.array([end - start for start, end in spans]), count)
    order: dict[int, int] = {}
    return [[start, end, order.setdefault(g, len(order) + 1)] for (start, end), g in zip(spans, groups, strict=True)]


def group(prints: np.ndarray, lengths: np.ndarray, count: int | None) -> list[int]:
    """Merge the two most alike groups until none are alike enough, or `count` are left."""
    long = np.flatnonzero(lengths >= LONG_ENOUGH)
    if len(long) < (count or 1):
        long = np.argsort(-lengths, kind="stable")[: count or 1]  # the longest there are
    clusters = [[int(i)] for i in long]
    alike = prints @ prints.T
    between = alike[np.ix_(long, long)].astype(float)  # average similarity between clusters
    np.fill_diagonal(between, -np.inf)
    while len(clusters) > (count or 1):
        a, b = sorted(np.unravel_index(np.argmax(between), between.shape))
        if count is None and between[a, b] < SAME_VOICE:
            break
        na, nb = len(clusters[a]), len(clusters[b])
        merged = (between[a] * na + between[b] * nb) / (na + nb)
        between[a], between[:, a] = merged, merged
        between[a, a] = -np.inf
        clusters[a] += clusters.pop(b)
        between = np.delete(np.delete(between, b, 0), b, 1)
    centres = np.array([prints[c].mean(axis=0) for c in clusters])
    centres /= np.linalg.norm(centres, axis=1, keepdims=True)
    labels = [int(n) for n in np.argmax(prints @ centres.T, axis=1)]
    for n, members in enumerate(clusters):
        for i in members:
            labels[i] = n
    return labels
