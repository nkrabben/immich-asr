"""Get speech-model audio out of a video file. PyAV bundles FFmpeg, so no system package is needed."""

from __future__ import annotations

from pathlib import Path
from typing import BinaryIO

import av
import numpy as np
from av.stream import Discard

SAMPLE_RATE = 16_000
Source = Path | BinaryIO  # a file, or a video read straight from Immich


def open_media(source: Source) -> av.container.InputContainer:
    if isinstance(source, Path):
        return av.open(str(source))
    source.seek(0)
    return av.open(source)


def only(container: av.container.InputContainer, stream: av.stream.Stream) -> None:
    """Skip the other streams' data instead of reading it and throwing it away."""
    for s in container.streams:
        if s.index != stream.index:
            s.discard = Discard.all


def read_audio(source: Source, rate: int = SAMPLE_RATE) -> np.ndarray | None:
    """Mono float32 samples, aligned to the video's clock. None if there is no audio."""
    with open_media(source) as container:
        if not container.streams.audio:
            return None
        only(container, container.streams.audio[0])
        resampler = av.AudioResampler(format="flt", layout="mono", rate=rate)
        # One growing buffer: joining a list of pieces at the end would need room for the sound twice.
        samples = bytearray()
        heard = False
        for frame in container.decode(audio=0):
            if not heard:
                heard = True
                # Audio can start later than the picture. Pad, or every caption would be early by that much.
                start = (container.start_time or 0) / av.time_base
                samples += bytes(round(max(0.0, (frame.time or 0.0) - start) * rate) * 4)
            for out in resampler.resample(frame):
                samples += out.to_ndarray().tobytes()
        if not heard:
            return None
        for out in resampler.resample(None):
            samples += out.to_ndarray().tobytes()
        return np.frombuffer(samples, np.float32)
