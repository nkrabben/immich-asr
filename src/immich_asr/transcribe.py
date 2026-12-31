"""Speech recognition: voice detection, then Parakeet, then readable caption-sized cues."""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from importlib.metadata import version

import numpy as np
import onnx_asr
import onnxruntime as ort

from .audio import SAMPLE_RATE


@dataclass(frozen=True)
class ModelRef:
    name: str
    repo: str
    revision: str  # pinned, so a transcript's model can always be identified exactly
    quantization: str | None = None


MODELS = {
    "parakeet-v2": ModelRef(
        "nemo-parakeet-tdt-0.6b-v2",
        "istupakov/parakeet-tdt-0.6b-v2-onnx",
        "13288b36e8b7a7e90d46f10cae60d9c5ec7b1d45",
        "int8",
    ),
    "parakeet-v3": ModelRef(
        "nemo-parakeet-tdt-0.6b-v3",
        "istupakov/parakeet-tdt-0.6b-v3-onnx",
        "14bad591109f9512ad41f964d38c55b3c5d4a67e",
        "int8",
    ),
}
VAD = ModelRef("silero", "istupakov/silero-vad-onnx", "4eb445749f1adca3812a6a971e870c7d344d733d")

# Longer pauses and more padding than the library's defaults: those cut
# mid-sentence, and the model does better with whole phrases.
VAD_OPTIONS = {"min_silence_duration_ms": 500, "speech_pad_ms": 200, "max_speech_duration_s": 30}

CUE_MAX_SECONDS = 7.0
CUE_MAX_CHARS = 84  # two caption lines
CUE_GAP_SECONDS = 1.0


@dataclass(frozen=True)
class Word:
    text: str
    start: float
    end: float
    confidence: float  # 0-1, from the word's least certain token


@dataclass(frozen=True)
class Cue:
    words: tuple[Word, ...]

    @property
    def start(self) -> float:
        return self.words[0].start

    @property
    def end(self) -> float:
        return self.words[-1].end

    @property
    def text(self) -> str:
        return " ".join(w.text for w in self.words)

    def compact(self) -> dict:
        """The stored form; see store.py."""
        return {
            "start": round(self.start, 2),
            "end": round(self.end, 2),
            "text": self.text,
            "words": [[round(w.start, 2), round(w.end, 2), round(w.confidence, 2)] for w in self.words],
        }


def words_from_tokens(
    tokens: list[str], starts: list[float], ends: list[float], logprobs: list[float], offset: float
) -> list[Word]:
    """Join sub-word tokens into words. A token that opens with a space starts a new word."""
    groups: list[list[int]] = []
    for i, token in enumerate(tokens):
        if token.startswith(" ") or not groups:
            groups.append([])
        groups[-1].append(i)
    words = []
    for g in groups:
        if text := "".join(tokens[i] for i in g).strip():
            confidence = math.exp(min(0.0, *(logprobs[i] for i in g)))
            words.append(Word(text, offset + starts[g[0]], offset + ends[g[-1]], confidence))
    return words


def cues_from_words(words: Iterable[Word]) -> list[Cue]:
    """Break at sentence ends and pauses, or when a cue gets too long to read."""
    cues: list[Cue] = []
    current: list[Word] = []
    for word in words:
        if current:
            length = sum(len(w.text) + 1 for w in current) + len(word.text)
            if (
                current[-1].text.endswith((".", "?", "!"))
                or word.start - current[-1].end > CUE_GAP_SECONDS
                or word.end - current[0].start > CUE_MAX_SECONDS
                or length > CUE_MAX_CHARS
            ):
                cues.append(Cue(tuple(current)))
                current = []
        current.append(word)
    if current:
        cues.append(Cue(tuple(current)))
    return cues


class Transcriber:
    def __init__(self, model: str, threads: int):
        self.ref = MODELS[model]
        options = ort.SessionOptions()
        options.intra_op_num_threads = threads
        options.inter_op_num_threads = 1
        vad = onnx_asr.load_vad(VAD.name, revision=VAD.revision, sess_options=options)
        asr = onnx_asr.load_model(
            self.ref.name, revision=self.ref.revision, quantization=self.ref.quantization, sess_options=options
        )
        self._asr = asr.with_timestamps().with_vad(vad, **VAD_OPTIONS)
        self.provenance = {
            "model": asdict(self.ref),
            "vad": {**asdict(VAD), "options": VAD_OPTIONS},
            "software": {p: version(p) for p in ("immich-asr", "onnx-asr", "onnxruntime")},
        }

    def __call__(self, audio: np.ndarray) -> list[Cue]:
        words: list[Word] = []
        # One segment at a time: batches need more memory and don't help on a CPU.
        for s in self._asr.recognize(audio, sample_rate=SAMPLE_RATE, batch_size=1):
            if s.tokens:
                ends = s.end_timestamps or [*s.timestamps[1:], s.end - s.start]
                words += words_from_tokens(s.tokens, s.timestamps, ends, s.logprobs, s.start)
        return cues_from_words(words)
