from __future__ import annotations

from dataclasses import dataclass
from typing import AsyncIterator, Protocol, runtime_checkable

import numpy as np


@dataclass(frozen=True, slots=True)
class STTBackendTranscriptEvent:
    text: str
    is_final: bool
    # r318: unit-norm voiceprint of the segment (tuple for hashability under
    # frozen slots), None when speaker ID is off / segment too short.
    speaker_embedding: tuple[float, ...] | None = None
    # r349: how much audio produced that voiceprint. Short segments are
    # matchable but not trustworthy enough to enroll somebody new.
    speaker_seconds: float = 0.0
    # r346: what language the recognizer says the AUDIO was. A language-hinted
    # LLM recognizer covertly translates out-of-language speech, so the
    # transcript's script cannot be trusted for language filtering.
    detected_language: str | None = None
    # Speaker as told apart by the recognizer itself (cloud diarization),
    # scoped to its session: "<session>:<speaker>". "" when it does not
    # separate speakers. Independent of the voiceprint fields above.
    speaker_label: str = ""
    # r387: how much audio produced this text. The local model's stock noise
    # phrases come from minimum-length VAD segments (measured: 1140-1972ms,
    # five at exactly 1140.0), so borderline whole-line matches are suppressed
    # only inside that band. None (cloud providers) disables that gate.
    audio_ms: float | None = None


class STTBackendSession(Protocol):
    async def send_audio(self, pcm16le: bytes) -> None: ...
    async def on_speech_end(
        self, *, trailing_silence_ms: int | None = None
    ) -> None: ...  # Backend-specific end-of-speech handling
    async def stop(self) -> None: ...
    async def close(self) -> None: ...
    async def events(self) -> AsyncIterator[STTBackendTranscriptEvent]: ...


@runtime_checkable
class STTBackendFloat32Session(Protocol):
    async def send_audio_f32(self, samples_f32: np.ndarray) -> None: ...


class STTBackend(Protocol):
    async def open_session(self) -> STTBackendSession: ...
