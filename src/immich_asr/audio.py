"""Get speech-model audio out of a video file. PyAV bundles FFmpeg, so no system package is needed."""

from __future__ import annotations

from pathlib import Path

import av
import numpy as np

SAMPLE_RATE = 16_000


def read_audio(path: Path, rate: int = SAMPLE_RATE) -> np.ndarray | None:
    """Mono float32 samples, aligned to the video's clock. None if there is no audio."""
    with av.open(str(path)) as container:
        if not container.streams.audio:
            return None
        resampler = av.AudioResampler(format="flt", layout="mono", rate=rate)
        chunks: list[np.ndarray] = []
        first_time: float | None = None
        for frame in container.decode(audio=0):
            if first_time is None:
                first_time = frame.time or 0.0
            chunks += [out.to_ndarray().reshape(-1) for out in resampler.resample(frame)]
        if not chunks:
            return None
        chunks += [out.to_ndarray().reshape(-1) for out in resampler.resample(None)]
        # Audio can start later than the picture. Pad, or every caption would be early by that much.
        start = (container.start_time or 0) / av.time_base
        delay = max(0.0, (first_time or 0.0) - start)
        return np.concatenate([np.zeros(round(delay * rate), np.float32), *chunks]).astype(np.float32)
