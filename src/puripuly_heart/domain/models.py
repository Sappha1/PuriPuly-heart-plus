from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass
from typing import Literal
from uuid import UUID, uuid4

ChannelId = Literal["self", "peer"]


def _validate_channel(channel: str) -> None:
    if channel not in ("self", "peer"):
        raise ValueError(f"invalid channel: {channel!r}")


def _new_update_id() -> str:
    return uuid4().hex


def _wall_clock_ms_now() -> int:
    return int(time.time() * 1000)


def _hash_source_text(source_text: str) -> str | None:
    if not source_text:
        return None
    return hashlib.sha256(source_text.encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True, slots=True)
class Transcript:
    utterance_id: UUID
    text: str
    is_final: bool
    created_at: float | None = None  # monotonic seconds (Clock)
    channel: ChannelId = "self"
    # r318 speaker identification (peer channel): raw voiceprint on the way
    # INTO the hub; resolved name/cluster on the way OUT to the UI.
    speaker_embedding: tuple[float, ...] | None = None
    # r349: seconds of audio behind the voiceprint (see MIN_TRUSTED_SECONDS).
    speaker_seconds: float = 0.0
    speaker_name: str = ""
    speaker_cluster_id: int = -1
    # the recognizer's own speaker label (see STTBackendTranscriptEvent)
    speaker_label: str = ""
    # r346: audio-level language from the recognizer (None when the backend
    # does not report one). Used by the peer target-language filter.
    detected_language: str | None = None

    def __post_init__(self) -> None:
        _validate_channel(self.channel)


@dataclass(frozen=True, slots=True, init=False)
class Translation:
    utterance_id: UUID
    translated_text: str
    source_text: str
    source_language: str | None
    target_language: str | None
    channel: ChannelId
    created_at: float | None = None  # monotonic seconds (Clock)
    update_id: str
    origin_wall_clock_ms: int | None
    session_scope: str | None
    source_text_hash: str | None
    source_text_len: int | None
    logical_turn_key: str | None
    romanization: str | None = None
    # r318: resolved speaker identity for peer captions (see Transcript).
    speaker_name: str = ""
    speaker_cluster_id: int = -1
    # r356: and the voiceprint behind it, so a line the recogniser could not
    # place can still be named by the one person who knows who spoke. Every
    # peer line the user sees arrives this way, not as a raw transcript.
    speaker_embedding: tuple[float, ...] | None = None
    speaker_label: str = ""

    def __init__(
        self,
        utterance_id: UUID,
        text: str | None = None,
        *,
        translated_text: str | None = None,
        source_text: str = "",
        source_language: str | None = None,
        target_language: str | None = None,
        channel: ChannelId = "self",
        created_at: float | None = None,
        update_id: str | None = None,
        origin_wall_clock_ms: int | None = None,
        session_scope: str | None = None,
        source_text_hash: str | None = None,
        source_text_len: int | None = None,
        logical_turn_key: str | None = None,
        romanization: str | None = None,
        speaker_name: str = "",
        speaker_cluster_id: int = -1,
        speaker_embedding: tuple[float, ...] | None = None,
        speaker_label: str = "",
    ) -> None:
        if text is not None and translated_text is not None and text != translated_text:
            raise ValueError("text and translated_text must match when both are set")

        resolved_text = translated_text if translated_text is not None else text
        if resolved_text is None:
            raise TypeError("Translation requires text or translated_text")

        _validate_channel(channel)

        object.__setattr__(self, "utterance_id", utterance_id)
        object.__setattr__(self, "translated_text", resolved_text)
        object.__setattr__(self, "source_text", source_text)
        object.__setattr__(self, "source_language", source_language)
        object.__setattr__(self, "target_language", target_language)
        object.__setattr__(self, "channel", channel)
        object.__setattr__(self, "created_at", created_at)
        object.__setattr__(self, "update_id", update_id or _new_update_id())
        object.__setattr__(
            self,
            "origin_wall_clock_ms",
            origin_wall_clock_ms if origin_wall_clock_ms is not None else _wall_clock_ms_now(),
        )
        object.__setattr__(self, "session_scope", session_scope)
        object.__setattr__(
            self,
            "source_text_hash",
            source_text_hash if source_text_hash is not None else _hash_source_text(source_text),
        )
        object.__setattr__(
            self,
            "source_text_len",
            (
                source_text_len
                if source_text_len is not None
                else (len(source_text) if source_text else None)
            ),
        )
        object.__setattr__(
            self,
            "logical_turn_key",
            logical_turn_key if logical_turn_key is not None else f"{channel}:{utterance_id}",
        )
        object.__setattr__(self, "speaker_name", speaker_name)
        object.__setattr__(self, "speaker_cluster_id", speaker_cluster_id)
        object.__setattr__(self, "speaker_embedding", speaker_embedding)
        object.__setattr__(self, "speaker_label", speaker_label)
        object.__setattr__(self, "romanization", romanization)

    @property
    def text(self) -> str:
        return self.translated_text


@dataclass(frozen=True, slots=True)
class OSCMessage:
    utterance_id: UUID
    text: str
    created_at: float  # monotonic seconds (Clock)


@dataclass(slots=True)
class UtteranceBundle:
    utterance_id: UUID
    channel: ChannelId = "self"
    partial: Transcript | None = None
    final: Transcript | None = None
    translation: Translation | None = None

    def __post_init__(self) -> None:
        _validate_channel(self.channel)

    def with_transcript(self, transcript: Transcript) -> "UtteranceBundle":
        if transcript.utterance_id != self.utterance_id:
            raise ValueError("utterance_id mismatch")
        if self.partial is None and self.final is None and self.translation is None:
            self.channel = transcript.channel
        elif transcript.channel != self.channel:
            raise ValueError("channel mismatch")

        if transcript.is_final:
            self.final = transcript
            self.partial = None
        else:
            if self.final is None:
                self.partial = transcript
        return self

    def with_translation(self, translation: Translation) -> "UtteranceBundle":
        if translation.utterance_id != self.utterance_id:
            raise ValueError("utterance_id mismatch")
        if self.partial is None and self.final is None and self.translation is None:
            self.channel = translation.channel
        elif translation.channel != self.channel:
            raise ValueError("channel mismatch")
        self.translation = translation
        return self
