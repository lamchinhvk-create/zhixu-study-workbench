"""Shared speech recognition for local uploads and the hosted worker."""
from __future__ import annotations

from functools import cache
from pathlib import Path

from classroom import MAX_AUDIO_SECONDS

SAMPLE_RATE = 16_000


class UnusableAudio(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def decode_audio(path: Path, extension: str):
    """Decode a bounded mono stream and measure its actual duration."""
    import av
    import numpy as np

    formats = {".mp3": {"mp3"}, ".m4a": {"m4a", "mp4"}, ".wav": {"wav"}}
    resampler = av.AudioResampler(format="s16", layout="mono", rate=SAMPLE_RATE)
    frames = []
    samples = 0

    def append(decoded):
        nonlocal samples
        for frame in decoded:
            samples += frame.samples
            if samples > MAX_AUDIO_SECONDS * SAMPLE_RATE:
                raise UnusableAudio("audio_too_long")
            frames.append(frame.to_ndarray().reshape(-1))

    try:
        with av.open(str(path)) as source:
            if not source.streams.audio or formats[extension].isdisjoint(source.format.name.split(",")):
                raise UnusableAudio("audio_invalid_file")
            for frame in source.decode(audio=0):
                append(resampler.resample(frame))
            append(resampler.resample(None))
    except (av.error.FFmpegError, EOFError, ValueError) as error:
        raise UnusableAudio("audio_invalid_file") from error
    if not samples:
        raise UnusableAudio("audio_no_speech")
    return np.concatenate(frames).astype(np.float32) / 32768, samples / SAMPLE_RATE


@cache
def model():
    from faster_whisper import WhisperModel

    return WhisperModel("small", device="cpu", compute_type="int8", num_workers=1)


def recognize(path: Path, extension: str) -> tuple[str, list[dict], float]:
    audio, duration = decode_audio(path, extension)
    try:
        whisper = model()
    except Exception as error:
        raise UnusableAudio("audio_model_unavailable") from error
    results, _ = whisper.transcribe(audio, language="zh", vad_filter=True)
    segments = [{"start": round(item.start, 2), "end": round(item.end, 2), "text": item.text.strip()}
                for item in results if item.text.strip()]
    if not segments:
        raise UnusableAudio("audio_no_speech")
    return "\n".join(segment["text"] for segment in segments), segments, duration
